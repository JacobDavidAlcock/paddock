"""The `paddock` command. A script goes to the warm zygote (zygote.py) when one is listening; everything
else, and any script the zygote declines, takes the normal path in run.py.

This module runs before every script, so it imports almost nothing: no json, pathlib, re or socket.py
(each costs milliseconds), only os, sys, marshal, array, the C _socket module and, on Windows, _winapi."""
import os, sys


def _env(*names):
    return next((os.environ[n] for n in names if os.environ.get(n)), "")


def sock_path():
    """The zygote's socket: next to the daemon's, in the same runtime dir paths.py and _ipc.py use."""
    name = _env("PD_NAME", "BU_NAME") or "default"
    raw = _env("PD_RUNTIME_DIR", "BH_RUNTIME_DIR", "PD_TMP_DIR", "BH_TMP_DIR")
    if raw:
        base = os.path.realpath(os.path.expanduser(raw))
    else:
        home = _env("PD_HOME", "BH_HOME", "PADDOCK_HOME")
        if home:
            home = os.path.realpath(os.path.expanduser(home))
        elif os.environ.get("XDG_CONFIG_HOME"):
            home = os.path.realpath(os.path.join(os.path.expanduser(os.environ["XDG_CONFIG_HOME"]), "paddock"))
        else:
            home = os.path.realpath(os.path.join(os.path.expanduser("~"), ".config", "paddock"))
        base = os.path.join(home, "runtime")
    return os.path.join(base, f"pd-{name}.zygote.sock")


def _tab_arg(args):
    """The script's tab from `paddock t3` / `paddock --tab t3`, "" for none, or None: not a plain script call."""
    if args[:1] == ["--tab"]:
        return args[1] if len(args) == 2 else None
    if not args:
        return ""
    if len(args) == 1 and (args[0][:1] == "t" and args[0][1:].isdigit() or args[0][:1] == "@" and len(args[0]) > 1):
        return args[0].lstrip("@")
    return None


def _via_zygote(code, tab, args):
    """The script's exit code from the zygote, or None to run it the normal way."""
    named = _env("PD_NAME", "BU_NAME")
    if named and named != "default" and not _env("PD_CDP_URL", "BU_CDP_URL", "PD_CDP_WS", "BU_CDP_WS"):
        return None  # a named local daemon may become an owner alias: run.py decides that
    import _socket, marshal
    request = {"code": code, "tab": tab, "args": args, "cwd": os.getcwd(), "env": dict(os.environ),
               "package": os.path.dirname(os.path.realpath(__file__)), "python": sys.version}
    path = sock_path()
    try:
        if sys.platform == "win32":  # loopback TCP with a token; the worker copies our stdout/stderr handles itself
            import _winapi
            with open(path[:-len(".sock")] + ".port") as f:
                port, request["token"] = f.read().split()
            request.update(pid=os.getpid(), handles=[_winapi.GetStdHandle(_winapi.STD_OUTPUT_HANDLE),
                                                     _winapi.GetStdHandle(_winapi.STD_ERROR_HANDLE)])
            s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
            address = ("127.0.0.1", int(port))
        else:
            s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            address = path
    except (OSError, ValueError):
        return None
    try:
        s.connect(address)
    except OSError:
        s.close()
        return None
    body = marshal.dumps(request)
    reply = b""
    try:
        if sys.platform == "win32":
            s.sendall(len(body).to_bytes(8, "big") + body)
        else:
            import array
            fds = array.array("i", [0, 1, 2])
            s.sendmsg([len(body).to_bytes(8, "big")], [(_socket.SOL_SOCKET, _socket.SCM_RIGHTS, fds)])
            s.sendall(body)
        while not reply.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            reply += chunk
    except OSError:
        if not reply:
            return None
    finally:
        s.close()
    if not reply:
        sys.stderr.write("paddock: the warm interpreter went away while running the script\n")
        return 1
    kind, _, value = reply.decode().strip().partition(" ")
    return int(value) if kind == "exit" else None


def main():
    args = sys.argv[1:]
    tab = _tab_arg(args)
    if tab is None or os.environ.get("PD_ZYGOTE") == "0" or sys.stdin.isatty():
        from . import run
        return run.main()
    sys.stdin.reconfigure(encoding="utf-8-sig")  # as run.py does: scripts are UTF-8 whatever the locale
    code = sys.stdin.read()
    if code.strip():
        exit_code = _via_zygote(code, tab, args)
        if exit_code is not None:
            sys.exit(exit_code)
    import io
    sys.stdin = io.StringIO(code)
    from . import run
    run.main()


if __name__ == "__main__":
    main()
