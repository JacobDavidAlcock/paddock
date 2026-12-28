"""CDP WS holder + IPC relay (Unix socket on POSIX, TCP loopback on Windows). One daemon per PD_NAME."""
import asyncio, json, os, platform, re, signal, socket, sys, time, urllib.error, urllib.request
from urllib.parse import urlparse
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import _ipc as ipc
from ._ipc import _cdp_keys, _safe_connection_label
from . import paths, popup
from .pace import PACES
from .picker import Picker
from cdp_use.client import CDPClient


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
SOCK = ipc.sock_addr(NAME)
LOG = str(ipc.log_path(NAME))
PID = str(ipc.pid_path(NAME))
STATE = ipc.state_path(NAME)  # tab handles, so they survive a daemon restart
BUF = 500
_MAC_PROFILES = (
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Google/Chrome Canary",
    "Library/Application Support/Comet",
    "Library/Application Support/Arc/User Data",
    "Library/Application Support/Dia/User Data",
    "Library/Application Support/Microsoft Edge",
    "Library/Application Support/Microsoft Edge Beta",
    "Library/Application Support/Microsoft Edge Dev",
    "Library/Application Support/Microsoft Edge Canary",
    "Library/Application Support/BraveSoftware/Brave-Browser",
    "Library/Application Support/BraveSoftware/Brave-Origin",
)
_LINUX_PROFILES = (
    ".config/google-chrome",
    ".config/chromium",
    ".config/chromium-browser",
    ".config/microsoft-edge",
    ".config/microsoft-edge-beta",
    ".config/microsoft-edge-dev",
    ".var/app/org.chromium.Chromium/config/chromium",
    ".var/app/com.google.Chrome/config/google-chrome",
    ".var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser",
    ".var/app/com.microsoft.Edge/config/microsoft-edge",
)
_WINDOWS_PROFILES = (  # relative to %LOCALAPPDATA%; SxS = Canary channel
    "Google/Chrome/User Data",
    "Google/Chrome SxS/User Data",
    "Google/Chrome Beta/User Data",
    "Google/Chrome Dev/User Data",
    "Chromium/User Data",
    "Microsoft/Edge/User Data",
    "Microsoft/Edge Beta/User Data",
    "Microsoft/Edge Dev/User Data",
    "Microsoft/Edge SxS/User Data",
    "BraveSoftware/Brave-Browser/User Data",
)


def _publish_own_pid(path=PID, pid=None):
    """Atomically retain or publish this daemon's PID record.

    The parent may already have published a process-start fingerprint while
    holding the spawn lock. Never truncate that record: another cold caller
    must not observe an empty PID file and start a sibling daemon.
    """
    pid = pid or os.getpid()
    target = Path(path)
    try:
        published = target.read_text()
        try:
            published_pid = int(json.loads(published)["pid"])
        except (json.JSONDecodeError, TypeError, KeyError):
            published_pid = int(published.split()[0])
    except (FileNotFoundError, OSError, ValueError, IndexError):
        published = str(pid)
        published_pid = pid
    if published_pid != pid:
        published = str(pid)
    tmp = target.with_name(f"{target.name}.{pid}.tmp")
    tmp.write_text(published)
    os.replace(tmp, target)


def profile_dirs(system=None):
    system = system or platform.system()
    if system == "Windows":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        return [local / p for p in _WINDOWS_PROFILES]
    if system == "Darwin":
        return [Path.home() / p for p in _MAC_PROFILES]
    return [Path.home() / p for p in _LINUX_PROFILES]


PROFILES = profile_dirs()
INTERNAL = ("chrome://", "chrome-untrusted://", "devtools://", "chrome-extension://", "about:")
BROWSER_KIND = "cdp" if (os.environ.get("PD_CDP_WS") or os.environ.get("PD_CDP_URL")) else "local"
# PD_OWNS_BROWSER=1: whoever spawned this daemon launched its PD_CDP_WS/PD_CDP_URL
# browser for it, so an idle exit closes that browser. Never applies to a
# user's Chrome found through DevToolsActivePort (BROWSER_KIND "local").
OWNS_BROWSER = BROWSER_KIND == "cdp" and os.environ.get("PD_OWNS_BROWSER", "").strip().lower() in {"1", "true", "yes", "on"}
# Chrome 144+ shows a per-connection popup, and the connection that raised it is
# the only thing keeping it on screen. There is deliberately no approval
# deadline: expiry would drop the sheet and make a later attempt create another
# connection and another prompt. Chrome/process death and explicit cancellation
# still terminate the pending connection.
LOCAL_HANDSHAKE_TIMEOUT = None
# A 403 within this many seconds of connecting means Chrome had no window to show
# the Allow dialog in (cold launch), not that a person clicked Cancel. /json is 404
# in approval mode, so timing is the only signal; a wrong guess costs at most
# EARLY_DENIAL_RETRIES extra dialogs.
EARLY_DENIAL_WINDOW = 3.0
EARLY_DENIAL_RETRIES = 5
EARLY_DENIAL_DELAY = 2.0
# How long get_ws_url() keeps waiting for DevToolsActivePort before giving up
NO_TOGGLE_GRACE = 3
TOGGLE_BOOT_GRACE = 12
TAB_IDLE = float(os.environ.get("PD_TAB_IDLE", os.environ.get("PD_OWNER_IDLE", 1800)))  # s before an unused tab's session is detached
TAB_FORGET = 86400.0  # s a closed tab's handle keeps explaining what happened to it
TAB_ACTIVE = 300.0  # s a driven tab counts as in use (ping "active": no restart under it)
IDLE_EXIT = float(os.environ.get("PD_IDLE_EXIT", 1800))  # seconds before an unused named local daemon exits (CDP: only if set)
SWEEP_EVERY = min(60, TAB_IDLE, IDLE_EXIT)
MARKS = ("deliverable", "handoff")  # stays open for the person / the person should act in it now
# Read-only methods that are safe to repeat when a navigation swaps the document under them.
IDEMPOTENT = {"Page.captureScreenshot", "Page.getLayoutMetrics", "Accessibility.getFullAXTree", "Accessibility.queryAXTree",
              "DOM.getDocument", "DOM.getBoxModel", "DOM.describeNode", "DOM.querySelector", "DOM.querySelectorAll",
              "DOM.resolveNode", "DOM.getContentQuads"}
TRANSIENT_ERRORS = ("Execution context was destroyed", "Cannot find context with specified id", "Could not find node with given id",
                    "No node with given id found", "Inspected target navigated or closed", "Cannot find default execution context")
TRANSIENT_RETRIES = 3
BROWSER_DOMAINS = ("Browser.", "SystemInfo.")  # browser-wide CDP domains: sent without a tab session
JOURNAL_BUF = 200  # actions remembered per tab for `paddock log` and `paddock watch`
REPLAY = os.environ.get("PD_REPLAY") != "0"  # record agent tabs (rrweb, in the isolated world) for `paddock replay`
REPLAY_DAYS = float(os.environ.get("PD_REPLAY_DAYS", 3))
REPLAY_EVERY = 1.5  # seconds between collections of each active tab's recorded events
JOURNAL_DAYS = float(os.environ.get("PD_JOURNAL_DAYS", 7))  # days of journal files kept on disk
# Requests that only read harness state: not actions, so not journaled.
QUIET = {"ping", "trail", "network_log", "console", "drain_events", "pending_dialog", "network", "session", "current_tab", "journal", "live", "frame", "tabs",
         "ask_status", "notes", "unread_notes", "frames", "responses", "contexts", "connection_status", "iframe_target"}
# PD_READONLY=1: agents may look but not act. js() is trusted code and still runs.
READONLY_METHODS = {"Page.handleJavaScriptDialog", "DOM.setFileInputFiles", "DOM.setAttributeValue", "DOM.setAttributesAsText", "DOM.setNodeValue",
                    "DOM.setOuterHTML", "DOM.removeNode", "Page.setDownloadBehavior", "Browser.setDownloadBehavior"}


def _hosts(name):
    return [h.strip().lower() for h in os.environ.get(name, "").split(",") if h.strip()]


def _host_matches(host, pattern):
    """`bank.com` matches bank.com and its subdomains; globs (`*.bank.*`) match as fnmatch."""
    import fnmatch
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatch(host, pattern)
    return host == pattern or host.endswith("." + pattern)


def policy_error(url):
    """Why PD_ALLOW / PD_DENY refuse `url`, or None. Only http(s) pages are judged."""
    try:
        u = urlparse(url)
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname:
        return None
    host = u.hostname.lower()
    if any(_host_matches(host, p) for p in _hosts("PD_DENY")):
        return f"blocked-domain: {host} is in PD_DENY. Nothing was sent. Ask the person before working on that site."
    allow = _hosts("PD_ALLOW")
    if allow and not any(_host_matches(host, p) for p in allow):
        return f"blocked-domain: {host} is not in PD_ALLOW ({', '.join(allow)}). Nothing was sent. Ask the person to allow it."
    return None


def _bare_url(url):
    """A URL without query or fragment: those can carry reset, login or magic-link tokens."""
    return url.split("#", 1)[0].split("?", 1)[0][:300]


def _clip(text, n=120):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def _summary(req, resp):
    """One line describing an action for the journal. Never typed text: it may be a password."""
    m, p = req.get("method"), req.get("params") or {}
    if m == "Page.navigate":
        return _bare_url(p.get("url", ""))
    if m == "Input.insertText":
        return f"{len(p.get('text', ''))} chars"
    if m == "Input.dispatchMouseEvent":
        return f"{p.get('type', '')} {p.get('x', 0):.0f},{p.get('y', 0):.0f}"
    if m == "Input.dispatchKeyEvent":
        key = p.get("key", "")
        return f"{p.get('type', '')} {'(char)' if len(key) == 1 or key == 'Shift' else key}"
    if m == "Runtime.evaluate":
        expr = p.get("expression", "")
        if expr.startswith("((limit, diff"):
            return "snapshot"
        if expr.startswith("((ref, action, text)"):
            hit = re.search(r'\)\((\"[^"]*\"), (\"\w+\")', expr)
            return f"ref {json.loads(hit.group(1))} {json.loads(hit.group(2))}" if hit else "ref"
        return f"script ({len(expr)} chars)"  # never its text: it can carry values the agent typed
    if m:
        return _clip(json.dumps(p)[:200], 80)
    meta = req.get("meta")
    keys = {"new_tab": ("context", "task"), "use_tab": ("use",), "release_tabs": ("tabs", "task"), "mark_tab": ("mark",),
            "close_tab": ("target",), "ask": ("kind", "message"), "answer": ("answer",), "name_session": ("name",),
            "pace": ("pace",)}
    return _clip(" ".join(f"{k}={req[k]}" for k in keys.get(meta, ()) if req.get(k)))


def _notify(message):
    """A desktop notification, for ask_human() and approvals. Local only; PD_NOTIFY=0 turns it off."""
    if os.environ.get("PD_NOTIFY") == "0":
        return
    import shutil, subprocess
    try:
        if platform.system() == "Darwin":
            subprocess.Popen(["osascript", "-e", f"display notification {json.dumps(message)} with title \"Paddock\""],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "Paddock", message], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


ASK_IDLE = 60.0  # s after the agent last checked for its answer that a pop-up closes: nobody is waiting on it any more
APPROVAL_TTL = 300.0  # s an approval waits for the agent to collect it: an old yes must not cover a later click
POPUP_MIN = 0.4  # s; a pop-up that ends sooner failed to show, or caught a key meant for another window
REQUEST_HOLD = 120.0  # > the longest client wait (60 s screenshot)


def idle_timeout():
    """PD_IDLE_TIMEOUT seconds (0 = off). Default: 30 min for a browser this
    daemon owns, off otherwise: a new daemon on a user's Chrome means another
    Allow popup, and other callers keep daemons attached on purpose."""
    raw = os.environ.get("PD_IDLE_TIMEOUT", "").strip()
    if raw:
        try:
            seconds = float(raw)
            return seconds if 0 < seconds < float("inf") else 0.0  # NaN too
        except ValueError:
            log(f"ignoring PD_IDLE_TIMEOUT={raw!r}: not a number of seconds")
    return 1800.0 if OWNS_BROWSER else 0.0


def _devtools_port_live(base):
    """True when something is listening on the profile's DevToolsActivePort port.

    A stale file left behind by a closed browser must not count as a running
    instance — it would route recovery to "click Allow" on a popup that can't
    exist."""
    try:
        port = int((base / "DevToolsActivePort").read_text(encoding="utf-8", errors="replace").splitlines()[0].strip())
    except (OSError, ValueError, IndexError):
        return False
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        return True
    except OSError:
        return False


def remote_debugging_user_enabled():
    """chrome://inspect's "Allow remote debugging" toggle

    True only when a toggle-on profile also has a live DevTools port.
    False if a profile records it off, None when no profile records it."""
    seen = None
    for base in PROFILES:
        try:
            state = json.loads((base / "Local State").read_text(encoding="utf-8", errors="replace"))
            enabled = ((state.get("devtools") or {}).get("remote_debugging") or {}).get("user-enabled")
        except (OSError, ValueError, AttributeError):
            continue
        if enabled is True and _devtools_port_live(base):
            return True
        if enabled is False:
            seen = False
    return seen


def remote_debugging_toggle_profiles():
    """Profile dirs whose chrome://inspect toggle is recorded on in Local State"""
    out = []
    for base in PROFILES:
        try:
            state = json.loads((base / "Local State").read_text(encoding="utf-8", errors="replace"))
            if ((state.get("devtools") or {}).get("remote_debugging") or {}).get("user-enabled") is True:
                out.append(base)
        except (OSError, ValueError, AttributeError):
            continue
    return out


def browser_running_for_profile(base):
    """True when a running browser instance holds this user-data-dir (POSIX)"""
    try:
        target = os.readlink(str(base / "SingletonLock"))
    except OSError:
        return False
    try:
        pid = int(target.rsplit("-", 1)[-1])
    except ValueError:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True  # pid exists but belongs to another user


def supported_browser_running():
    """Is any browser whose profile we scan actually running?"""
    if platform.system() == "Windows":
        # Chromium on Windows uses a named mutex instead of SingletonLock —
        import subprocess
        try:
            out = subprocess.check_output(["tasklist"], text=True, errors="replace", timeout=5).lower()
        except Exception:
            return True  # can't tell — assume running so recovery stays on the popup/toggle path
        return any(n in out for n in ("chrome.exe", "msedge.exe", "chromium.exe", "brave.exe", "helium.exe"))
    return any(browser_running_for_profile(base) for base in PROFILES)


def log(msg):
    open(LOG, "a", encoding="utf-8", errors="replace").write(f"{msg}\n")


async def _silent(coro):
    try:
        await coro
    except Exception:
        pass



def _ws_from_devtools_active_port(http_url: str) -> str | None:
    """When /json/version returns 404 (Chrome 147+ default profile), match DevToolsActivePort by port."""
    p = urlparse(http_url)
    want_port = str(p.port) if p.port else ""
    if not want_port:
        return None
    host = p.hostname or "127.0.0.1"
    if ":" in host:  # urlparse strips IPv6 brackets; restore them for the ws:// URL
        host = f"[{host}]"
    for base in PROFILES:
        try:
            active = (base / "DevToolsActivePort").read_text(encoding="utf-8", errors="replace").splitlines()
        except (FileNotFoundError, NotADirectoryError):
            continue
        port = active[0].strip() if active else ""
        ws_path = active[1].strip() if len(active) > 1 else ""
        if port == want_port and ws_path:
            return f"ws://{host}:{port}{ws_path}"
    return None


def get_ws_url():
    if url := os.environ.get("PD_CDP_WS"):
        return url
    if url := os.environ.get("PD_CDP_URL"):
        # HTTP DevTools endpoint (e.g. http://127.0.0.1:9333) — resolve to ws via /json/version.
        # Use this for a dedicated automation Chrome on a non-default profile, which avoids the
        # M144 "Allow remote debugging" dialog and the M136 default-profile lockdown.
        deadline = time.time() + 30
        last_err = None
        base_url = url.rstrip("/")
        while time.time() < deadline:
            try:
                return json.loads(urllib.request.urlopen(f"{base_url}/json/version", timeout=5).read())["webSocketDebuggerUrl"]
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code == 403:
                    raise RuntimeError("permission-blocked: Chrome is reachable, but the per-session Allow remote debugging popup has not been accepted")
                if e.code == 404 and (ws := _ws_from_devtools_active_port(url)):
                    return ws
                time.sleep(1)
            except Exception as e:
                last_err = e
                time.sleep(1)
        hint = "is the dedicated automation Chrome running? Launch it with --remote-debugging-port=<port> --user-data-dir=<dedicated dir>"
        if platform.system() == "Windows":
            hint += "; on Windows also check that a firewall/antivirus isn't blocking localhost connections"
        raise RuntimeError(f"PD_CDP_URL={url} unreachable after 30s: {last_err} -- {hint}")
    deadline = time.time() + 30
    next_liveness_check = 0.0
    while time.time() < deadline:
        for base in PROFILES:
            try:
                active = (base / "DevToolsActivePort").read_text(encoding="utf-8", errors="replace").splitlines()
            except (FileNotFoundError, NotADirectoryError):
                continue
            port = active[0].strip() if active else ""
            ws_path = active[1].strip() if len(active) > 1 else ""
            if not port:
                continue
            # Resolve the live WS URL via /json/version instead of trusting the path stored
            # alongside the port in DevToolsActivePort: if Chrome was previously launched
            # with a different --user-data-dir on the same port, that file is left behind
            # with a stale browser UUID and the WS upgrade returns 404.
            try:
                return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read())["webSocketDebuggerUrl"]
            except urllib.error.HTTPError as e:
                if e.code == 403:
                    raise RuntimeError("permission-blocked: Chrome is reachable, but the per-session Allow remote debugging popup has not been accepted")
                # Chrome 147+ disables /json/* HTTP discovery on the default user-data-dir;
                # the ws path Chrome wrote to DevToolsActivePort still works.
                if e.code == 404 and ws_path:
                    return f"ws://127.0.0.1:{port}{ws_path}"
            except (OSError, KeyError, ValueError):
                pass
        # Closed browser leaves stale DevToolsActivePort files
        now = time.time()
        if now >= next_liveness_check:
            if not supported_browser_running():
                raise RuntimeError(
                    "chrome-not-running: no supported Chromium-family browser is running -- start Chrome, then retry"
                )
            next_liveness_check = now + 2
        # The browser is running but the port isn't up; waiting 30s
        grace = TOGGLE_BOOT_GRACE if remote_debugging_toggle_profiles() else NO_TOGGLE_GRACE
        if now > deadline - 30 + grace:
            break
        time.sleep(0.2)
    for probe_port in (9222, 9223):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{probe_port}/json/version", timeout=1) as r:
                return json.loads(r.read())["webSocketDebuggerUrl"]
        except urllib.error.HTTPError as e:
            if e.code == 403:
                raise RuntimeError("permission-blocked: Chrome is reachable, but the per-session Allow remote debugging popup has not been accepted")
        except (OSError, KeyError, ValueError):
            continue
    if remote_debugging_user_enabled() is False:
        raise RuntimeError('remote debugging is turned off for this browser instance — enable chrome://inspect/#remote-debugging (tick "Allow remote debugging for this browser instance")')
    raise RuntimeError(f"DevToolsActivePort not found in {[str(p) for p in PROFILES]} — enable chrome://inspect/#remote-debugging, or set PD_CDP_WS for a remote browser")



def is_real_page(t):
    return t["type"] == "page" and not t.get("url", "").startswith(INTERNAL)


def is_blank(url):
    """An empty tab: safe to reuse instead of opening another one."""
    return url in ("", "about:blank", "data:text/html,") or url.startswith(
        ("about:blank#", "chrome://newtab", "chrome://new-tab-page", "edge://newtab", "about:newtab")
    )


def is_inspect_tab(t):
    """A chrome://inspect tab — normally the one the permission flow opened"""
    return t["type"] == "page" and t.get("url", "").startswith("chrome://inspect")


def harness_opened_inspect():
    """True when admin's recovery flow opened a chrome://inspect tab that is
    still awaiting cleanup (the marker survives until the next connect)."""
    try:
        return paths.inspect_marker().exists()
    except OSError:
        return False


class _PatientCDPClient(CDPClient):
    """CDPClient whose local Chrome approval handshake has no deadline."""

    async def start(self):
        import websockets
        if self.ws is not None:
            raise RuntimeError("Client is already started")
        connect_kwargs = {"max_size": self.max_ws_frame_size, "open_timeout": LOCAL_HANDSHAKE_TIMEOUT}
        if self.additional_headers:
            connect_kwargs["additional_headers"] = self.additional_headers
        self.ws = await websockets.connect(self.url, **connect_kwargs)
        self._message_handler_task = asyncio.create_task(self._handle_messages())


@dataclass
class Tab:
    """A page target handed out as a short handle (t1, t2, ...). Scripts address tabs by handle,
    so two agents never share an implicit "current tab", whatever identity their host gives them."""
    handle: str
    target: str
    session: str | None = None  # attached on first use, detached when idle
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # attach/detach only; commands run concurrently
    events: deque = field(default_factory=lambda: deque(maxlen=BUF))
    dialog: dict | None = None
    held: bool = False  # an agent opened it or took it; the person's untouched tabs are not held
    created: bool = False  # an agent opened it: release_tabs() closes it unless it is marked
    mark: str | None = None  # "deliverable" | "handoff"
    label: str | None = None  # name_session() of the agent driving it, shown by list_tabs()
    seen: float = field(default_factory=time.time)
    gone: str | None = None  # set when the tab closed or crashed: every later command on it gets this error
    network: dict = field(default_factory=dict)  # wait_for_network_idle() watch id -> lease end: keeps the tab attached
    world: int | None = None  # executionContextId of the harness's isolated world in the current document
    world_lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one world per document, even under concurrent js()
    doc: int = 0  # bumped on every main-frame navigation: a world created for an older document is not cached
    task: str | None = None  # PD_TASK / new_tab(task=): `paddock release --task` acts on it
    owner: str | None = None  # host session that opened it (CLAUDE_CODE_SESSION_ID): released when that session ends
    context: str | None = None  # "fresh" or a name: a browser context apart from the person's own profile
    context_id: str | None = None
    paused: bool = False  # the person took over in `paddock watch`: agent commands get tab-paused
    ask: dict | None = None  # ask_human() or an approval waiting for the person: {id, kind, message, answer, note}
    blocked: str | None = None  # a navigation PD_ALLOW / PD_DENY refused: reported once on the next command
    journal: deque = field(default_factory=lambda: deque(maxlen=JOURNAL_BUF))
    responses: deque = field(default_factory=lambda: deque(maxlen=200))  # recent fetch/XHR/document responses
    frames: dict = field(default_factory=dict)  # child session of a cross-site iframe -> {"frame": "f1", "target": id}
    next_frame: int = 1
    child_worlds: dict = field(default_factory=dict)  # child session -> its isolated world
    name: str | None = None  # new_tab(name="checkout"): a handle an agent can remember, `paddock @checkout`
    pace: str | None = None  # "human" | "fast" (pace()); None: the agent's PD_PACE decides
    cursor: list | None = None  # where the agent's last mouse event put the pointer: a human-pace move starts there
    trail: list = field(default_factory=list)  # the agent's steps as stable descriptions, for `paddock save`
    requests: dict = field(default_factory=dict)  # requestId -> request record, the newest 500 (network_log())
    console: bool = False  # console_log(): Runtime is enabled on this tab only while an agent captures it
    console_msgs: deque = field(default_factory=lambda: deque(maxlen=500))
    replay_doc: int = -1  # the document (doc) the replay recorder runs in; another one means install it again
    loading: str | None = None  # requestId of a main-frame document request still on its way: a navigation in flight
    viewers: dict = field(default_factory=dict)  # live view in `paddock watch`: viewer id -> (lease end, width, fps)
    cast: tuple | None = None  # (session, width, fps) of the running screencast
    frame: dict | None = None  # its newest frame: {n, data (base64 JPEG)}
    frame_ready: asyncio.Event = field(default_factory=asyncio.Event)  # set, then replaced, on each new frame
    next_ack: float = 0.0  # monotonic time the next frame may be acked: acks spaced 1/fps apart cap the frame rate

    def watched(self):
        now = time.time()
        self.network = {w: end for w, end in self.network.items() if end > now}  # a killed script's lease runs out
        self.viewers = {v: x for v, x in self.viewers.items() if x[0] > now}  # so does a closed dashboard's
        return bool(self.network or self.viewers)


class Daemon:
    """One browser connection shared by every agent. Each request names the tab it drives."""

    def __init__(self):
        self.cdp = None
        self.cdp_ws = None
        self.tabs = {}  # handle -> Tab
        self.by_target = {}  # targetId -> handle
        self.by_session = {}  # sessionId (the tab's own and its auto-attached iframes/workers) -> handle
        self.next_handle = 1
        self.owner_tab = {}  # explicit PD_OWNER -> its current handle (the one implicit-tab mode kept for compatibility)
        self.info = {}  # targetId -> latest targetInfo
        self.downloads = {}  # download guid -> handle, while the download runs
        self.stop = None  # asyncio.Event, set inside start()
        self.last = time.time()  # last request other than ping
        self.keep = os.environ.get("PD_REQUIRE_EXISTING_DAEMON") == "1"  # provisioned: never idle-exit
        self._inflight = 0
        self._last_start = self._last_request = time.monotonic()
        self.idle_timeout = 0.0  # PD_IDLE_TIMEOUT, set by main(); when on, it replaces sweep()'s IDLE_EXIT
        self.idle_exit = False
        self.own_targets = set()  # every targetId this daemon attached (Target.getTargets shows them attached)
        self.browser_sessions = set()  # sessions from Target.attachToBrowserTarget: browser-wide, like no session
        self.contexts = {}  # context name -> browserContextId (new_tab(context="work"))
        self.dashboard, self.dashboard_seen = None, 0.0  # `paddock watch`: its address, and when it was last on screen
        self.popup_lock = asyncio.Lock()  # one pop-up at a time, however many agents ask
        self.popups = set()  # ids of the questions that have, or wait for, a pop-up
        self.picker = Picker(lambda method, params, session: self.cdp.send_raw(method, params, session_id=session), log)
        self.journal_dir = None  # set by start(): where the daily journal files go

    # --- tab registry ---

    def _register(self, tid, **flags):
        """The tab for a page target, creating its handle on first sight."""
        h = self.by_target.get(tid)
        if h is None:
            h = f"t{self.next_handle}"
            self.next_handle += 1
            self.tabs[h] = Tab(h, tid)
            self.by_target[tid] = h
            flags = flags or {"held": False}  # save even a bare listing: a restart must never hand out this number again
        t = self.tabs[h]
        for k, v in flags.items():
            setattr(t, k, v)
        if flags:
            self._save()
        return t

    def _resolve(self, req, hold=True, gate=True, touch=True):
        """The tab a request drives: its `tab`, else an explicit PD_OWNER's current tab.
        gate: refuse a tab the person paused, and report a refused navigation once.
        touch: count as use (the dashboard's polling does not)."""
        h = req.get("tab") or (self.owner_tab.get(req.get("owner")) if req.get("owner_explicit") else None)
        if not h:
            raise RuntimeError("no-tab: this script has no tab. Start it with new_tab(url), or use_tab('t3') / "
                               "`paddock t3 <<'PY'` to continue in a tab you opened earlier. list_tabs() shows them.")
        t = self.tabs.get(h) or (self.tabs.get(self.by_target[h]) if h in self.by_target else None) or self._named(h)
        if t is None:
            raise RuntimeError(f"tab-unknown: there is no tab {h!r}. Nothing was sent. list_tabs() shows the open tabs.")
        if t.gone:
            raise RuntimeError(t.gone)
        if gate and not req.get("person"):
            if t.paused:
                raise RuntimeError(f"tab-paused: the person took over tab {t.handle} (paddock watch). Nothing was sent. "
                                   "wait(10) and retry, or ask_human('...') if you need them.")
            if t.blocked:
                msg, t.blocked = t.blocked, None
                raise RuntimeError(msg)
            if self.dashboard and self.info.get(t.target, {}).get("url", "").startswith(self.dashboard):
                raise RuntimeError("person-only: this tab is `paddock watch`, where the person answers you. Nothing was "
                                   "sent. Leave it to them and work in another tab.")
            if self.picker.target == t.target:  # Chrome would take an agent's click for the person's pick
                raise RuntimeError(f"tab-busy: the person is picking an element in tab {t.handle}. Nothing was sent. "
                                   "wait(5) and retry.")
        if not touch:
            return t
        t.seen = time.time()
        if hold and not t.held:
            t.held = True
            self._save()
        return t

    def _named(self, name):
        """The open tab an agent named `name` (new_tab(url, name=...)), or None."""
        name = str(name or "").lstrip("@")
        return next((t for t in self.tabs.values() if t.name == name and not t.gone), None) if name else None

    def _gone(self, t, why):
        url = self.info.get(t.target, {}).get("url", "")
        t.gone = f"tab-{why}: tab {t.handle}{' ' + url if url else ''} {why}. Nothing was sent. Open another with new_tab(url)."
        self.by_session = {s: h for s, h in self.by_session.items() if h != t.handle}
        t.session, t.dialog, t.world, t.ask = None, None, None, None
        t.frames.clear(); t.child_worlds.clear()
        for o, h in list(self.owner_tab.items()):
            if h == t.handle:
                del self.owner_tab[o]
        if t.context == "fresh" and t.context_id and not any(
                o.context_id == t.context_id and not o.gone for o in self.tabs.values()):
            try:  # a fresh context lives as long as its last tab
                asyncio.get_running_loop().create_task(_silent(self.cdp.send_raw(
                    "Target.disposeBrowserContext", {"browserContextId": t.context_id})))
            except RuntimeError:
                pass
        self._save()

    def _save(self):
        keep = ("held", "created", "mark", "label", "task", "owner", "context", "context_id", "name", "pace")
        state = {"next": self.next_handle, "owners": self.owner_tab, "contexts": self.contexts,
                 "tabs": {h: {"target": t.target, **{k: getattr(t, k) for k in keep}}
                          for h, t in self.tabs.items() if not t.gone and (t.held or t.mark)}}
        try:  # best effort: a full disk must not take the daemon down
            tmp = STATE.with_name(f"{STATE.name}.tmp")
            tmp.write_text(json.dumps(state))
            os.replace(tmp, STATE)
        except OSError as e:
            log(f"save tabs: {e}")

    def _load(self, pages):
        """Handles, marks and labels survive a daemon restart, so an agent's `use_tab('t3')` keeps working."""
        try:
            state = json.loads(STATE.read_text())
            self.next_handle = max(self.next_handle, int(state.get("next", 1)))
            for h, saved in (state.get("tabs") or {}).items():
                if saved.get("target") in pages and re.fullmatch(r"t\d+", h):
                    self.tabs[h] = Tab(h, saved["target"], held=bool(saved.get("held")), created=bool(saved.get("created")),
                                       mark=saved.get("mark") if saved.get("mark") in MARKS else None, label=saved.get("label"),
                                       task=saved.get("task"), owner=saved.get("owner"), context=saved.get("context"),
                                       context_id=saved.get("context_id"), name=saved.get("name"),
                                       pace=saved.get("pace") if saved.get("pace") in PACES else None)
                    self.by_target[saved["target"]] = h
            self.owner_tab = {o: h for o, h in (state.get("owners") or {}).items() if h in self.tabs}
            self.contexts = {str(k): str(v) for k, v in (state.get("contexts") or {}).items()}
        except FileNotFoundError:
            pass
        except Exception as e:  # a damaged file must never keep the daemon from starting
            log(f"load tabs: {e!r}")

    async def _session(self, t):
        """The tab's session, attached once on first use. A tab gone meanwhile raises its error."""
        async with t.lock:
            if t.session is None and not t.gone:
                try:
                    sid = (await self.cdp.send_raw("Target.attachToTarget", {"targetId": t.target, "flatten": True}))["sessionId"]
                except RuntimeError as e:
                    if "No target with given id" not in str(e):
                        raise
                    self._gone(t, "closed")
                else:
                    # Page.enable on the new session re-reports a dialog that is still open
                    t.session, t.world, t.dialog = sid, None, None
                    t.frames.clear(); t.child_worlds.clear()
                    self.by_session[sid] = t.handle
                    self.own_targets.add(t.target)
                    await self._enable_default_domains(sid)
            if t.gone:
                raise RuntimeError(t.gone)
            return t.session

    async def _detach(self, t):
        async with t.lock:
            if t.session:
                sid, t.session, t.dialog, t.world, t.cast = t.session, None, None, None, None  # a screencast ends with it
                t.frames.clear(); t.child_worlds.clear()
                self.by_session = {s: h for s, h in self.by_session.items() if h != t.handle}
                await _silent(self.cdp.send_raw("Target.detachFromTarget", {"sessionId": sid}))

    def _only_page(self, t):
        """Closing the browser's only page would close its window (or quit it): such a tab is left open."""
        return not any(i.get("type") == "page" and tid != t.target for tid, i in self.info.items())

    async def _release(self, t, close_created=True):
        """Give a tab back: close it if an agent opened it and nobody marked it (never the browser's only
        page), otherwise detach and leave it open for the person."""
        if close_created and t.created and not t.mark and not self._only_page(t):
            await _silent(self.cdp.send_raw("Target.closeTarget", {"targetId": t.target}))
            self.info.pop(t.target, None)
            self._gone(t, "closed")
            return "closed"
        await self._detach(t)
        t.held, t.label = False, None
        self._save()
        return "released"

    async def sweep(self):
        """Detach tabs nobody drove for PD_TAB_IDLE (they keep their handle and are re-attached on use);
        PD_CLOSE_IDLE_TABS=1 also closes the unmarked ones agents opened. Forget closed tabs after a day.
        Then an unused named local daemon exits after IDLE_EXIT without requests; a CDP daemon
        only if PD_IDLE_EXIT is set for it (its starter may come back hours later). Never the
        default local one (Chrome would ask to Allow again), never one a client requires to exist."""
        now = time.time()
        for h, t in list(self.tabs.items()):
            idle = now - t.seen
            if t.gone:
                if idle > TAB_FORGET:
                    del self.tabs[h]
                    if self.by_target.get(t.target) == h:
                        del self.by_target[t.target]
                continue
            if idle > TAB_IDLE and t.session and not t.watched():
                if os.environ.get("PD_CLOSE_IDLE_TABS") == "1":
                    await self._release(t)
                else:
                    await self._detach(t)
        may_exit = (BROWSER_KIND == "local" and NAME != "default") or (BROWSER_KIND == "cdp" and "PD_IDLE_EXIT" in os.environ)
        # PD_IDLE_TIMEOUT (exit_when_idle) replaces this exit when set: one idle clock per daemon.
        if may_exit and not self.keep and not self.idle_timeout and time.time() - self.last > IDLE_EXIT:
            log(f"idle for {IDLE_EXIT:g}s, exiting")
            self.stop.set()

    async def _close_inspect_tabs(self, targets):
        """Close chrome://inspect tabs left open by the permission recovery flow"""
        if not harness_opened_inspect():
            return
        for t in targets:
            if is_inspect_tab(t):
                try:
                    await self.cdp.send_raw("Target.closeTarget", {"targetId": t["targetId"]})
                    log(f"closed leftover chrome://inspect tab {t['targetId']}")
                except Exception as e:
                    log(f"close inspect tab {t['targetId']}: {e}")
        try:
            paths.inspect_marker().unlink()
        except OSError:
            pass

    async def _enable_default_domains(self, session_id):
        """Enable only what the harness itself needs, so the page sees nothing it could not see anyway.

        Page: dialogs and load events. Network: wait_for_network_idle() must see requests that started
        before it was called (neither is visible to page scripts). Auto-attach: Chrome reports each
        out-of-process iframe and worker of the tab as Target.attachedToTarget on this session (not paused,
        no domains enabled), so wait_for_network_idle() can stop waiting for requests that finish on the
        iframe's target. Runtime and DOM are never enabled: Runtime.evaluate and DOM queries work without
        them, and Runtime.enable is the best-known sign of an automation client."""
        async def send(method, params=None):
            try:
                await asyncio.wait_for(self.cdp.send_raw(method, params, session_id=session_id), timeout=4)
            except Exception as e:
                log(f"{method} on {session_id}: {e}")
        extra = []
        # Chrome slows hidden tabs (timers to ~5/s, no animation frames): agent tabs run as a tab the person is looking
        # at instead. PD_KEEP_ACTIVE=0 turns it off; `paddock check-throttle` measures both.
        if os.environ.get("PD_KEEP_ACTIVE", "1") != "0":
            extra = [send("Emulation.setFocusEmulationEnabled", {"enabled": True}),
                     send("Page.setWebLifecycleState", {"state": "active"})]
        await asyncio.gather(
            *extra,
            send("Page.enable"),
            send("Network.enable"),
            send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}),
        )

    # --- events ---

    def _record_event(self, method, params, session_id=None):
        try:  # an error here would end the websocket reader and with it the daemon
            self._route_event(method, params, session_id)
        except Exception as e:
            log(f"event {method}: {e!r}")

    def _route_event(self, method, params, session_id=None):
        if self.picker.target and self.picker.event(method, params, session_id):
            return
        h = self.by_session.get(session_id)
        if method == "Target.attachedToTarget" and h:
            self.by_session[params["sessionId"]] = h  # auto-attached iframes and workers belong to their tab
            info = params.get("targetInfo") or {}
            if info.get("type") == "iframe" and (t := self.tabs.get(h)):
                t.frames[params["sessionId"]] = {"frame": f"f{t.next_frame}", "target": info.get("targetId")}
                t.next_frame += 1
        elif method == "Target.detachedFromTarget" and session_id and params.get("sessionId") != session_id:
            self.by_session.pop(params.get("sessionId"), None)
            if t := self.tabs.get(h):
                t.frames.pop(params.get("sessionId"), None)
                t.child_worlds.pop(params.get("sessionId"), None)
        if method.startswith("Target.") and not session_id:
            return self._target_event(method, params)
        if not session_id or session_id in self.browser_sessions:
            # browser-level, such as downloads (also on a browser session that set the download behavior):
            # only for the tab it came from
            h = self.by_target.get(params.get("frameId")) or self.downloads.get(params.get("guid"))
            if h and "guid" in params:
                self.downloads[params["guid"]] = h
                if params.get("state") in ("completed", "canceled"):
                    del self.downloads[params["guid"]]
        t = self.tabs.get(h)
        if t is None:
            return
        if method == "Page.screencastFrame":  # a live-view frame: kept apart, never in the agent's event buffer
            return self._on_frame(t, params, session_id)
        t.events.append({"method": method, "params": params, "session_id": session_id})
        if method == "Page.javascriptDialogOpening" and session_id == t.session:
            t.dialog = params
        elif method == "Page.javascriptDialogClosed" and session_id == t.session:
            t.dialog = None
        elif method == "Page.frameNavigated" and session_id == t.session and not (params.get("frame") or {}).get("parentId"):
            t.world, t.doc, t.loading = None, t.doc + 1, None  # a new document: its world is created on the next js()
            person_here = t.paused or (t.ask and t.ask.get("answer") is None)  # they may be logging in through SSO
            if t.held and not person_here and (why := policy_error((params.get("frame") or {}).get("url", ""))):
                t.blocked = why.replace("Nothing was sent.", "The page was left.")  # a link led there: go back to blank
                asyncio.get_running_loop().create_task(_silent(self.cdp.send_raw(
                    "Page.navigate", {"url": "about:blank"}, session_id=session_id)))
        if session_id == t.session and method in ("Network.requestWillBeSent", "Network.responseReceived",
                                                  "Network.loadingFinished", "Network.loadingFailed"):
            self._note_request(t, method, params)
        if session_id == t.session and t.console and method in ("Runtime.consoleAPICalled", "Runtime.exceptionThrown"):
            if method == "Runtime.consoleAPICalled":
                text = " ".join(str(a.get("value", a.get("description", a.get("type", "")))) for a in params.get("args", []))
                t.console_msgs.append({"level": params.get("type"), "text": _clip(text, 500), "at": time.time()})
            else:
                d = params.get("exceptionDetails") or {}
                t.console_msgs.append({"level": "exception", "text": _clip((d.get("exception") or {}).get("description")
                                                                          or d.get("text", ""), 500), "at": time.time()})
        if method == "Network.responseReceived" and session_id == t.session \
                and params.get("type") in ("XHR", "Fetch", "Document"):
            r = params.get("response") or {}
            t.responses.append({"id": params.get("requestId"), "url": r.get("url", ""), "status": r.get("status"),
                                "type": params.get("type"), "mime": r.get("mimeType", ""), "at": time.time()})

    # --- live view (`paddock watch`): a screencast while someone looks, at the largest size and rate asked for ---

    async def _cast(self, t):
        """Start, retune or stop the tab's screencast to match its live viewers."""
        live = t.viewers.values()
        want = (max(w for _, w, _ in live), max(f for _, _, f in live)) if live else None
        if want is None:
            if t.cast and t.cast[0] == t.session:
                await _silent(self.cdp.send_raw("Page.stopScreencast", {}, session_id=t.session))
            t.cast = None
            return
        session = await self._session(t)
        if t.cast == (session, *want):
            return
        width, fps = want
        if t.cast and t.cast[0] == session:  # Chrome keeps a running screencast's size: stop it to change it
            await _silent(self.cdp.send_raw("Page.stopScreencast", {}, session_id=session))
        # Chrome sends a frame only when the page repaints, so an idle tab costs nothing; maxHeight 2x for tall windows.
        await self.cdp.send_raw("Page.startScreencast", {"format": "jpeg", "quality": 60, "maxWidth": width,
                                                         "maxHeight": width * 2}, session_id=session)
        t.cast = (session, width, fps)

    def _on_frame(self, t, p, session_id):
        if session_id != t.session:
            return
        t.frame = {"n": (t.frame["n"] + 1) if t.frame else 1, "data": p.get("data")}
        ready, t.frame_ready = t.frame_ready, asyncio.Event()
        ready.set()
        # Chrome sends more frames only as they are acked: spacing the acks 1/fps apart caps the rate, so a busy page
        # never floods the connection the agents' commands share.
        now = time.monotonic()
        delay = max(0.0, t.next_ack - now)
        t.next_ack = now + delay + 1 / (t.cast[2] if t.cast else 5)
        asyncio.get_running_loop().call_later(delay, lambda: asyncio.ensure_future(_silent(self.cdp.send_raw(
            "Page.screencastFrameAck", {"sessionId": p.get("sessionId")}, session_id=session_id))))

    def _note_request(self, t, method, p):
        """The tab's recent requests (network_log()): url, method, type, status, size, time, failure."""
        rid = p.get("requestId")
        if method == "Network.requestWillBeSent" and p.get("type") == "Document" and p.get("frameId") == t.target:
            t.loading = rid
        elif rid == t.loading and method != "Network.responseReceived":
            t.loading = None  # finished or failed (a 204 or a download never commits a new document)
        if method == "Network.requestWillBeSent":
            req = p.get("request") or {}
            t.requests[rid] = {"url": req.get("url", ""), "method": req.get("method"), "type": p.get("type"),
                               "start": p.get("timestamp"), "at": time.time()}
            if len(t.requests) > 500:
                del t.requests[next(iter(t.requests))]
            return
        r = t.requests.get(rid)
        if r is None:
            return
        if method == "Network.responseReceived":
            resp = p.get("response") or {}
            r.update(status=resp.get("status"), mime=resp.get("mimeType"), cached=bool(resp.get("fromDiskCache")))
        elif method == "Network.loadingFinished":
            r.update(bytes=p.get("encodedDataLength"), ms=round((p.get("timestamp", 0) - (r.get("start") or 0)) * 1000))
        else:
            r.update(error=p.get("errorText") or ("canceled" if p.get("canceled") else "failed"),
                     ms=round((p.get("timestamp", 0) - (r.get("start") or 0)) * 1000))

    def _target_event(self, method, p):
        info = p.get("targetInfo") or {}
        tid = info.get("targetId") or p.get("targetId")
        if method in ("Target.targetCreated", "Target.targetInfoChanged"):
            self.info[tid] = info
            opener = self.tabs.get(self.by_target.get(info.get("openerId")))
            if method == "Target.targetCreated" and opener and opener.held and info.get("type") == "page":
                self._register(tid, held=True, created=True, label=opener.label)  # a popup an agent's tab opened
        elif method == "Target.targetDestroyed":
            if (t := self.tabs.get(self.by_target.get(tid))) and not t.gone:
                self._gone(t, "closed")
            self.info.pop(tid, None)
        elif method == "Target.targetCrashed":
            if (t := self.tabs.get(self.by_target.get(tid))) and not t.gone:
                self._gone(t, "crashed")
        elif method == "Target.detachedFromTarget":
            sid = p.get("sessionId")
            if (t := self.tabs.get(self.by_session.pop(sid, None))) and t.session == sid:
                t.session, t.dialog, t.world = None, None, None  # re-attached on next use

    async def _start_cdp_retrying_early_denials(self, url):
        """Open the CDP WebSocket; on local Chrome, retry a 403 that arrives at once.

        Chrome's approval dialog needs a browser window (DevToolsConnectionDialog
        denies immediately when GetLastActiveBrowser() is null). Right after a
        cold launch the DevTools server is up before the first window exists, so
        the first connection is refused with HTTP 403 and no dialog was shown.
        Seen on Chrome 157: launch, connect at +4 s, 403, no sheet. A 403 that
        takes longer is a person clicking Cancel and is not retried."""
        for attempt in range(EARLY_DENIAL_RETRIES + 1):
            t0 = time.monotonic()
            try:
                await self.cdp.start()
                return
            except Exception as e:
                quick = time.monotonic() - t0 < EARLY_DENIAL_WINDOW
                if not (BROWSER_KIND == "local" and "403" in str(e) and quick and attempt < EARLY_DENIAL_RETRIES):
                    raise
                log(f"handshake-denied-early: Chrome refused before it could show the Allow dialog (no window yet); retry {attempt + 1}/{EARLY_DENIAL_RETRIES} in {EARLY_DENIAL_DELAY:g}s")
                self.cdp = _PatientCDPClient(url)
                await asyncio.sleep(EARLY_DENIAL_DELAY)
                # ensure_daemon() reads the log tail: keep "handshake-wait" as the
                # last line so the parked-daemon detection and mac-approve hint hold.
                log("handshake-wait: if Chrome shows an 'Allow remote debugging?' popup, click Allow")

    async def start(self):
        self.stop = asyncio.Event()
        # get_ws_url() polls files and HTTP for up to 30 s: off the event loop, so nothing else stalls behind it.
        url = self.cdp_ws = await asyncio.to_thread(get_ws_url)
        log(f"connecting to {_safe_connection_label(url)}")
        self.cdp = _PatientCDPClient(url) if BROWSER_KIND == "local" else CDPClient(url)
        if BROWSER_KIND == "local":
            # Allow while this handshake is still parked on the popup
            log("handshake-wait: if Chrome shows an 'Allow remote debugging?' popup, click Allow")
        try:
            await self._start_cdp_retrying_early_denials(url)
        except Exception as e:
            if os.environ.get("PD_CDP_WS"):
                raise RuntimeError(
                    f"CDP WS handshake failed: {e} -- remote browser WebSocket connection failed. "
                    "This can happen when network policy blocks the connection, the WS URL is wrong or expired, or the remote endpoint is down."
                )
            if BROWSER_KIND == "local" and ("timed out" in str(e).lower() or "403" in str(e)) and remote_debugging_user_enabled():
                raise RuntimeError(
                    "permission-blocked: Chrome did not approve the remote debugging connection; "
                    "paddock did not retry or create another connection"
                )
            raise RuntimeError(f"CDP WS handshake failed: {e} -- click Allow in Chrome if prompted, then retry")
        if BROWSER_KIND != "local":
            ipc.write_remote_marker(NAME, BROWSER_KIND)
        orig = self.cdp._event_registry.handle_event
        async def tap(method, params, session_id=None):
            self._record_event(method, params, session_id)
            return await orig(method, params, session_id)
        self.cdp._event_registry.handle_event = tap
        targets = (await self.cdp.send_raw("Target.getTargets"))["targetInfos"]
        self.info = {t["targetId"]: t for t in targets}
        if BROWSER_KIND == "local":
            await self._close_inspect_tabs(targets)
        await self.cdp.send_raw("Target.setDiscoverTargets", {"discover": True})
        self._load({t["targetId"] for t in targets if t["type"] == "page"})
        self.picker.load(STATE.with_name(f"{STATE.stem}-notes.json"))
        self._open_journal()
        log("connected")

    async def replay_pump(self):
        """Every REPLAY_EVERY s, for each agent tab driven in the last 10 minutes: make sure the rrweb recorder runs in
        its isolated world (once per document), and append what it recorded to today's replay file for the tab."""
        if not REPLAY:
            return
        from importlib import resources
        recorder = resources.files("paddock").joinpath("vendor/rrweb/record.min.js").read_text(encoding="utf-8")
        install = (recorder + ";\nif (!window.__pdstop) { window.__pdrr = []; window.__pdstop = rrwebRecord({"
                   "emit: e => window.__pdrr.push(e), maskAllInputs: true, recordCanvas: false,"
                   "sampling: {mousemove: 200, scroll: 200, input: 'last'}}); } true")
        try:
            d = paths.ensure_private_dir(paths.tmp_dir() / "replays")
            cutoff = time.time() - REPLAY_DAYS * 86400
            for f in d.glob("*/*.jsonl"):
                if f.stat().st_mtime < cutoff:
                    f.unlink()
        except OSError as e:
            log(f"replays: {e}")
            return
        while True:
            await asyncio.sleep(REPLAY_EVERY)
            now = time.time()
            for t in list(self.tabs.values()):
                if t.gone or not t.held or not t.session or t.paused or now - t.seen > 600:
                    continue
                try:
                    ctx = await self._world(t, t.session)
                    if t.replay_doc != t.doc:
                        await asyncio.wait_for(self.cdp.send_raw("Runtime.evaluate", {"expression": install, "contextId": ctx},
                                                                 session_id=t.session), timeout=5)
                        t.replay_doc = t.doc
                    r = await asyncio.wait_for(self.cdp.send_raw("Runtime.evaluate", {
                        "expression": "window.__pdrr ? JSON.stringify(window.__pdrr.splice(0)) : 'missing'", "contextId": ctx,
                        "returnByValue": True}, session_id=t.session), timeout=5)
                    events = (r.get("result") or {}).get("value") or "[]"
                    if events == "missing":  # a new world (re-attached session): install the recorder again
                        t.replay_doc = -1
                        continue
                    if events != "[]":
                        day = paths.ensure_private_dir(d / time.strftime("%Y-%m-%d"))
                        with open(day / f"{t.handle}-{t.target[:8]}.jsonl", "a", encoding="utf-8") as out:
                            for e in json.loads(events):
                                out.write(json.dumps(e, separators=(",", ":")) + "\n")
                except Exception as e:  # a navigation mid-collection, a closed tab: the next round catches up
                    if "Cannot find context" in str(e) or "context" in str(e).lower():
                        t.world, t.replay_doc = None, -1
                    continue

    def _open_journal(self):
        """Daily JSONL files of every agent action, kept PD_JOURNAL_DAYS days. PD_JOURNAL=0: memory only."""
        if os.environ.get("PD_JOURNAL") == "0":
            return
        try:
            d = paths.ensure_private_dir(paths.tmp_dir() / "journal")
            cutoff = time.time() - JOURNAL_DAYS * 86400
            for f in d.glob("*.jsonl"):
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            self.journal_dir = d
        except OSError as e:
            log(f"journal: {e}")

    def _journal(self, req, resp, ms):
        kind = req.get("method") or req.get("meta")
        if not kind or kind in QUIET or kind == "pace" and "pace" not in req or req.get("person") or kind in ("Input.dispatchMouseEvent",) and \
                (req.get("params") or {}).get("type") in ("mouseReleased", "mouseMoved"):
            return
        if kind == "Input.dispatchKeyEvent" and (req.get("params") or {}).get("type") in ("keyUp", "char"):
            return
        h = (resp.get("tab") if isinstance(resp, dict) else None) or req.get("tab") or (
            self.owner_tab.get(req.get("owner")) if req.get("owner_explicit") else None)
        t = self.tabs.get(h) or self.tabs.get(self.by_target.get(h or "")) or self._named(h)  # `paddock @name`
        if t is None:
            return
        err = resp.get("error") if isinstance(resp, dict) else None
        entry = {"at": round(time.time(), 3), "tab": t.handle, "do": kind, "what": _summary(req, resp), "ms": round(ms)}
        if not err and entry["what"].startswith("mouseWheel") and t.journal and t.journal[-1]["what"].startswith("mouseWheel"):
            return  # one scroll is one line, however many notches it took
        if err:
            entry["error"] = _clip(err, 200)
        t.journal.append(entry)
        if self.journal_dir:
            try:
                line = {**entry, "label": t.label, "task": t.task, "url": _bare_url(self.info.get(t.target, {}).get("url", ""))}
                with open(self.journal_dir / f"{time.strftime('%Y-%m-%d')}.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps(line) + "\n")
            except OSError:
                pass

    # --- requests ---

    async def handle(self, req):
        if req.get("meta") == "ping":  # health checks are not activity
            return await self._handle(req)
        # A request in flight holds the idle clock (a long screenshot or
        # wait_for is never cut) for at most REQUEST_HOLD, so one that hangs
        # after its client gave up cannot keep the daemon up forever.
        self._inflight += 1
        self._last_start = self._last_request = time.monotonic()
        try:
            return await self._handle(req)
        finally:
            self._inflight -= 1
            self._last_request = time.monotonic()

    async def exit_when_idle(self, timeout):
        """No IPC request for `timeout` seconds -> the normal meta=shutdown path."""
        self._last_request = time.monotonic()  # the clock starts once start() is done (Allow popup)
        while True:
            now = time.monotonic()
            left = timeout - (now - self._last_request)
            if left > 0 or (self._inflight and now - self._last_start < REQUEST_HOLD):
                await asyncio.sleep(min(max(left, 1), 60))
                continue
            log(f"no request for {timeout:g}s (PD_IDLE_TIMEOUT); shutting down")
            self.idle_exit = True  # set before shutdown runs, so shutdown can tell an idle exit from an explicit stop
            resp = await self._handle({"meta": "shutdown", "token": ipc.expected_token()})
            if resp.get("ok"):
                return
            self.idle_exit = False
            log(f"idle shutdown failed, retrying after another idle period: {resp.get('error')}")
            self._last_request = time.monotonic()

    def _active_tabs(self):
        """Tabs an agent drove in the last TAB_ACTIVE seconds: a reason not to restart the daemon under them."""
        now = time.time()
        return sum(t.held and not t.gone and now - t.seen < TAB_ACTIVE for t in self.tabs.values())

    async def _handle(self, req):
        # Token guard for Windows TCP loopback: any local process can otherwise
        # connect and issue CDP commands. expected_token() is None on POSIX so
        # this check is a no-op there (AF_UNIX + chmod 600 is the boundary).
        expected = ipc.expected_token()
        if expected is not None and req.get("token") != expected:
            return {"error": "unauthorized"}
        meta = req.get("meta")
        # Liveness probe — lets clients confirm the listener is actually this
        # daemon and not an unrelated process that reused our port post-crash.
        # `pid` lets restart_daemon() verify the live daemon's identity before
        # signaling — protects against SIGTERM-by-stale-pid-file after PID reuse.
        # `cdp` (redacted label + hashes) lets ensure_daemon() refuse a caller that asks this name for another browser.
        if meta == "ping":
            self.keep = self.keep or bool(req.get("keep"))
            urls = [u for u in (os.environ.get("PD_CDP_WS") or os.environ.get("PD_CDP_URL"), self.cdp_ws) if u]
            cdp = {"label": _safe_connection_label(urls[0]) if urls else None, "keys": sorted({k for u in urls for k in _cdp_keys(u)})}
            pong = {"pong": True, "pid": os.getpid(), "browser_kind": BROWSER_KIND, "endpoint": ipc.endpoint_label(),
                    "protocol": ipc.PROTOCOL, "active": self._active_tabs(), "cdp": cdp}
            if req.get("health"):  # a real CDP round trip: a daemon whose browser connection died must not pass
                try:
                    await asyncio.wait_for(self.cdp.send_raw("Browser.getVersion"), timeout=3)
                    pong["cdp_ok"] = True
                except Exception:
                    pong["cdp_ok"] = False
            return pong
        self.last = time.time()
        if meta == "shutdown":
            ipc.clear_remote_marker(NAME)  # explicit stop: the name is free again
            self.stop.set()
            return {"ok": True}
        started = time.monotonic()
        try:
            resp = await (self._meta(meta, req) if meta else self._send(req))
        except Exception as e:
            resp = {"error": str(e)}
        try:
            self._journal(req, resp, (time.monotonic() - started) * 1000)
        except Exception as e:  # the journal must never break a command
            log(f"journal: {e!r}")
        return resp

    def _tab_view(self, t, req):
        info = self.info.get(t.target, {})
        view = {"tab": t.handle, "url": info.get("url", ""), "title": info.get("title", "")}
        if t.name:
            view["name"] = t.name
        if t.held:
            view["held"] = True
        if t.mark:
            view["mark"] = t.mark
        if t.label:
            view["label"] = t.label
        for k in ("task", "context", "pace"):
            if getattr(t, k):
                view[k] = getattr(t, k)
        if t.paused:
            view["paused"] = True
        if t.ask and t.ask.get("answer") is None:
            view["ask"] = {k: t.ask[k] for k in ("id", "kind", "message")}
        if req.get("tab") == t.handle:
            view["current"] = True
        if req.get("targets"):  # the person's tools (the Chrome extension) map tabs to Chrome's own tab ids
            view["target"] = t.target
        return view

    async def _meta(self, meta, req):
        if meta == "new_tab":
            name, pace = req.get("name"), req.get("pace")
            if pace not in (None, *PACES):
                return {"error": f"bad-pace: {pace!r}: use one of {', '.join(PACES)}"}
            if name is not None and not re.fullmatch(r"[A-Za-z][\w-]{0,31}", str(name)) or re.fullmatch(r"t\d+", str(name or "")):
                return {"error": f"bad-name: {name!r}: use letters, digits, - and _, starting with a letter (not t<number>)"}
            if name and (named := self._named(name)):  # get-or-create: an agent that lost its handle finds its tab again
                self._resolve({"tab": named.handle})
                if pace:
                    named.pace = pace
                    self._save()
                await self._session(named)
                return {"tab": named.handle, "target_id": named.target, "existing": True}
            cur = self.tabs.get(req.get("tab") or "")
            if req.get("reuse") and cur and not cur.gone and cur.created and is_blank(self.info.get(cur.target, {}).get("url", "-")):
                t = cur
            else:
                ctx, ctx_id = req.get("context"), None
                create = {"url": "about:blank", "background": True}
                if os.environ.get("PD_TAB_WINDOW") == "1":  # its own window: the active tab there, so not hidden by a tab switch
                    create["newWindow"] = True
                if ctx:
                    ctx_id = await self._context(str(ctx))
                    create["browserContextId"] = ctx_id
                tid = (await self.cdp.send_raw("Target.createTarget", create))["targetId"]
                self.info.setdefault(tid, {"targetId": tid, "type": "page", "url": "about:blank", "title": ""})
                t = self._register(tid, held=True, created=True, label=req.get("label"), task=req.get("task"),
                                   owner=req.get("owner"), context=ctx, context_id=ctx_id, name=name or None)
            if pace:
                t.pace = pace
                self._save()
            await self._session(t)
            if req.get("owner_explicit"):
                self.owner_tab[req.get("owner")] = t.handle
                self._save()
            return {"tab": t.handle, "target_id": t.target}
        if meta == "use_tab":
            want = str(req.get("use") or "")
            h = want if want in self.tabs else self.by_target.get(want) or getattr(self._named(want), "handle", None)
            if h is None and want and not re.fullmatch(r"t\d+", want):
                try:  # a raw targetId of a tab the daemon has not handed out yet
                    info = (await self.cdp.send_raw("Target.getTargetInfo", {"targetId": want}))["targetInfo"]
                except Exception:
                    info = {}
                if info.get("type") == "page":
                    self.info[want] = info
                    h = self._register(want).handle
            if h is None:
                return {"error": f"tab-unknown: there is no tab {want!r}. Nothing was sent. list_tabs() shows the open tabs."}
            t = self._resolve({"tab": h})
            url = self.info.get(t.target, {}).get("url", "")
            if req.get("url") and url != req["url"]:
                return {"error": f"tab-changed: tab {h} now shows {url}, not {req['url']}. Nothing was sent. Call list_tabs() and pick again."}
            await self._session(t)
            if req.get("label"):
                t.label = req["label"]
            if req.get("owner_explicit"):
                self.owner_tab[req.get("owner")] = h
            self._save()
            if req.get("activate"):
                await self.cdp.send_raw("Target.activateTarget", {"targetId": t.target})
            return self._tab_view(t, {"tab": h})
        if meta == "tabs":
            pages = [i for i in (await self.cdp.send_raw("Target.getTargets"))["targetInfos"] if i["type"] == "page"]
            for i in pages:
                self.info[i["targetId"]] = i
            return {"tabs": [self._tab_view(self._register(i["targetId"]), req) for i in pages]}
        if meta == "release_tabs":
            if req.get("task") or req.get("release_owner"):
                key, val = ("task", req["task"]) if req.get("task") else ("owner", req["release_owner"])
                handles = [h for h, t in self.tabs.items() if not t.gone and getattr(t, key) == val]
            else:
                handles = req.get("tabs") or ([self._resolve(req, hold=False, gate=False).handle]
                                              if req.get("tab") or req.get("owner_explicit") else [])
            out = {}
            for h in handles:
                t = self.tabs.get(h) or self.tabs.get(self.by_target.get(h))
                out[h] = "gone" if t is None or t.gone else await self._release(t)
            return {"released": out}
        if meta == "close_tab":
            t = self._resolve({**req, "tab": req.get("target") or req.get("tab")}, hold=False)
            await self.cdp.send_raw("Target.closeTarget", {"targetId": t.target})
            self._gone(t, "closed")
            return {"closed": t.handle}
        if meta == "mark_tab":
            mark = req.get("mark")
            if mark not in (None, *MARKS):
                return {"error": f"mark_tab: mark must be one of {sorted(MARKS)} or None, not {mark!r}"}
            t = self._resolve({**req, "tab": req.get("target") or req.get("tab")})
            t.mark = mark
            self._save()
            return {"tab": t.handle, "mark": mark}
        if meta == "pace":  # with "pace": set this tab's (None: back to the agent's PD_PACE); always: it and the cursor
            t = self._resolve({**req, "tab": req.get("target") or req.get("tab")}, hold=False)
            if "pace" in req:
                if req["pace"] not in (None, *PACES):
                    return {"error": f"bad-pace: {req['pace']!r}: use one of {', '.join(PACES)}, or None"}
                t.pace = req["pace"]
                self._save()
            return {"tab": t.handle, "pace": t.pace, "cursor": t.cursor}
        if meta == "name_session":
            label = re.sub(r"\s+", "-", str(req.get("name") or "").strip())[:16] or None
            if req.get("tab") or req.get("owner_explicit"):
                self._resolve(req).label = label
                self._save()
            return {"name": label}
        if meta == "connection_status":
            await self.cdp.send_raw("Browser.getVersion")  # raises when the browser connection is dead
            page = None
            try:
                t = self._resolve(req, hold=False)
            except RuntimeError:
                t = None
            if t:
                info = (await self.cdp.send_raw("Target.getTargetInfo", {"targetId": t.target}))["targetInfo"]
                if is_real_page(info):
                    page = {"targetId": t.target, "title": info.get("title") or "(untitled)", "url": info.get("url") or ""}
            return {"target_id": t and t.target, "session_id": t and t.session, "page": page}
        if meta == "journal":
            n = max(1, min(int(req.get("limit") or 30), JOURNAL_BUF if req.get("tab") else 5 * JOURNAL_BUF))
            if req.get("tab"):
                return {"journal": list(self._resolve(req, gate=False, touch=False).journal)[-n:]}
            entries = sorted((e for t in self.tabs.values() for e in t.journal), key=lambda e: e["at"])
            return {"journal": entries[-n:]}
        if meta == "contexts":
            return {"contexts": sorted(self.contexts)}
        if meta == "close_context":
            cid = self.contexts.pop(str(req.get("context")), None)
            if cid:
                await _silent(self.cdp.send_raw("Target.disposeBrowserContext", {"browserContextId": cid}))
                self._save()
            return {"closed": bool(cid)}
        if meta == "frame":  # live view: each tab's newest frame past after[tab], waiting up to `wait` s for the first
            after = {str(h): int(n) for h, n in (req.get("after") or {}).items()}
            tabs = {h: t for h in after if (t := self.tabs.get(h)) and not t.gone}
            newer = lambda: {h: t.frame for h, t in tabs.items() if t.frame and t.frame["n"] > after[h]}
            if tabs and not newer():
                waits = [asyncio.ensure_future(t.frame_ready.wait()) for t in tabs.values()]
                await asyncio.wait(waits, timeout=min(float(req.get("wait") or 2), 10), return_when=asyncio.FIRST_COMPLETED)
                for w in waits:
                    w.cancel()
            return {"frames": newer()}
        if meta == "dashboard":  # `paddock watch` is on screen: questions show there, not in a pop-up
            self.dashboard, self.dashboard_seen = req.get("url"), time.time()
            return {"ok": True}
        if meta in ("annotate", "note"):  # the person, in the extension: pick an element, write its note
            if not req.get("person") or req.get("via") != "extension":
                return {"error": "person-only: only the person can annotate, in the Chrome extension. annotations() reads "
                                 "what they left."}
            if meta == "note" and req.get("delete"):
                return self.picker.delete(str(req.get("id")))
            if meta == "note":
                return self.picker.write(str(req.get("id")), str(req.get("text") or ""))
            tid = str(req.get("target"))
            info = (await self.cdp.send_raw("Target.getTargetInfo", {"targetId": tid}))["targetInfo"]
            url = info.get("url", "")
            if policy_error(url):
                return {"error": "blocked-domain: PD_DENY or PD_ALLOW keeps agents off this site, so Paddock can't annotate it."}
            if not url.startswith(("http://", "https://", "file://")) or self.dashboard and url.startswith(self.dashboard):
                return {"error": "not-a-page: Paddock can't annotate this page. Open a website and try again."}
            self.info[tid] = info
            return await self.picker.pick(tid, url, info.get("title", ""), self._register(tid).handle)
        if meta == "notes":
            open_tab = lambda target: self._register(target).handle if target in self.info else None
            return {"notes": self.picker.take(bool(req.get("taken")), open_tab)}
        if meta == "unread_notes":
            return {"notes": self.picker.unread() if req.get("person") else []}
        if meta in ("pause", "resume", "answer", "show", "live"):  # the person: `paddock watch`, the CLI
            t = self._resolve({**req, "person": True}, hold=False, touch=False)
            if meta == "live":  # a viewer opened, renewed or closed a tab's live view
                viewer = str(req.get("watch") or "")
                if req.get("on"):
                    t.viewers[viewer] = (time.time() + min(float(req.get("lease") or 10), 60),
                                         max(160, min(int(req.get("width") or 480), 1600)),
                                         max(1, min(int(req.get("fps") or 5), 30)))
                else:
                    t.viewers.pop(viewer, None)
                t.watched()  # drops expired leases
                await self._cast(t)
                return {"viewers": len(t.viewers)}
            if meta == "show":
                await self.cdp.send_raw("Target.activateTarget", {"targetId": t.target})
                return {"tab": t.handle}
            if meta in ("pause", "resume"):
                t.paused = meta == "pause"
                if t.paused and req.get("activate"):
                    await self.cdp.send_raw("Target.activateTarget", {"targetId": t.target})
                return {"tab": t.handle, "paused": t.paused}
            if not t.ask or t.ask.get("answer") is not None:
                return {"error": f"no-question: tab {t.handle} is not waiting for the person"}
            if req.get("ask") and req["ask"] != t.ask["id"]:  # the agent asked something else since the person read it
                return {"error": f"question-changed: tab {t.handle} now asks: {t.ask['message']}"}
            answer = str(req.get("answer") or "done")
            allowed = ("approve", "deny") if t.ask["kind"] == "approve" else ("done", "approve", "deny")
            if answer not in allowed:
                return {"error": f"bad-answer: answer {t.handle} with {' or '.join(allowed)}"}
            if t.ask["kind"] == "approve" and answer == "approve" and req.get("via") not in ("dashboard", "extension"):
                return {"error": "approve-in-person: an agent could run this command too, so only the person can approve, "
                                 "in the pop-up, `paddock watch` or the Chrome extension. Nothing was approved."}
            t.ask.update(answer=answer, note=str(req.get("note") or "")[:500], answered=time.time())
            return {"tab": t.handle, "answer": answer}
        if meta == "iframe_target":
            t = self._resolve(req)
            for tid, info in list(self.info.items()):
                if info.get("type") == "iframe" and req["url"] in info.get("url", "") and await self._frame_tab(t, tid):
                    return {"target_id": tid}
            return {"target_id": None}
        if meta == "ask_status":
            t = self._resolve(req, gate=False, touch=False)
            if t.ask:
                t.ask["polled"] = time.time()
            if t.ask and t.ask.get("answer"):
                t.ask["delivered"] = True  # the agent has its answer: the same question asked later is a new one
            return {"ask": t.ask}
        if meta == "ask":  # works on a paused tab too: asking is how an agent waits for the person
            t = self._resolve(req, gate=False)
            kind = "approve" if req.get("kind") == "approve" else "ask"
            message = _clip(req.get("message") or "", 300)
            now = time.time()
            stale = kind == "approve" and t.ask and t.ask.get("answer") and now - t.ask["answered"] > APPROVAL_TTL
            again = t.ask and not stale and not t.ask.get("delivered") and t.ask["message"] == message and t.ask["kind"] == kind
            if again:  # after still-waiting: keep waiting on it, or collect the answer the person gave in between
                t.ask["polled"] = now
            else:
                t.ask = {"id": os.urandom(4).hex(), "kind": kind, "message": message, "answer": None, "note": "", "at": now,
                         "polled": now}
                if req.get("activate"):
                    await self.cdp.send_raw("Target.activateTarget", {"targetId": t.target})
            return {"tab": t.handle, "ask": t.ask["id"], "popup": self._reach_person(t, notify=not again)}
        # Everything below acts on the request's tab.
        t = self._resolve(req)
        if meta == "responses":
            match = str(req.get("match") or "")
            hits = [r for r in reversed(t.responses) if match in r["url"]]
            return {"responses": hits[:max(1, min(int(req.get("limit") or 10), 200))]}
        if meta == "trail":  # the agent's steps on this tab, for `paddock save`
            if req.get("add"):
                t.trail.append({**req["add"], "at": round(time.time(), 3)})
                del t.trail[:-500]
                return {"steps": len(t.trail)}
            if req.get("clear"):
                t.trail.clear()
            return {"trail": list(t.trail), "url": self.info.get(t.target, {}).get("url", "")}
        if meta == "network_log":
            match, failed = str(req.get("match") or ""), bool(req.get("failed"))
            rows = [{k: v for k, v in r.items() if k not in ("start", "at")} for r in t.requests.values()
                    if match in r["url"] and (not failed or r.get("error") or (r.get("status") or 0) >= 400)]
            return {"requests": rows[-max(1, min(int(req.get("limit") or 50), 500)):]}
        if meta == "console":
            sid = await self._session(t)
            if req.get("on") and not t.console:
                t.console = True
                await self.cdp.send_raw("Runtime.enable", session_id=sid)
            elif req.get("on") is False and t.console:
                t.console = False
                await _silent(self.cdp.send_raw("Runtime.disable", session_id=sid))
            out = list(t.console_msgs)
            if req.get("clear", True):
                t.console_msgs.clear()
            return {"messages": out, "capturing": t.console}
        if meta == "frames":
            return {"frames": [{"frame": f["frame"], "session": sid, "target": f["target"],
                                "url": self.info.get(f["target"], {}).get("url", "")} for sid, f in t.frames.items()]}
        if meta == "drain_events":
            out = list(t.events)
            t.events.clear()
            return {"events": out}
        if meta == "pending_dialog":
            return {"dialog": t.dialog, "navigating": t.loading is not None, "doc": t.doc}
        if meta == "network":  # wait_for_network_idle() starting (on) or done: its tab stays attached meanwhile
            watch = str(req.get("watch") or "")
            if req.get("on"):
                t.network[watch] = time.time() + min(float(req.get("lease") or 60), 3600)
            else:
                t.network.pop(watch, None)
            return {"session_id": await self._session(t), "watching": t.watched()}
        if meta == "session":
            return {"session_id": await self._session(t)}
        if meta == "current_tab":
            info = (await self.cdp.send_raw("Target.getTargetInfo", {"targetId": t.target}))["targetInfo"]
            return {"tab": t.handle, "targetId": t.target, "url": info.get("url", ""), "title": info.get("title", "")}
        return {"error": f"unknown request {meta!r}: this daemon speaks protocol {ipc.PROTOCOL}; run paddock --reload"}

    def _dashboard_open(self):
        return time.time() - self.dashboard_seen < 5

    def _reach_person(self, t, notify):
        """Put t.ask in front of the person: a pop-up unless `paddock watch` is on screen, else a notification.
        Returns whether a pop-up shows it, now or once the dashboard closes."""
        ask, text = t.ask, f"{t.label or 'An agent'} ({t.handle}): {t.ask['message']}"
        can = popup.command(ask["kind"], text) is not None
        if notify and (not can or self._dashboard_open()):
            _notify(text)
        if can and ask["answer"] is None and ask["id"] not in self.popups:
            self.popups.add(ask["id"])
            self.popup_task = asyncio.get_running_loop().create_task(self._popup(t, ask, text))
        return can

    async def _popup(self, t, ask, text):
        """Show `ask` until it is answered, here or anywhere else, or its agent stops waiting."""
        proc, shown = None, 0.0
        try:
            async with self.popup_lock:
                while t.ask is ask and ask["answer"] is None and time.time() - ask["polled"] < ASK_IDLE:
                    if self._dashboard_open():
                        if proc:
                            proc.kill()
                            proc = None
                    elif proc is None:
                        proc, shown = popup.show(ask["kind"], text), time.monotonic()
                        if proc is None:
                            return _notify(text)
                    elif proc.poll() is not None:
                        answer = popup.answer(proc, ask["kind"])
                        if answer is None or time.monotonic() - shown < POPUP_MIN:
                            log(f"popup: no answer (exit {proc.returncode})")
                            return _notify(text)
                        ask.update(answer=answer, answered=time.time())
                        return
                    await asyncio.sleep(0.1)
        finally:
            self.popups.discard(ask["id"])
            if proc and proc.poll() is None:
                proc.kill()

    async def _context(self, name):
        """browserContextId for new_tab(context=...): "fresh" is new every time (gone with its last tab);
        a name is created once and reused until close_context(name) or the browser restarts."""
        if name == "fresh":
            return (await self.cdp.send_raw("Target.createBrowserContext", {"disposeOnDetach": False}))["browserContextId"]
        cid = self.contexts.get(name)
        if cid:
            live = (await self.cdp.send_raw("Target.getBrowserContexts")).get("browserContextIds", [])
            if cid in live:
                return cid
        cid = (await self.cdp.send_raw("Target.createBrowserContext", {"disposeOnDetach": False}))["browserContextId"]
        self.contexts[name] = cid
        self._save()
        return cid

    async def _world(self, t, sid):
        """The tab's isolated world: the page's DOM without its JS globals, invisible to page scripts."""
        async with t.world_lock:
            if t.world is not None:
                return t.world
            doc = t.doc
            r = await self.cdp.send_raw("Page.createIsolatedWorld", {"frameId": t.target, "worldName": "pd"}, session_id=sid)
            if t.doc == doc and t.session == sid:  # the document did not change while it was being created
                t.world = r["executionContextId"]
            return r["executionContextId"]

    async def _frame_tab(self, t, tid):
        """True when iframe target `tid` sits inside tab `t`."""
        root = tid
        for _ in range(16):
            parent = self.info.get(root, {}).get("parentFrameId")
            if not parent:
                break
            root = parent
        if root in self.by_target:
            return self.by_target[root] == t.handle
        # No tab above it is known: its parent is a same-process frame, or Chrome sent no parent.
        # The tab can still vouch for a frame that one of its iframe elements owns.
        try:
            return bool(t.session and await self.cdp.send_raw("DOM.getFrameOwner", {"frameId": tid}, session_id=t.session))
        except Exception:
            return False

    async def _send(self, req):
        method, params, sid = req["method"], req.get("params") or {}, req.get("session_id")
        if os.environ.get("PD_READONLY") == "1" and not req.get("person") and (
                method.startswith("Input.") or method in READONLY_METHODS or (
                method == "Runtime.evaluate" and re.match(r'\(\(ref, action, text\)[\s\S]*\)\("[^"]*", "(select|focus)"',
                                                          params.get("expression", "")))):
            return {"error": f"read-only: PD_READONLY=1 lets agents look but not act; {method} was not sent."}
        if method in ("Page.navigate", "Target.createTarget") and (why := policy_error(params.get("url", ""))):
            return {"error": why}
        if method.startswith("Target."):  # browser-level; never routed through a tab session
            if method == "Target.attachToTarget" and self.info.get(params.get("targetId"), {}).get("type") == "iframe":
                t = self._resolve(req)
                if not await self._frame_tab(t, params["targetId"]):
                    return {"error": f"frame-not-yours: iframe {params['targetId']} is not inside tab {t.handle}. "
                                     "Nothing was sent. use_tab() its tab, then use iframe_target(url)."}
                result = await self.cdp.send_raw(method, params)
                self.by_session[result["sessionId"]] = t.handle
                return {"result": result}
            result = await self.cdp.send_raw(method, params)
            if method == "Target.attachToBrowserTarget":
                self.browser_sessions.add(result["sessionId"])
            elif method == "Target.attachToTarget":
                self.own_targets.add(params.get("targetId"))
                if self.info.get(params.get("targetId"), {}).get("type") == "page":
                    self.by_session[result["sessionId"]] = self._register(params["targetId"], held=True).handle
            return {"result": result}
        if sid:  # an explicit session gets exactly that session, never a redirect
            owner_tab = self.tabs.get(self.by_session.get(sid))
            if owner_tab is not None and owner_tab.paused and not req.get("person"):
                return {"error": f"tab-paused: the person took over tab {owner_tab.handle}. Nothing was sent. wait(10) and retry."}
            if not (req.get("world") == "isolated" and method == "Runtime.evaluate" and req.get("frame")):
                return {"result": await self.cdp.send_raw(method, params, session_id=sid)}
            # A cross-site iframe the tab auto-attached keeps one world (snapshot refs live there);
            # a session js(target_id=...) attached for one call gets a fresh one, freed with it.
            owner = self.tabs.get(self.by_session.get(sid))
            cached = owner is not None and sid in owner.frames
            for attempt in (0, 1):
                ctx = owner.child_worlds.get(sid) if cached else None
                if ctx is None:
                    ctx = (await self.cdp.send_raw("Page.createIsolatedWorld", {"frameId": req["frame"], "worldName": "pd"},
                                                   session_id=sid))["executionContextId"]
                    if cached:
                        owner.child_worlds[sid] = ctx
                try:
                    return {"result": await self.cdp.send_raw(method, {**params, "contextId": ctx}, session_id=sid)}
                except Exception as e:
                    if attempt or not cached or "Cannot find context" not in str(e):
                        raise
                    owner.child_worlds.pop(sid, None)  # the iframe navigated: a new world, its refs are gone
        if method.startswith(BROWSER_DOMAINS):  # about the browser, not a page: needs no tab
            return {"result": await self.cdp.send_raw(method, params)}
        t = self._resolve(req)
        if method == "Input.dispatchMouseEvent" and "x" in params:
            t.cursor = [params["x"], params.get("y", 0)]
        isolated = req.get("world") == "isolated" and method == "Runtime.evaluate"
        retries = TRANSIENT_RETRIES if (req.get("retry") or method in IDEMPOTENT) else 0
        attempt, reattached, fresh_world = 0, False, False
        while True:
            sid = await self._session(t)
            try:
                if isolated:
                    params = {**params, "contextId": await self._world(t, sid)}
                return {"result": await self.cdp.send_raw(method, params, session_id=sid)}
            except Exception as e:
                msg = str(e)
                if isolated and not fresh_world and ("Cannot find context" in msg or "No frame" in msg):
                    fresh_world, t.world = True, None  # the document changed before Page.frameNavigated arrived
                    continue
                if "Session with given id not found" in msg and not reattached:
                    log(f"stale session {sid}, re-attaching {t.handle}")  # the same tab once, never another tab
                    reattached = True
                    async with t.lock:
                        if t.session == sid:
                            self.by_session.pop(sid, None)
                            t.session, t.dialog, t.world = None, None, None
                    continue
                if attempt < retries and any(s in msg for s in TRANSIENT_ERRORS):
                    attempt += 1
                    await asyncio.sleep(0.15 * attempt)  # a navigation is swapping the document: let it commit
                    continue
                raise


def _ipc_handler(d):
    async def handler(reader, writer):
        try:
            line = await ipc.read_request(reader)
            if not line: return
            resp = await d.handle(json.loads(line))
            writer.write((json.dumps(resp, default=str) + "\n").encode())
            await writer.drain()
        except Exception as e:
            log(f"conn: {e}")
            try:
                writer.write((json.dumps({"error": str(e)}) + "\n").encode())
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
    return handler


async def serve(d):
    async def sweeper():
        while True:
            await asyncio.sleep(SWEEP_EVERY)
            await _silent(d.sweep())

    tasks = {asyncio.create_task(ipc.serve(NAME, _ipc_handler(d))), asyncio.create_task(d.stop.wait()),
             asyncio.create_task(sweeper()), asyncio.create_task(_watch_cdp(d))}
    replays = asyncio.create_task(_silent(d.replay_pump()))  # best effort: never ends the daemon
    if owner := _owner_pid():
        tasks.add(asyncio.create_task(_watch_owner(d, owner)))
    _stop_on_signals(d)
    await asyncio.sleep(0.05)  # let serve() bind so sock_addr() resolves to the live endpoint
    log(f"listening on {ipc.sock_addr(NAME)} (name={NAME}, kind={BROWSER_KIND}, owner={owner or 'none'})")
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            t.result()  # surfaces a serve crash
    finally:
        replays.cancel()
        for t in tasks:
            t.cancel()
            try: await t
            except (asyncio.CancelledError, Exception): pass
        ipc.cleanup_endpoint(NAME)


def _owner_pid():
    """PD_OWNER_PID (opt-in): exit when that process is gone. The daemon runs in
    its own session, so it otherwise outlives an owner that was SIGKILLed."""
    raw = os.environ.get("PD_OWNER_PID", "").strip()
    if not raw:
        return None
    try:
        pid = int(raw)
    except ValueError:
        pid = 0
    if pid <= 0:
        log(f"ignoring PD_OWNER_PID={raw!r}: not a positive pid")
        return None
    return pid


def _pid_alive(pid):
    if ipc.IS_WINDOWS:  # os.kill(pid, 0) would terminate the process on Windows
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not h:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: exists, not ours
        try:
            return k.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


async def _watch_owner(d, pid, interval=1.0):
    while _pid_alive(pid):
        await asyncio.sleep(interval)
    log(f"owner process {pid} exited; shutting down")
    d.stop.set()


async def _watch_cdp(d):
    """The CDP websocket never reconnects, so its end (e.g. 1001 going away when
    a cloud browser times out) ends the daemon instead of leaving it stale."""
    task = getattr(d.cdp, "_message_handler_task", None)
    if task is None:
        return
    await asyncio.wait({task})  # never cancels the CDP reader itself
    ws = getattr(d.cdp, "ws", None)
    log(f"CDP connection closed (code={getattr(ws, 'close_code', None)} reason={getattr(ws, 'close_reason', None) or ''}); shutting down")
    d.stop.set()


def _stop_on_signals(d):
    """SIGTERM/SIGHUP run the normal shutdown, so a cloud browser is stopped on
    exit. A second signal uses the default action."""
    loop = asyncio.get_running_loop()
    def on_signal(sig):
        log(f"received {signal.Signals(sig).name}; shutting down")
        loop.remove_signal_handler(sig)
        d.stop.set()
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, on_signal, sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass  # Windows event loops


async def main():
    d = Daemon()
    await d.start()
    timeout = d.idle_timeout = idle_timeout()
    idle = asyncio.create_task(d.exit_when_idle(timeout)) if timeout else None
    await serve(d)
    if idle:
        idle.cancel()
    if d.idle_exit and OWNS_BROWSER:
        try:
            targets = (await asyncio.wait_for(d.cdp.send_raw("Target.getTargets"), timeout=5))["targetInfos"]
            if any(t.get("attached") and t.get("targetId") not in d.own_targets for t in targets):
                log("owned browser still has other CDP clients attached; leaving it open")
                return
            await asyncio.wait_for(d.cdp.send_raw("Browser.close"), timeout=5)
            log("closed the browser this daemon owns")
        except Exception as e:
            log(f"close owned browser on idle exit: {e}")


def already_running():
    # Ping handshake (not a bare connect) so a stale .port file + port reuse
    # after a daemon crash doesn't make us mistake an unrelated listener for ours.
    return ipc.ping(NAME, timeout=1.0)


if __name__ == "__main__":
    if already_running():
        print(f"daemon already running on {SOCK}", file=sys.stderr)
        sys.exit(0)
    open(LOG, "w").close()
    _publish_own_pid()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log(f"fatal: {e}")
        sys.exit(1)
    finally:
        try: os.unlink(PID)
        except FileNotFoundError: pass
