"""A warm interpreter for `paddock` scripts.

Starting Python and importing paddock is about half of a short call. The zygote does that once,
then forks a child per script: the child gets the caller's stdout/stderr (passed over the Unix
socket), cwd and environment, runs the script exactly as the CLI would, and exits. Every script
still starts from a fresh copy of the zygote, so nothing leaks between scripts.

Windows cannot fork, so there the zygote keeps a few workers that have already imported paddock. It
hands each caller's connection (loopback TCP, with a token) to one of them and starts a replacement;
the worker copies the caller's stdout/stderr handles out of its process, runs the script and exits.

One per daemon name and runtime dir, next to the daemon's socket (same private dir).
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
WINDOWS = sys.platform == "win32"
POOL = 3  # Windows: workers kept warm, so back-to-back calls never wait for one to start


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
    from . import paths
    # scandir, not glob + stat: the listing carries the mtimes (on Windows, a stat per file costs 0.1 ms)
    with os.scandir(Path(__file__).resolve().parent) as it:
        stamp = [(e.path, e.stat().st_mtime_ns) for e in it if e.name.endswith(".py")]
    helpers = paths.workspace_dir() / "agent_helpers.py"
    if helpers.exists():
        stamp.append((str(helpers), helpers.stat().st_mtime_ns))
    return tuple(sorted(stamp))


def _caller_stdio(payload):
    """Windows: stdout/stderr become the caller's own handles, copied out of its process (no fd passing there).
    Output, and that of any subprocess the script starts, goes straight to the caller's terminal or pipe."""
    import _winapi, msvcrt
    caller = _winapi.OpenProcess(0x40, False, payload["pid"])  # PROCESS_DUP_HANDLE
    try:
        for target, handle in zip((1, 2), payload["handles"]):
            if handle:  # 0/None: the caller has no such stream
                fd = msvcrt.open_osfhandle(_winapi.DuplicateHandle(
                    caller, handle, _winapi.GetCurrentProcess(), 0, True, _winapi.DUPLICATE_SAME_ACCESS), 0)
            else:
                fd = os.open(os.devnull, os.O_WRONLY)
            os.dup2(fd, target)  # also sets the process's std handle, so subprocesses inherit it
            os.close(fd)
    finally:
        _winapi.CloseHandle(caller)
    null = os.open(os.devnull, os.O_RDONLY)  # not the pipe from the zygote
    os.dup2(null, 0)
    os.close(null)
    sys.stdout = open(1, "w", encoding="utf-8", errors="replace", closefd=False)
    sys.stderr = open(2, "w", encoding="utf-8", errors="replace", closefd=False)


def _child(payload, fds):
    """Become the caller's `paddock` process and run the script; returns its exit code.
    POSIX: in the forked child, with the caller's fds. Windows: in a warm worker, fds None."""
    if fds is None:
        _caller_stdio(payload)
    else:
        for target, fd in zip((0, 1, 2), fds):
            os.dup2(fd, target)
            os.close(fd)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # the script's own subprocesses are its business
        signal.set_wakeup_fd(-1)
    os.chdir(payload["cwd"])
    os.environ.clear()
    os.environ.update(payload["env"])
    os.environ["PD_IN_ZYGOTE"] = "1"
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
    except OSError:
        pass
    return code


def _why_not(payload, mine, stamp):
    """Why this zygote cannot run the caller's script (it gets a cold start instead), or None."""
    if fingerprint(payload["env"]) != mine:
        return "settings differ"
    if payload.get("package") != str(Path(__file__).resolve().parent) or payload.get("python") != sys.version:
        return "another paddock install"
    if stamp is not None and _code_stamp() != stamp:
        return "code changed"
    return None


def serve():
    if WINDOWS:
        return _serve_windows()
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
        why = _why_not(payload, mine, stamp)
        stale = stale or why == "code changed"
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
            code = 1
            try:
                code = _child(payload, fds)
            finally:
                os._exit(code)  # never back into the zygote's loop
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


def _serve_windows():
    """The Windows zygote: accept callers on loopback TCP and hand each to a warm worker (see the module doc)."""
    import msvcrt, queue, secrets, subprocess, threading
    from . import _ipc
    path = sock_path()
    lock = open(path.with_suffix(".lock"), "w")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return  # another zygote serves this name
    stamp, token = _code_stamp(), secrets.token_hex(16)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(64)
    server.settimeout(1.0)
    port = path.with_suffix(".port")
    port.write_text(f"{server.getsockname()[1]} {token}")
    path.with_suffix(".pid").write_text(str(os.getpid()))

    ready = queue.Queue()  # (worker, its pid): imported paddock and waiting for a caller
    waiting = set()  # workers not yet given a caller, starting or ready
    # A venv's python.exe only starts the base interpreter with __PYVENV_LAUNCHER__ set: do that ourselves,
    # one process per worker instead of two.
    python, env = sys.executable, None
    if sys.prefix != sys.base_prefix and getattr(sys, "_base_executable", None):
        python, env = sys._base_executable, {**os.environ, "__PYVENV_LAUNCHER__": sys.executable}

    def worker():
        w = subprocess.Popen([python, "-m", "paddock.zygote", "--worker"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env=env, **_ipc.spawn_kwargs())
        w.stdin.write(token.encode() + b"\n")
        w.stdin.flush()
        waiting.add(w)
        # Its own pid, not w.pid: a venv's python.exe is a launcher that runs the interpreter as a child.
        threading.Thread(target=lambda: (line := w.stdout.readline()) and ready.put((w, int(line))), daemon=True).start()

    def top_up():
        waiting.difference_update([w for w in waiting if w.poll() is not None])
        for _ in range(POOL - len(waiting)):
            worker()

    top_up()
    busy = {}  # worker -> the caller's connection: closing ours before the worker took it would close it for both
    last = time.monotonic()
    try:
        while True:
            for w in [w for w in busy if w.poll() is not None]:
                busy.pop(w).close()
            try:
                conn, _ = server.accept()
            except TimeoutError:
                if not port.exists():
                    return  # stopped (paddock --reload) or its runtime dir removed while it was starting
                top_up()
                if not busy and time.monotonic() - last > IDLE:
                    return
                continue
            last = time.monotonic()
            if _code_stamp() != stamp:
                conn.sendall(b"fallback code changed\n")
                conn.close()
                return  # the caller's cold start starts a zygote with the new code
            try:
                while True:  # never a worker still importing: that would make the call slower than a cold start
                    w, pid = ready.get_nowait()
                    if w.poll() is None:
                        break
                waiting.discard(w)
                blob = conn.share(pid)
                w.stdin.write(len(blob).to_bytes(4, "big") + blob)
                w.stdin.close()
                busy[w] = conn
            except (queue.Empty, OSError):
                conn.sendall(b"fallback no worker\n")
                conn.close()
            top_up()
    finally:
        for w in waiting:
            w.kill()
        try:
            if path.with_suffix(".pid").read_text() == str(os.getpid()):
                port.unlink()
                path.with_suffix(".pid").unlink()
        except OSError:
            pass


def _worker():
    """A warm Windows worker: wait for one caller's connection from the zygote, run its script, exit."""
    from . import _ipc, helpers, run  # noqa: F401 -- the point: import before the caller arrives
    print(os.getpid(), flush=True)  # ready: the zygote shares a caller's socket with this process
    import hmac, threading
    pipe = sys.stdin.buffer
    token = pipe.readline().strip().decode()
    size = int.from_bytes(pipe.read(4) or b"\0", "big")
    if not size:
        return  # the zygote went away
    conn = socket.fromshare(pipe.read(size))
    conn.settimeout(5)

    def exact(n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    try:
        n = int.from_bytes(exact(8), "big")
        if not 0 < n <= MAX_SCRIPT_BYTES:
            return
        payload = marshal.loads(exact(n))
        if not isinstance(payload, dict) or not isinstance(payload.get("env"), dict) \
                or not isinstance(payload.get("code"), str) or not hmac.compare_digest(str(payload.get("token")), token):
            return
        why = _why_not(payload, fingerprint(os.environ), None)  # the zygote checked the code as it handed us the caller
        if why:
            conn.sendall(f"fallback {why}\n".encode())
            return
    except (OSError, EOFError, ValueError, TypeError):
        return
    conn.settimeout(None)

    def hangup():  # a caller that is killed or times out takes its script with it
        try:
            conn.recv(1)
        except OSError:
            pass
        os._exit(1)
    threading.Thread(target=hangup, daemon=True).start()
    code = 1
    try:
        code = _child(payload, None)
        conn.sendall(f"exit {code}\n".encode())
    finally:
        os._exit(code)


def spawn():
    """Start a zygote for this caller's settings in the background, unless one is listening."""
    if os.environ.get("PD_ZYGOTE") == "0":
        return
    path = sock_path()
    if WINDOWS:  # its lock, not a connection: the zygote would give a probe one of its warm workers
        import msvcrt
        try:
            with open(path.with_suffix(".lock"), "a") as f:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            return  # alive
    elif path.exists():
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
                     close_fds=True, **_ipc.spawn_kwargs())


def stop(name=None):
    """Stop the zygote (paddock --reload): the next call starts one with the current code."""
    path = sock_path(name)
    try:
        os.kill(int(path.with_suffix(".pid").read_text()), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    path.unlink(missing_ok=True)
    path.with_suffix(".port").unlink(missing_ok=True)


if __name__ == "__main__":
    _worker() if sys.argv[1:] == ["--worker"] else serve()
