"""A warm interpreter for `paddock` scripts.

Starting Python and importing paddock is about half of a short call. The zygote does that once,
then forks a child per script: the child gets the caller's stdout/stderr (passed over the Unix
socket), cwd and environment, runs the script exactly as the CLI would, and exits. Every script
still starts from a fresh copy of the zygote, so nothing leaks between scripts.

POSIX only. One per daemon name and runtime dir, next to the daemon's socket (same 0700 dir).
It exits when idle for PD_ZYGOTE_IDLE seconds, and as soon as paddock's code or agent_helpers.py
changes (the next call falls back to a cold start, which starts a new zygote)."""
import marshal, os, select, signal, socket, sys, time
from pathlib import Path

from .fast import sock_path as _sock_path

# Settings that decide which daemon and files a script uses: a caller whose values differ gets a cold start.
FINGERPRINT = ("PD_NAME", "PD_HOME", "PADDOCK_HOME", "XDG_CONFIG_HOME", "PD_CONFIG_DIR", "PD_RUNTIME_DIR", "PD_TMP_DIR",
               "PD_AGENT_WORKSPACE", "PD_CDP_URL", "PD_CDP_WS", "PD_REQUIRE_EXISTING_DAEMON")
IDLE = float(os.environ.get("PD_ZYGOTE_IDLE", 3600))
MAX_SCRIPT_BYTES = 32 << 20


def sock_path(name=None):
    """Shared with fast.py, so the client and the zygote always agree on it."""
    if name:
        return Path(_sock_path()).with_name(f"pd-{name}.zygote.sock")
    from . import paths
    path = Path(_sock_path())
    paths.ensure_private_dir(path.parent)
    return path


def fingerprint(env):
    return {k: env.get(k, "") for k in FINGERPRINT}


def _code_stamp():
    """mtimes of paddock's own modules and the agent's helpers: a change means a new zygote."""
    pkg = Path(__file__).resolve().parent
    files = list(pkg.glob("*.py"))
    from . import paths
    files.append(paths.workspace_dir() / "agent_helpers.py")
    return tuple(sorted((str(f), f.stat().st_mtime_ns) for f in files if f.exists()))


def _child(payload, fds):
    """Runs in the forked child: become the caller's `paddock` process, run the script, exit."""
    for target, fd in zip((0, 1, 2), fds):
        os.dup2(fd, target)
        os.close(fd)
    os.chdir(payload["cwd"])
    os.environ.clear()
    os.environ.update(payload["env"])
    os.environ["PD_IN_ZYGOTE"] = "1"
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # the script's own subprocesses are its business
    signal.set_wakeup_fd(-1)
    import io
    from . import helpers, run
    helpers.OWNER = helpers.ipc.owner()
    helpers.OWNER_EXPLICIT = bool(os.environ.get("PD_OWNER"))
    helpers._LABEL = os.environ.get("PD_LABEL") or None
    helpers._TAB.set(payload.get("tab") or os.environ.get("PD_TAB") or None)
    sys.stdin = io.StringIO(payload["code"])
    sys.argv = ["paddock"] + payload.get("args", [])
    code = 0
    try:
        run.main()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if not isinstance(e.code, (int, type(None))):
            print(e.code, file=sys.stderr)
    except BaseException:
        import traceback
        traceback.print_exc()
        code = 1
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(code)


def serve():
    from . import _ipc, helpers, run  # noqa: F401 -- the point: import once, fork many times
    path = sock_path()
    lock = open(path.with_suffix(".lock"), "w")
    import fcntl
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another zygote serves this name
    stamp, mine = _code_stamp(), fingerprint(os.environ)
    path.unlink(missing_ok=True)
    old = os.umask(0o077)
    try:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
    finally:
        os.umask(old)
    server.listen(64)
    server.setblocking(False)
    path.with_suffix(".pid").write_text(str(os.getpid()))
    children = {}  # pid -> caller connection, or None once the caller hung up
    pending = {}  # connection -> {"fds", "size", "buf", "deadline"}: requests still arriving (never blocks the loop)
    # A child's exit wakes select() at once (SIGCHLD through a socket), instead of on the next poll.
    wake, wake_w = socket.socketpair()
    wake.setblocking(False)
    wake_w.setblocking(False)
    signal.set_wakeup_fd(wake_w.fileno())
    signal.signal(signal.SIGCHLD, lambda *_: None)
    last = time.monotonic()
    stale = False
    sys.stdout.flush()
    sys.stderr.flush()

    def drop(conn, fds=()):
        for fd in fds or ():
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass

    def reply(conn, text):
        try:
            conn.sendall(text.encode())
        except OSError:
            pass  # the caller went away: nothing to tell

    def start(conn, req):
        """A complete request: decline it, or fork its child."""
        nonlocal stale
        fds = req["fds"]
        try:
            payload = marshal.loads(req["buf"])
            if not isinstance(payload, dict) or not isinstance(payload.get("env"), dict) or not isinstance(payload.get("code"), str):
                raise ValueError("bad request")
        except (ValueError, EOFError, TypeError):
            drop(conn, fds)
            return
        why = None
        if fingerprint(payload["env"]) != mine:
            why = "settings differ"
        elif payload.get("package") != str(Path(__file__).resolve().parent) or payload.get("python") != sys.version:
            why = "another paddock install"
        elif _code_stamp() != stamp:
            why, stale = "code changed", True
        if why:
            reply(conn, f"fallback {why}\n")
            drop(conn, fds)
            return
        try:
            pid = os.fork()
        except OSError:
            reply(conn, "fallback cannot fork\n")
            drop(conn, fds)
            return
        if pid == 0:
            for c in [server, wake, wake_w, lock, *pending, *(c for c in children.values() if c)]:
                try:
                    c.close()
                except OSError:
                    pass
            conn.close()
            _child(payload, fds)
        for fd in fds:
            os.close(fd)
        conn.setblocking(True)
        children[pid] = conn

    def receive(conn):
        """Read whatever has arrived of a request; start it once complete."""
        req = pending[conn]
        if req["fds"] is None:
            header, fds, _flags, _addr = socket.recv_fds(conn, 8, 3)
            if len(header) != 8 or len(fds) != 3:
                del pending[conn]
                drop(conn, fds)
                return
            req["fds"], req["size"] = fds, int.from_bytes(header, "big")
            if not 0 < req["size"] <= MAX_SCRIPT_BYTES:
                del pending[conn]
                drop(conn, fds)
                return
        chunk = conn.recv(min(1 << 20, req["size"] - len(req["buf"])))
        if not chunk:
            del pending[conn]
            drop(conn, req["fds"])
            return
        req["buf"] += chunk
        if len(req["buf"]) == req["size"]:
            del pending[conn]
            start(conn, req)

    try:
        while True:
            for pid, conn in list(children.items()):
                try:
                    done, status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    done, status = pid, 0
                if done:
                    code = os.waitstatus_to_exitcode(status)
                    if conn:
                        reply(conn, f"exit {code if code >= 0 else 128 - code}\n")
                        drop(conn)
                    del children[pid]
            now = time.monotonic()
            for conn, req in list(pending.items()):
                if now > req["deadline"]:  # a caller that stalls mid-request never holds up the others
                    del pending[conn]
                    drop(conn, req["fds"])
            if stale and not children and not pending:
                return
            if not children and not pending and now - last > IDLE:
                return
            watch = [server, wake, *pending, *(c for c in children.values() if c)]
            try:
                ready, _, _ = select.select(watch, [], [], 1.0)
            except InterruptedError:
                continue
            for sock in ready:
                try:
                    if sock is wake:
                        while wake.recv(4096):
                            pass
                    elif sock is server:
                        conn, _ = server.accept()
                        conn.setblocking(False)
                        pending[conn] = {"fds": None, "size": 0, "buf": b"", "deadline": time.monotonic() + 5}
                        last = time.monotonic()
                    elif sock in pending:
                        receive(sock)
                    else:  # a caller that hangs up (killed, timed out) takes its script with it
                        pid = next(p for p, c in children.items() if c is sock)
                        if not sock.recv(1, socket.MSG_PEEK):
                            children[pid] = None
                            drop(sock)
                            try:
                                os.kill(pid, signal.SIGTERM)
                            except ProcessLookupError:
                                pass
                except BlockingIOError:
                    pass
                except Exception as e:  # one bad request or caller never takes the others down
                    print(f"zygote: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                    if sock in pending:
                        drop(sock, pending.pop(sock)["fds"])
                    elif sock not in (server, wake):
                        for p, c in children.items():
                            if c is sock:
                                children[p] = None
                        drop(sock)
    finally:
        try:
            if path.exists() and path.with_suffix(".pid").read_text() == str(os.getpid()):
                path.unlink()
                path.with_suffix(".pid").unlink()
        except OSError:
            pass


def spawn():
    """Start a zygote for this caller's settings in the background, unless one is listening."""
    if sys.platform == "win32" or os.environ.get("PD_ZYGOTE") == "0":
        return
    path = sock_path()
    if path.exists():
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(path))
            return  # alive
        except OSError:
            pass
        finally:
            probe.close()
    import subprocess
    from . import _ipc
    log = open(_ipc.log_path(os.environ.get("PD_NAME") or "default").with_suffix(".zygote.log"), "ab")
    subprocess.Popen([sys.executable, "-m", "paddock.zygote"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     start_new_session=True, close_fds=True)


def stop(name=None):
    """Stop the zygote (paddock --reload): the next call starts one with the current code."""
    path = sock_path(name)
    try:
        os.kill(int(path.with_suffix(".pid").read_text()), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    path.unlink(missing_ok=True)


if __name__ == "__main__":
    serve()
