import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import _ipc as ipc
from . import paths
from .naming import cli_name


def _process_start_time(pid):
    """Opaque process-start-time fingerprint at PID, or None if unavailable.

    Two reads returning the same non-None value mean the PID still refers to
    the same process; a different value means the PID was reused. Used by
    restart_daemon() to keep the force-kill recovery path working even when
    the daemon has already torn down its IPC socket (e.g. during a slow
    remote shutdown), without falling back to "trust the pid file" — which
    would re-introduce the PID-reuse hazard.

    Linux:   /proc/<pid>/stat field 22 (starttime in clock ticks since boot).
    macOS:   `ps -o lstart= -p <pid>` (an absolute timestamp string).
    Windows: GetProcessTimes via ctypes (FILETIME creation time, 100-ns since 1601).
    Anywhere else: returns None; restart_daemon falls back to its strict
    identify-only check, which is safer than no check at all.
    """
    if type(pid) is not int or pid <= 0:
        return None
    _reap(pid)
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                raw = f.read().decode("ascii", errors="replace")
        except (FileNotFoundError, PermissionError, OSError):
            return None
        # Field 2 is `(comm)`; comm can contain spaces and parens, so split off
        # everything after the LAST `)` and index from there.
        try:
            tail = raw[raw.rindex(")") + 2:].split()
            if tail[0] in ("Z", "X"):  # exited, not yet reaped by its parent: dead, never "still starting"
                return None
            return tail[19]  # starttime is field 22 (0-indexed: 21 - skipped 2 = 19)
        except (ValueError, IndexError):
            return None
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
                stderr=subprocess.DEVNULL, timeout=2,
            )
        except (subprocess.SubprocessError, OSError):
            return None
        state, _, s = out.decode("ascii", errors="replace").strip().partition(" ")
        if state.startswith("Z"):  # a zombie: exited, not yet reaped
            return None
        return s.strip() or None
    if sys.platform == "win32":
        # A daemon tears down its IPC socket before it exits. Without a
        # fingerprint here the SIGTERM gate can never pass during that window,
        # leaving an orphan daemon. Use
        # GetProcessTimes via ctypes to read the kernel-reported creation
        # time as a 64-bit FILETIME (100-ns intervals since 1601-01-01).
        try:
            import ctypes
            from ctypes import wintypes
        except ImportError:
            return None
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
            ]
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
        except (OSError, AttributeError):
            return None
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_ft = wintypes.FILETIME()
            kernel_ft = wintypes.FILETIME()
            user_ft = wintypes.FILETIME()
            ok = kernel32.GetProcessTimes(
                h, ctypes.byref(creation), ctypes.byref(exit_ft),
                ctypes.byref(kernel_ft), ctypes.byref(user_ft),
            )
            if not ok:
                return None
            return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        finally:
            kernel32.CloseHandle(h)
    return None


def _reap(pid):
    """Reap pid if it is a child of this process that has exited.

    ensure_daemon() drops the Popen of the daemon it spawns, so a daemon that
    crashed or was killed stays a zombie of its spawner (browser-use, an MCP
    server) until reaped. A zombie keeps its pid and start time: it looked like
    a daemon "still starting", and the next ensure_daemon() waited 60 s for it.
    A live child, or a pid that is not our child, is left alone.
    """
    if sys.platform == "win32":
        return
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def _load_env():
    repo_root = Path(__file__).resolve().parents[2]
    workspace = paths.workspace_dir()
    for p in (repo_root / ".env", workspace / ".env"):
        if not p.exists():
            continue
        _load_env_file(p)


def _load_env_file(p):
    for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()

NAME = os.environ.get("PD_NAME", "default")
DOCTOR_TEXT_LIMIT = 140


def _log_tail(name):
    try:
        return ipc.log_path(name or NAME).read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
    except (FileNotFoundError, IndexError, OSError):
        return None


def _is_daemon_process(pid):
    """Best effort: does `pid` look like one of our daemons?

    Guards against pid reuse — a dead daemon's number can be handed to an
    unrelated process, and treating that as parked would make every caller wait
    instead of spawning. Where the check cannot run (Windows, no ps) we fall
    back to the log-freshness guard rather than blocking startup.
    """
    command = (
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"]
        if sys.platform == "win32"
        else ["ps", "-o", "command=", "-p", str(pid)]
    )
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=2)
    except Exception:
        return False
    if result.returncode != 0:
        return False
    out = result.stdout
    if not out.strip():
        return False
    return "paddock" in out


def _pending_pid_record(path):
    """Read a parent-published PID plus process-start fingerprint."""
    try:
        raw = path.read_text()
        try:
            record = json.loads(raw)
            pid = int(record["pid"])
            fingerprint = record.get("started")
        except (json.JSONDecodeError, TypeError, KeyError):
            fields = raw.split()
            pid = int(fields[0])
            fingerprint = None
    except (FileNotFoundError, OSError, ValueError, IndexError):
        return None
    if pid <= 0:
        return None
    if fingerprint is not None:
        current = _process_start_time(pid)
        return pid if current is not None and current == fingerprint else None
    return pid if _is_daemon_process(pid) else None


def _fingerprinted_pending_generation(path):
    """Return (PID, start fingerprint) only while that generation is alive."""
    try:
        record = json.loads(path.read_text())
        pid = record["pid"]
        fingerprint = record.get("started")
    except (FileNotFoundError, OSError, TypeError, KeyError, json.JSONDecodeError):
        return None
    if type(pid) is not int or not 0 < pid < (1 << 31) or fingerprint is None:
        return None
    current = _process_start_time(pid)
    return (pid, fingerprint) if current is not None and current == fingerprint else None


def _fingerprinted_pending_pid(path):
    generation = _fingerprinted_pending_generation(path)
    return generation[0] if generation is not None else None


def _pid_number(path):
    """Read only the PID field, without treating it as a trusted identity."""
    try:
        raw = path.read_text()
        try:
            return int(json.loads(raw)["pid"])
        except (json.JSONDecodeError, TypeError, KeyError):
            return int(raw.split()[0])
    except (FileNotFoundError, OSError, ValueError, IndexError):
        return None


def _publish_pid(path, pid):
    fingerprint = _process_start_time(pid)
    value = json.dumps({"pid": pid, "started": fingerprint}, sort_keys=True, separators=(",", ":"))
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    tmp.write_text(value)
    os.replace(tmp, path)


def _parked_daemon_pid(name=None):
    """PID of a daemon whose handshake is still parked on Chrome's Allow popup.

    A parked daemon has no IPC socket yet, so daemon_alive() and identify() both
    say "nothing there" and every caller used to spawn a sibling, raising a
    second popup and truncating the first daemon's log. The pid file plus a
    fresh `handshake-wait` breadcrumb identify it without needing IPC.
    """
    if not (_log_tail(name) or "").startswith("handshake-wait"):
        return None
    pid = _pending_pid_record(ipc.pid_path(name or NAME))
    if pid is None:
        return None
    return pid


def _starting_daemon_pid(name=None):
    """PID of a daemon child in the short gap before it writes handshake-wait."""
    path = ipc.pid_path(name or NAME)
    try:
        pid = _pending_pid_record(path)
    except OSError:
        return None
    return pid


class _spawn_lock:
    """Only one process spawns a daemon at a time.

    Two cold invocations that both miss the parked check would otherwise open
    two connections and raise two popups, which is the bug this file is fixing.
    Best effort: if the lock cannot be taken we still proceed, because failing
    to start is worse than an extra popup.
    """

    def __init__(self, name=None, timeout=30.0):
        self.path = ipc.pid_path(name or NAME).with_suffix(".spawnlock")
        self.timeout = timeout
        self.fd = None

    def _try_lock(self):
        if sys.platform == "win32":
            import msvcrt
            os.lseek(self.fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        import fcntl
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def __enter__(self):
        deadline = time.time() + self.timeout
        self.fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        if os.fstat(self.fd).st_size == 0:
            os.write(self.fd, b"1")
        while True:
            if self._try_lock():
                return self
            if time.time() >= deadline:
                os.close(self.fd)
                self.fd = None
                return self
            time.sleep(0.1)

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    os.lseek(self.fd, 0, os.SEEK_SET)
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
        return False


def _needs_chrome_remote_debugging_prompt(msg):
    """True when Chrome needs the inspect-page permission flow."""
    lower = (msg or "").lower()
    return (
        "devtoolsactiveport not found" in lower
        or "enable chrome://inspect" in lower
        or "not live yet" in lower
        or (
            "ws handshake failed" in lower
            and (
                "403" in lower
                or "opening handshake" in lower
                or "timed out" in lower
                or "timeout" in lower
            )
        )
    )


def _needs_chrome_permission_popup(msg):
    """True when Chrome is reachable but waiting on the per-session Allow popup."""
    lower = (msg or "").lower()
    return "permission-blocked" in lower


def _chrome_not_running(msg):
    """True when the daemon found no running supported browser"""
    return "chrome-not-running" in (msg or "").lower()


def _is_local_chrome_mode(env=None):
    """True when the daemon discovers a local Chrome instead of a remote CDP WS."""
    env = env or {}
    return not (
        env.get("PD_CDP_WS")
        or env.get("PD_CDP_URL")
        or os.environ.get("PD_CDP_WS")
        or os.environ.get("PD_CDP_URL")
    )


def _daemon_wait_windows(wait, local):
    """Return normal startup and Chrome-approval wait windows in seconds."""
    explicit_wait = wait is not None
    startup_wait = float(wait) if explicit_wait else 60.0
    approval_wait = None if local and not explicit_wait else startup_wait
    return startup_wait, approval_wait


def daemon_alive(name=None):
    # Ping handshake (not a bare connect) so a stale .port file + port reuse
    # after a daemon crash doesn't make us mistake an unrelated listener for ours.
    return ipc.ping(name or NAME, timeout=1.0)


def _ping(name=None):
    """The live daemon's ping reply, or {} when unreachable."""
    c = None
    try:
        c, token = ipc.connect(name or NAME, timeout=1.0)
        # `keep` tells a provisioned daemon that its clients require it, so it never idle-exits.
        response = ipc.request(c, token, {"meta": "ping", "owner": ipc.owner(),
                                          "keep": os.environ.get("PD_REQUIRE_EXISTING_DAEMON") == "1"})
        return response if isinstance(response, dict) else {}
    except (FileNotFoundError, ConnectionRefusedError, TimeoutError, socket.timeout, OSError, ValueError):
        return {}
    finally:
        if c:
            c.close()


def daemon_browser_kind(name=None):
    """'cloud' | 'cdp' | 'local' as self-reported by a live daemon, else None.

    None covers unreachable daemons and pre-browser_kind daemons still running
    from an older version."""
    kind = _ping(name).get("browser_kind")
    return kind if kind in {"cloud", "cdp", "local"} else None


def _restart_if_outdated(name=None, may_restart=True):
    """A client on the same protocol just uses the daemon. An older daemon is stopped only
    when it is a local-Chrome one nobody else uses: a CDP or Cloud daemon would come back
    on this caller's browser, not its own. A newer daemon is never stopped by an older client."""
    ping = _ping(name)
    have, kind = ping.get("protocol", 1), ping.get("browser_kind")
    if not ping.get("pong") or have == ipc.PROTOCOL:  # an unanswered ping is no reason to drop a healthy connection
        return False
    if have > ipc.PROTOCOL:
        why, fix = "it is newer than this client", "Update paddock (paddock --update)."
    elif not may_restart:
        why, fix = "it must stay as provisioned", "Have its orchestrator restart it."
    elif kind != "local":
        why = "its Cloud browser would stop" if kind == "cloud" else "only its starter knows which browser it drives"
        fix = "Stop it with paddock --reload and start it again the way it was started."
    elif ping.get("active"):
        why, fix = "other agents are using it", "Retry when they finish, or run paddock --reload."
    else:
        restart_daemon(name)
        return True
    raise RuntimeError(
        f"daemon-outdated: daemon {name or NAME!r} speaks protocol {have}, this client {ipc.PROTOCOL}. "
        f"It was not restarted because {why}. Nothing was sent. {fix}"
    )


def _check_same_browser(name=None):
    """A daemon reached by name must drive the browser PD_CDP_URL/PD_CDP_WS points at."""
    if not (os.environ.get("PD_CDP_WS") or os.environ.get("PD_CDP_URL")):
        return
    have, want = _ping(name).get("endpoint"), ipc.endpoint_label()
    if have and have != want:
        raise RuntimeError(
            f"browser-mismatch: daemon {name or NAME!r} drives {have}, but PD_CDP_URL/PD_CDP_WS points at {want}. "
            "Nothing was sent. Use another PD_NAME, or run --reload to reconnect this one."
        )


def _daemon_endpoint_names():
    suffix = ".port" if ipc.IS_WINDOWS else ".sock"
    names = []
    for p in sorted(ipc._RUNTIME.glob(f"pd-*{suffix}")):
        raw = p.name[3:-len(suffix)]
        try:
            ipc._check(raw)
        except ValueError:
            continue
        names.append(raw)
    return names


def _daemon_browser_connection(name):
    c = None
    try:
        c, token = ipc.connect(name, timeout=1.0)
        response = ipc.request(c, token, {"meta": "connection_status", "owner": ipc.owner()})
        if "error" in response:
            return None
        page = response.get("page")
        if page:
            page = {"title": page.get("title") or "(untitled)", "url": page.get("url") or ""}
        return {"name": name, "page": page}
    except (FileNotFoundError, ConnectionRefusedError, TimeoutError, socket.timeout, OSError, KeyError, ValueError, json.JSONDecodeError):
        return None
    finally:
        if c:
            c.close()


def daemon_browser_ready(name=None):
    """Whether the selected daemon has a healthy attached browser connection."""
    return _daemon_browser_connection(name or NAME) is not None


def browser_connections():
    """Live paddock daemons with healthy CDP browser connections and their attached page."""
    out = []
    for name in _daemon_endpoint_names():
        conn = _daemon_browser_connection(name)
        if conn:
            out.append(conn)
    return out


def active_browser_connections():
    """Count live paddock daemons with a healthy CDP browser connection."""
    return len(browser_connections())


def _doctor_short_text(value, limit=None):
    limit = limit or DOCTOR_TEXT_LIMIT
    value = str(value)
    return value if len(value) <= limit else value[:limit - 3] + "..."


def _is_snap_browser(path: str) -> bool:
    """True when a Chrome binary path lives under /snap/ (Snap confinement on Linux)."""
    return bool(path) and "/snap/" in path.lower()


def _doctor_snap_probe_path(path: str) -> str:
    raw = str(path)
    try:
        resolved = os.path.realpath(raw)
    except OSError:
        resolved = raw
    return raw if _is_snap_browser(raw) else resolved


def _doctor_probe_chrome_binary_for_snap():
    """Return (label, probe_path) for the first Chrome/Chromium binary found, else (None, None).

    Honors PD_CHROME_PATH and CHROME_PATH before searching PATH for common names.
    """
    import shutil

    for key in ("PD_CHROME_PATH", "CHROME_PATH"):
        raw = (os.environ.get(key) or "").strip()
        if not raw:
            continue
        p = Path(raw).expanduser()
        try:
            if p.is_file():
                return (p.name, _doctor_snap_probe_path(str(p)))
        except OSError:
            continue
    for cmd in ("google-chrome-stable", "google-chrome", "chromium-browser", "chromium"):
        w = shutil.which(cmd)
        if not w:
            continue
        try:
            return (cmd, _doctor_snap_probe_path(w))
        except OSError:
            continue
    return (None, None)


def _snap_linux_headless_doc_url():
    return "https://github.com/browser-use/browser-harness/blob/main/docs/snap-linux-headless.md"


def run_doctor_fix_snap():
    """Print steps to replace Snap Chromium with a native Chrome for CDP. Always exit 0."""
    doc = _snap_linux_headless_doc_url()
    print(f"{cli_name()} doctor --fix-snap")
    print()
    print("Snap-packaged Chromium cannot expose DevTools the way paddock needs.")
    print(f"Full background: {doc}")
    print()
    print("1. Install Google Chrome from Google's .deb (not the Snap store):")
    print("   wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb")
    print("   sudo apt install ./google-chrome-stable_current_amd64.deb")
    print()
    print("2. Point the harness (and your shell) at the native binary so PATH does not")
    print("   pick the Snap wrapper first. Example for bash (~/.bashrc or session env):")
    print("   export PD_CHROME_PATH=/usr/bin/google-chrome-stable")
    print("   # CHROME_PATH is also honored by doctor's snap probe if you prefer that name.")
    print()
    print("3. Launch Chrome from that path (Way 2) or open Chrome normally (Way 1),")
    print("   enable remote debugging per install.md, then verify:")
    print(f"   {cli_name()} --doctor")
    print()
    return 0


def _check_cdp_endpoint(name, env):
    """Raise when the caller names a PD_CDP_URL/WS that the live daemon is not attached to.

    Without this, two callers sharing a PD_NAME (e.g. 'default') silently drive one
    browser. No explicit endpoint, a cloud daemon (its PD_CDP_WS is internal, an exported
    PD_CDP_URL is not a request for another browser), or an older daemon that does not
    report its endpoint, attaches."""
    m = {**os.environ, **(env or {})}  # same precedence as the daemon: merged env, WS before URL
    want = m.get("PD_CDP_WS") or m.get("PD_CDP_URL")
    if not want:
        return
    c = None
    try:
        c, token = ipc.connect(name or NAME, timeout=1.0)
        resp = ipc.request(c, token, {"meta": "ping"})
    except (OSError, ValueError):
        return
    finally:
        if c:
            c.close()
    cdp = resp.get("cdp") if isinstance(resp, dict) and resp.get("browser_kind") != "cloud" else None
    if not isinstance(cdp, dict) or not isinstance(cdp.get("keys"), list) or not cdp["keys"]:
        return
    from .daemon import _cdp_keys, _safe_connection_label
    if _cdp_keys(want)[0] in cdp["keys"]:
        return
    n, have, asked = name or NAME, str(cdp.get("label") or "<unknown>"), _safe_connection_label(want)
    if asked == have:
        asked += " (different endpoint)"
    raise RuntimeError(
        f"cdp-mismatch: daemon {n!r} is attached to {have}, not {asked}; "
        f"use another PD_NAME for this browser, or replace it with `PD_NAME={n} paddock --reload` / restart_daemon({n!r})"
    )


def _approve_command(name=None):
    daemon_name = name or NAME
    return "paddock mac-approve" if daemon_name == "default" else f"PD_NAME={daemon_name} paddock mac-approve"


def _launch_and_wait_for_browser(name=None):
    """Launch the browser in the background and wait up to 15 s for it to exist."""
    import sys
    launched = _launch_browser()
    if launched is None:
        raise RuntimeError(
            "chrome-not-running: no supported browser is running and none could be launched -- ask the user to open Chrome, then retry."
        )
    hint = f"click Allow or run `{_approve_command(name)}`" if sys.platform == "darwin" else "click Allow"
    print(f'paddock: Chrome isn\'t running — launching it in the background. If Chrome shows an "Allow remote debugging?" popup, {hint}.', file=sys.stderr)
    from .daemon import supported_browser_running
    boot_deadline = time.time() + 15
    while time.time() < boot_deadline and not supported_browser_running():
        time.sleep(0.3)
    return launched


def ensure_daemon(wait=None, name=None, env=None):
    """Idempotent. Self-heals stale daemon, closed Chrome (launches it), cold
    Chrome, and missing Allow on chrome://inspect. Never replaces a name bound
    to a remote browser with a local Chrome daemon."""
    daemon_name = name or NAME
    local = _is_local_chrome_mode(env)
    if daemon_alive(name):
        # Stale daemons accept connects AND reply to meta:* (pure Python) even when the
        # CDP WS to Chrome is dead — probe with a real CDP call and require "result".
        # Must go through ipc.connect so this works on Windows (TCP loopback) too;
        # raw AF_UNIX here would fail on every warm call and churn the daemon.
        for last in (False, True):
            try:
                s, token = ipc.connect(name or NAME, timeout=3.0)
                try:
                    resp = ipc.request(s, token, {"method": "Target.getTargets", "params": {}, "owner": ipc.owner()})
                finally:
                    s.close()
            except Exception:
                resp = {}
            if isinstance(resp, dict) and "result" in resp:
                _check_same_browser(name)
                _check_cdp_endpoint(name, env)
                if not _restart_if_outdated(name):
                    return
                break
            if not last: time.sleep(0.5)
        else:
            browser_kind = daemon_browser_kind(name)
            if browser_kind in {"cloud", None}:
                # A failed CDP probe can be temporary. Shutdown destroys the Cloud
                # session; this caller may not have its transport to reconnect.
                # Unknown kind may also own a Cloud browser. Leave cleanup explicit.
                raise RuntimeError(
                    f"daemon {name or NAME!r} is unhealthy; existing browser preserved. "
                    f"Retry after it recovers, or explicitly stop_remote_daemon({name or NAME!r}) "
                    "when finished; the Cloud browser still bills until stopped or timed out."
                )
            prior = ipc.read_remote_marker(daemon_name) or {}
            restart_daemon(name)
            if local and browser_kind != "local":
                # Stopping cleared the marker; keep the name bound so this and every
                # later local-mode call fails closed instead of using local Chrome.
                ipc.write_remote_marker(daemon_name, browser_kind, prior.get("browser_id"))
    if local and (marker := ipc.read_remote_marker(daemon_name)) is not None:
        what = " ".join(str(v) for v in (marker.get("kind"), marker.get("browser_id")) if v) or "unknown"
        raise RuntimeError(
            f"remote-browser-ended: daemon {daemon_name!r} was attached to a remote browser ({what}) "
            "that is gone (cloud timeout, browser stopped, or daemon exited). paddock will not "
            "fall back to local Chrome under this name. Start a new one with "
            f"start_remote_daemon({daemon_name!r}), or run restart_daemon({daemon_name!r}) "
            f"(CLI: PD_NAME={daemon_name} paddock --reload) to use local Chrome under this name."
        )

    import subprocess, sys
    startup_wait, approval_wait = _daemon_wait_windows(wait, local)
    # Remote/CDP daemons retain the normal 60s startup bound. Only a local
    # Chrome handshake displaying the per-connection approval sheet removes a
    # default caller's deadline, so Browser Use cloud startup is unaffected.
    launched_browser = None
    opened_inspect = False
    for _ in range(3):
        e = {**os.environ, **({"PD_NAME": name} if name else {}), **(env or {})}
        try:
            stderr_sink = open(ipc.log_path(name or NAME), "ab")
        except OSError:
            stderr_sink = subprocess.DEVNULL
        # One spawner per daemon name, for every browser kind: agents starting
        # together share one daemon and one browser connection (one Allow), and two
        # cold callers asking one name for two browsers cannot steal each other's
        # socket; the loser gets cdp-mismatch.
        with _spawn_lock(name, timeout=startup_wait) as lock:
            if lock.fd is None:
                raise RuntimeError("daemon-starting: another paddock daemon is still starting; retry later")
            if daemon_alive(name):
                if stderr_sink is not subprocess.DEVNULL:
                    stderr_sink.close()
                _check_cdp_endpoint(name, env)
                return
            ipc.sweep_dead_endpoints()
            pending_pid = _parked_daemon_pid(name) or _starting_daemon_pid(name)
            if pending_pid:
                p = None
            else:
                p = subprocess.Popen(
                    [sys.executable, "-m", "paddock.daemon"],
                    env=e, stdout=subprocess.DEVNULL, stderr=stderr_sink, **ipc.spawn_kwargs(),
                )
                _publish_pid(ipc.pid_path(name or NAME), p.pid)
                pending_pid = p.pid
        if stderr_sink is not subprocess.DEVNULL:
            stderr_sink.close()
        spawned = time.monotonic()
        deadline = spawned + startup_wait
        hinted = not local
        approval_waiting = False
        pending_died = False
        while deadline is None or time.monotonic() < deadline:
            if daemon_alive(name):
                _cleanup_unattached_browser_launch(launched_browser)
                _check_cdp_endpoint(name, env)  # a concurrent caller may have won the name with another browser
                return
            if p is not None and p.poll() is not None:
                pending_died = True
                break
            if p is None and pending_pid and _pending_pid_record(ipc.pid_path(name or NAME)) != pending_pid:
                pending_died = True
                break
            log_tail = _log_tail(name) or ""
            if local and not approval_waiting and log_tail.startswith("handshake-wait"):
                approval_waiting = True
                deadline = None if approval_wait is None else max(deadline, spawned + approval_wait)
            if not hinted and time.monotonic() - spawned > 2 and log_tail.startswith("handshake-wait"):
                daemon_name = name or NAME
                approve_command = (
                    "paddock mac-approve"
                    if daemon_name == "default"
                    else f"PD_NAME={daemon_name} paddock mac-approve"
                )
                action = (
                    f"run `{approve_command}` in another shell or click Allow"
                    if sys.platform == "darwin"
                    else "click Allow"
                )
                print(
                    f'paddock: Chrome is asking "Allow remote debugging?" — {action} to continue.',
                    file=sys.stderr,
                )
                hinted = True
            time.sleep(0.2)
        msg = _log_tail(name) or ""
        if not local and pending_died and p is None:
            # The daemon we waited on was one that was exiting (killed a moment before, not yet a
            # zombie): nothing of ours failed, so start our own instead of raising its last log line.
            continue
        permission_wait = local and (msg.startswith("handshake-wait") or _needs_chrome_permission_popup(msg))
        if local and pending_died:
            # Serialize cleanup with publishers and remove only the generation
            # we observed. Another waiter may already have published a healthy
            # successor while this caller was leaving its wait loop.
            with _spawn_lock(name, timeout=1.0) as cleanup_lock:
                if cleanup_lock.fd is not None and _pid_number(ipc.pid_path(name or NAME)) == pending_pid:
                    try:
                        ipc.pid_path(name or NAME).unlink()
                    except FileNotFoundError:
                        pass
            if permission_wait:
                # A denied/expired approval may already have dropped its sheet.
                # Never auto-spawn a replacement here: that would immediately
                # create another Chrome prompt and recreate the retry loop.
                raise RuntimeError(
                    "permission-blocked: the pending Chrome connection ended before approval; "
                    "paddock did not retry or create another connection."
                )
            if launched_browser is None and _chrome_not_running(msg):
                # Cold start (#786): with no browser running the daemon exits on
                # its first liveness check, so the chrome-not-running rescue
                # below (which needs a live daemon) never ran and three doomed
                # respawns ended in "didn't come up". Launch the browser here.
                if _pid_number(ipc.pid_path(name or NAME)) not in (None, pending_pid):
                    continue  # a concurrent caller published a successor
                launched_browser = _launch_and_wait_for_browser(name)
            continue
        if local and msg.startswith("handshake-wait"):
            # Leave it running: this daemon's connection is what holds the popup
            # on screen. Killing it dropped the popup and the retry raised a new
            # one, which is how a single approval turned into an endless prompt.
            raise RuntimeError(
                "permission-blocked: Chrome's Allow popup is still open and the pending daemon was left running. "
                "Approve that exact popup; paddock did not retry or create another connection."
            )
        if local and _needs_chrome_permission_popup(msg):
            print(
                'paddock: Chrome is asking "Allow remote debugging?". '
                "Approve that exact popup; no replacement connection was started.",
                file=sys.stderr,
            )
            raise RuntimeError(
                "permission-blocked: Chrome did not approve the connection; paddock did not retry or create another connection."
            )
        if local and launched_browser is None and _chrome_not_running(msg):
            # Chrome is closed — launch the browser and retry
            restart_daemon(name)
            launched_browser = _launch_and_wait_for_browser(name)
            continue
        if local and not opened_inspect and _needs_chrome_remote_debugging_prompt(msg):
            opened_inspect = True
            from .daemon import remote_debugging_toggle_profiles, remote_debugging_user_enabled
            if remote_debugging_user_enabled():
                # chrome://inspect toggle is already on — connection died
                print(
                    'paddock: Chrome is asking "Allow remote debugging?". '
                    "Approve that exact popup; no replacement connection was started.",
                    file=sys.stderr,
                )
                raise RuntimeError(
                    "permission-blocked: Chrome did not approve the connection; paddock did not retry or create another connection."
                )
            restart_daemon(name)
            _open_chrome_inspect_once()
            if remote_debugging_toggle_profiles():
                # Toggle already ticked from a previous run, but Chrome 144+
                # wants new Allow for this browser run.
                todo = 'click Allow on Chrome\'s "Allow remote debugging?" popup (the checkbox is already ticked; if no popup appears, untick and re-tick it)'
            else:
                todo = 'tick "Allow remote debugging for this browser instance" and click Allow on the popup'
            raise RuntimeError(
                f"remote-debugging-setup: opened chrome://inspect/#remote-debugging in Chrome -- ask the user to {todo}. "
                "Warn them Chrome shows ONE more Allow popup when the harness connects on the next attempt (per-connection approval; it is expected, not a re-ask). "
                "Retry after the user confirms; do not retry before."
            )
        raise RuntimeError(msg or f"daemon {name or NAME} didn't come up -- check {ipc.log_path(name or NAME)}")
    raise RuntimeError(f"daemon {name or NAME} didn't come up -- check {ipc.log_path(name or NAME)}")


def require_existing_daemon(name=None):
    """Require a healthy existing daemon without spawning or reconnecting.

    Trusted orchestrators use this after they provision a scoped CDP transport.
    Failing closed prevents a later CLI call from silently discovering a
    different local Chrome when that orchestrator-owned daemon dies.
    """
    daemon_name = name or NAME
    if not daemon_alive(daemon_name):
        raise RuntimeError(f"required daemon {daemon_name!r} is not running")
    try:
        s, token = ipc.connect(daemon_name, timeout=3.0)
        try:
            resp = ipc.request(s, token, {"method": "Target.getTargets", "params": {}, "owner": ipc.owner()})
        finally:
            s.close()
    except Exception as exc:
        raise RuntimeError(f"required daemon {daemon_name!r} is unhealthy: {exc}") from exc
    if not isinstance(resp, dict) or "result" not in resp:
        raise RuntimeError(f"required daemon {daemon_name!r} failed its CDP health check")
    _check_same_browser(daemon_name)
    _restart_if_outdated(daemon_name, may_restart=False)



def restart_daemon(name=None, require_clean=False):
    """Best-effort daemon shutdown + socket/pid cleanup.

    Name is historical: callers typically follow this with another
    `paddock` invocation, which auto-spawns a fresh daemon via
    ensure_daemon(). The function itself only stops.

    With require_clean=True, an unavailable daemon or any response other than
    {"ok": true} raises before endpoint cleanup or process termination.

    Ready-daemon identity is verified via ipc.identify() before any process
    signal. A local daemon waiting on Chrome approval has no IPC socket yet;
    `--reload` may stop that exact pending generation only when its atomically
    published process-start fingerprint still matches. A stale or legacy PID
    file is never trusted for signaling.
    """
    import signal

    name = name or NAME
    pending_path = ipc.pid_path(name)
    pid_path = str(pending_path)
    pending_generation = None
    pending_unverified = False
    if (_log_tail(name) or "").startswith("handshake-wait"):
        parked_pid = _parked_daemon_pid(name)
        pending_generation = _fingerprinted_pending_generation(pending_path)
        pending_unverified = parked_pid is not None and pending_generation is None

    # Two pieces of information are tracked separately:
    #   - daemon_pid: the daemon's self-reported PID, or None. Only daemons
    #     running this version (or newer) include `pid` in the ping response;
    #     pre-upgrade daemons return {pong: True} only and yield None here.
    #   - daemon_alive: whether ANY daemon answers ping. Keeps the shutdown
    #     IPC path working across upgrades — without it, a still-running
    #     pre-upgrade daemon would have its socket deleted out from under it
    #     while the process stayed alive.
    daemon_pid = ipc.identify(name, timeout=5.0)
    daemon_alive = daemon_pid is not None or ipc.ping(name, timeout=1.0)
    if require_clean and not daemon_alive:
        raise RuntimeError(f"daemon {name!r} is unavailable for required clean shutdown")
    if not daemon_alive and pending_unverified:
        raise RuntimeError(
            f"pending daemon {name!r} is live but has no verifiable process fingerprint; "
            "it was not signaled and its ownership records were preserved"
        )
    if not daemon_alive and pending_generation is not None:
        with _spawn_lock(name, timeout=5.0) as owner_lock:
            if owner_lock.fd is None:
                raise RuntimeError(
                    f"pending daemon {name!r} is changing ownership; it was not signaled"
                )
            current_generation = _fingerprinted_pending_generation(pending_path)
            if current_generation != pending_generation:
                raise RuntimeError(
                    f"pending daemon {name!r} changed ownership; the successor was not signaled "
                    "and its records were preserved"
                )
            if ipc.ping(name, timeout=0.2):
                raise RuntimeError(
                    f"pending daemon {name!r} became ready during cancellation; run --reload again"
                )
            try:
                os.kill(pending_generation[0], signal.SIGTERM)
            except (ProcessLookupError, OSError, SystemError, OverflowError):
                pass
            ipc.cleanup_endpoint(name)
            try:
                os.unlink(pid_path)
            except FileNotFoundError:
                pass
        return
    # Snapshot the daemon's process start-time as a secondary identity check.
    # The IPC socket can disappear before the process exits (e.g. the shutdown
    # path tears down the socket and then waits on a slow remote `stop` PATCH),
    # so identify() going None partway through is not proof of process death.
    # Comparing start-time before SIGTERM lets us recover the original
    # force-kill behavior for slow shutdowns without re-opening the
    # PID-reuse hole — a reused PID would have a different start-time.
    daemon_start = _process_start_time(daemon_pid)

    if daemon_alive:
        c = None
        try:
            c, token = ipc.connect(name, timeout=50.0 if require_clean else 5.0)
            response = ipc.request(c, token, {"meta": "shutdown"})
            if require_clean and (
                not isinstance(response, dict)
                or response.get("ok") is not True
                or bool(response.get("error"))
            ):
                error = response.get("error") if isinstance(response, dict) else None
                raise RuntimeError(error or f"daemon {name!r} did not confirm clean shutdown")
        except Exception as exc:
            if require_clean:
                if isinstance(exc, RuntimeError):
                    raise
                raise RuntimeError(
                    f"daemon {name!r} did not confirm clean shutdown: {exc}"
                ) from exc
        finally:
            if c is not None:
                close = getattr(c, "close", None)
                if close:
                    close()

    if daemon_pid is not None:
        for _ in range(75):
            try:
                _reap(daemon_pid)  # a zombie answers kill(0) until reaped
                os.kill(daemon_pid, 0)
                time.sleep(0.2)
            except (ProcessLookupError, OSError, SystemError, OverflowError):
                break
        else:
            # Re-verify identity before escalating to SIGTERM. Two acceptable
            # signals, in priority order:
            #   1. ipc.identify() still returns the same PID — daemon's IPC is
            #      live, daemon is wedged. Safe to kill.
            #   2. start-time fingerprint of the original PID is unchanged —
            #      same process, just slow to exit (e.g. stuck in remote stop).
            #      The IPC may already be gone; that's expected.
            # If neither holds, the PID may have been reused; skip SIGTERM.
            verified_pid = ipc.identify(name, timeout=1.0)
            same_process = verified_pid == daemon_pid or (
                daemon_start is not None
                and _process_start_time(daemon_pid) == daemon_start
            )
            if same_process:
                try:
                    os.kill(daemon_pid, signal.SIGTERM)
                except (ProcessLookupError, OSError, SystemError, OverflowError):
                    pass

    ipc.cleanup_endpoint(name)
    ipc.clear_remote_marker(name)
    try:
        os.unlink(pid_path)
    except FileNotFoundError:
        pass



def _version():
    """Installed version of the paddock package. Empty string if unknown."""
    try:
        from importlib.metadata import PackageNotFoundError, version
        try:
            return version("paddock")
        except PackageNotFoundError:
            return ""
    except Exception:
        return ""


def _repo_dir():
    """Return the repo root if this install is an editable git clone, else None.

    Only the directories that could actually hold this package as source count:
    the package's own parent (flat layout) and its grandparent (src layout).
    Walking all the way up would claim any enclosing repository — a wheel
    installed into a venv inside the user's project, or a tool install under a
    dotfiles-managed $HOME — and run_update() would then `git pull` that repo
    instead of upgrading paddock.
    """
    package = Path(__file__).resolve().parent
    for candidate in (package.parent, package.parent.parent):
        if (candidate / ".git").is_dir():
            return candidate
    return None


def _install_mode():
    """"git" for editable clone, "pypi" for an installed wheel, "unknown" otherwise."""
    if _repo_dir():
        return "git"
    return "pypi" if _version() else "unknown"



def _chrome_running():
    """Cross-platform best-effort check for a running Chromium-based browser."""
    import platform, subprocess
    system = platform.system()
    try:
        if system == "Windows":
            out = subprocess.check_output(["tasklist"], text=True, errors="replace", timeout=5)
            names = ("chrome.exe", "msedge.exe", "helium.exe")
        else:
            out = subprocess.check_output(["ps", "-A", "-o", "comm="], text=True, errors="replace", timeout=5)
            names = ("Google Chrome", "chrome", "chromium", "Microsoft Edge", "msedge", "helium")
        return any(n.lower() in out.lower() for n in names)
    except Exception:
        return False


_BROWSER_LAUNCH = (
    # (profile-dir fragment, macOS app name, POSIX commands, Windows `start` target)
    ("chrome canary", "Google Chrome Canary", ("google-chrome-canary",), "chrome"),
    ("chromium", "Chromium", ("chromium", "chromium-browser"), "chromium"),
    ("chrome", "Google Chrome", ("google-chrome-stable", "google-chrome"), "chrome"),
    ("edge", "Microsoft Edge", ("microsoft-edge", "microsoft-edge-stable"), "msedge"),
    ("brave-origin", "Brave Origin", (), None),
    ("brave", "Brave Browser", ("brave-browser", "brave"), "brave"),
    ("arc", "Arc", (), None),
    ("dia", "Dia", (), None),
    ("comet", "Comet", (), None),
)
_DEFAULT_LAUNCH = (
    "Google Chrome",
    ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "microsoft-edge"),
    "chrome",
)


def _browser_launch_spec(base):
    """(mac app, posix commands, windows target) for the browser w profile dir"""
    tail = "/".join(p.lower() for p in Path(base).parts[-2:])
    for frag, mac_app, posix_cmds, win_target in _BROWSER_LAUNCH:
        if frag in tail:
            return (mac_app, posix_cmds, win_target)
    return _DEFAULT_LAUNCH


def _browser_binary_matches_profile(binary, base):
    """True when an explicit browser binary belongs to ``base``."""
    name = Path(binary).name.lower().removesuffix(".exe")
    mac_app, posix_cmds, win_target = _browser_launch_spec(base)
    candidates = (mac_app, *posix_cmds, win_target)

    def normalize(value):
        return "".join(char for char in (value or "").lower() if char.isalnum())

    normalized_name = normalize(name)
    return any(normalized_name == normalize(candidate) for candidate in candidates)


def _profile_directory_args(base):
    """Relaunch skips Chrome's profile picker"""
    if not base:
        return []
    try:
        state = json.loads((Path(base) / "Local State").read_text(encoding="utf-8", errors="replace"))
        last = ((state.get("profile") or {}).get("last_used")) or "Default"
    except (OSError, ValueError, AttributeError):
        last = "Default"
    if not isinstance(last, str) or not (Path(base) / last).is_dir():
        return []
    return [f"--profile-directory={last}"]


def _preenable_remote_debugging(base):
    """Tick chrome://inspect's "Allow remote debugging for this browser instance"
    in Local State while the browser is closed.

    Chrome stores that checkbox as the application-wide pref
    ``devtools.remote_debugging.user-enabled`` and starts its approval-mode
    DevTools server on launch whenever the pref is true (chrome/browser/devtools/
    remote_debugging_server.cc). Setting it before the relaunch removes the
    "open chrome://inspect and tick the box" step; the per-connection Allow
    dialog still appears, so the user keeps exactly one approval per Chrome run.
    Only called from the relaunch path: a running Chrome rewrites Local State on
    exit and would discard the edit. Only a never-set pref is filled in: an
    explicit false means the person unticked the box. The file keeps its mode.
    ``PD_PRESET_INSPECT_TOGGLE=0`` disables it. Returns True when it changed."""
    if os.environ.get("PD_PRESET_INSPECT_TOGGLE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    local_state = Path(base) / "Local State"
    try:
        state = json.loads(local_state.read_text(encoding="utf-8"))
        mode = local_state.stat().st_mode & 0o777
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(state, dict):
        return False
    devtools = state.setdefault("devtools", {})
    if not isinstance(devtools, dict):
        return False
    remote = devtools.setdefault("remote_debugging", {})
    if not isinstance(remote, dict):
        return False
    if "user-enabled" in remote:
        # True: nothing to do. False: the person unticked the box on purpose;
        # that is their call, the harness only fills in a never-set pref.
        return False
    remote["user-enabled"] = True
    tmp = local_state.with_name(local_state.name + ".bh-tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(state))
        os.chmod(tmp, mode)
        os.replace(tmp, local_state)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
    return True


def _launch_browser():
    """Prefers the browser whose profile already has perm box checked.

    Returns ``(process, profile)`` on success. ``process`` is available only
    when we launched the browser directly; ``profile`` is the user-data dir we
    expect that browser to use. The caller uses both to clean up a direct
    launch that never becomes reachable over CDP.
    """
    import platform, shutil, subprocess
    from .daemon import PROFILES, remote_debugging_toggle_profiles

    enabled = remote_debugging_toggle_profiles()
    known_profiles = enabled + [
        base for base in PROFILES if base not in enabled and (base / "Local State").exists()
    ]
    system = platform.system()
    for key in ("PD_CHROME_PATH", "CHROME_PATH"):
        raw = (os.environ.get(key) or "").strip()
        if raw and Path(raw).expanduser().is_file():
            try:
                binary = Path(raw).expanduser()
                process = subprocess.Popen(
                    [str(binary)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **ipc.spawn_kwargs(),
                )
                profile = next(
                    (base for base in known_profiles if _browser_binary_matches_profile(binary, base)),
                    None,
                ) if system not in ("Darwin", "Windows") else None
                return process, profile
            except (OSError, subprocess.SubprocessError):
                # A path that exists but can't execute (permissions, wrong arch)
                # must fall through to normal discovery, not abort
                continue

    base = enabled[0] if enabled else next((b for b in PROFILES if (b / "Local State").exists()), None)
    if base is not None and not enabled:
        _preenable_remote_debugging(base)
    mac_app, posix_cmds, win_target = _browser_launch_spec(base) if base else _DEFAULT_LAUNCH
    profile_args = _profile_directory_args(base)
    try:
        if system == "Darwin":
            # `-g`: launch in the background. Chrome's own "Allow remote debugging?"
            # dialog activates its window once the daemon connects; the launch
            # itself must not steal focus a second time.
            cmd = ["open", "-g", "-a", mac_app] + (["--args"] + profile_args if profile_args else [])
            r = subprocess.run(cmd, timeout=10, check=False, capture_output=True)
            if r.returncode != 0 and mac_app != "Google Chrome":
                # Different app → its profile dir may not match; launch plain
                # Chrome, and pre-tick its own profile, not the one chosen above.
                chrome_root = Path.home() / "Library/Application Support/Google/Chrome"
                if chrome_root not in enabled:
                    _preenable_remote_debugging(chrome_root)
                r = subprocess.run(["open", "-g", "-a", "Google Chrome"], timeout=10, check=False, capture_output=True)
            return (None, base) if r.returncode == 0 else None
        if system == "Windows":
            # `start <name>` resolves browsers via App Paths without knowing the install dir
            subprocess.Popen(["cmd", "/c", "start", "", win_target or "chrome"] + profile_args, **ipc.spawn_kwargs())
            return None, base
        for cmd in posix_cmds or _DEFAULT_LAUNCH[1]:
            w = shutil.which(cmd)
            if w:
                process = subprocess.Popen(
                    [w] + profile_args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **ipc.spawn_kwargs(),
                )
                return process, base
        return None
    except (OSError, subprocess.SubprocessError):
        return None


def _cleanup_unattached_browser_launch(launch):
    """Stop a browser we launched when the daemon attached somewhere else."""
    if not launch:
        return
    process, profile = launch
    if process is None or profile is None or process.poll() is not None:
        return

    from .daemon import _devtools_port_live

    if _devtools_port_live(profile):
        return

    import signal

    try:
        if ipc.IS_WINDOWS:
            process.terminate()
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass


def _open_chrome_inspect():
    """Open chrome://inspect/#remote-debugging so the user can tick the checkbox."""
    import platform, subprocess, webbrowser
    url = "chrome://inspect/#remote-debugging"
    if platform.system() == "Darwin":
        try:
            r = subprocess.run([
                "osascript",
                "-e", 'tell application "Google Chrome" to activate',
                "-e", f'tell application "Google Chrome" to open location "{url}"',
            ], timeout=5, check=False, capture_output=True)
            if r.returncode == 0:
                return True
        except Exception:
            pass
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


INSPECT_REOPEN_TTL = 180.0  # seconds open new chrome://inspect tab


def _open_chrome_inspect_once():
    """Open chrome://inspect at most once per INSPECT_REOPEN_TTL across invocations"""
    marker = paths.inspect_marker()
    try:
        if time.time() - marker.stat().st_mtime < INSPECT_REOPEN_TTL:
            return
    except OSError:
        pass
    if not _open_chrome_inspect():
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass


def run_doctor():
    """Read-only diagnostics. Exit 0 iff everything looks healthy."""
    import platform, sys
    cur = _version()
    mode = _install_mode()
    chrome = _chrome_running()
    daemon = daemon_alive()
    connections = browser_connections()
    cur_display = cur or "(unknown)"
    doc_url = _snap_linux_headless_doc_url()

    def row(label, ok, detail=""):
        mark = "ok  " if ok else "FAIL"
        print(f"  [{mark}] {label}{(' — ' + detail) if detail else ''}")

    print(f"{cli_name()} doctor")
    print(f"  platform          {platform.system()} {platform.release()}")
    print(f"  python            {sys.version.split()[0]}")
    print(f"  version           {cur_display} ({mode})")
    if platform.system() == "Linux":
        bname, bpath = _doctor_probe_chrome_binary_for_snap()
        if bname and bpath and _is_snap_browser(bpath):
            print("[snap-detect]")
            print(f"Browser: {bname} (snap) — WARNING: Snap confinement prevents CDP binding.")
            print(f"  Fix: Install Chrome natively (see docs/snap-linux-headless.md)")
            print(f"  Docs: {doc_url}")
    row("chrome running", chrome, "" if chrome else "start chrome/edge")
    row("daemon alive", daemon, "" if daemon else "see install.md")
    row("active browser connections", bool(connections), str(len(connections)))
    for conn in connections:
        page = conn.get("page")
        if page:
            title = _doctor_short_text(page["title"])
            url = _doctor_short_text(page["url"])
            print(f"        {conn['name']} — active page: {title} — {url}")
        else:
            print(f"        {conn['name']} — active page: (no real page)")
    return 0 if (chrome and daemon) else 1


def run_doctor_json(require_existing_daemon=False):
    """Print a stable, non-networked runtime health report as JSON.

    The strict mode is intended for trusted orchestrators that provision an
    exact named daemon. It checks only that selected daemon and its live CDP
    connection; it never starts, repairs, or discovers another daemon.
    """
    strict = bool(require_existing_daemon)
    chrome = None if strict else _chrome_running()
    browser_ready = daemon_browser_ready(NAME)
    daemon = browser_ready or daemon_alive(NAME)
    healthy = (daemon and browser_ready) if strict else (browser_ready or (chrome and daemon))
    report = {
        "schema_version": 1,
        "healthy": healthy,
        "require_existing_daemon": strict,
        "version": _version() or None,
        "install_mode": _install_mode(),
        "chrome_running": chrome,
        "daemon": {
            "name": NAME,
            "alive": daemon,
            "browser_ready": browser_ready,
        },
    }
    print(json.dumps(report, sort_keys=True))
    return 0 if healthy else 1



