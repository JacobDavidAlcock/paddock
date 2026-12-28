"""Browser control via CDP.

Core helpers live here. Agent-editable helpers live in
PD_AGENT_WORKSPACE/agent_helpers.py.
"""
import base64, contextvars, json, math, os, sys, time
from pathlib import Path
from urllib.parse import urlparse

from . import _ipc as ipc
from . import paths
from . import pace as _pacing
from .naming import cli_name as _cli_name


CORE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CORE_DIR.parent.parent
AGENT_WORKSPACE = paths.workspace_dir()


def _load_env():
    paths = [REPO_ROOT / ".env", AGENT_WORKSPACE / ".env"]
    for p in paths:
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
OWNER = ipc.owner()
OWNER_EXPLICIT = bool(os.environ.get("PD_OWNER"))  # an agent that names itself keeps one current tab across calls
# This script's tab: set by new_tab()/use_tab(), or `paddock t3` (PD_TAB). A ContextVar, so the MCP server
# can give each concurrent tool call its own tab.
_TAB = contextvars.ContextVar("paddock_tab", default=os.environ.get("PD_TAB") or None)
_LABEL = os.environ.get("PD_LABEL") or None  # shown by list_tabs() for tabs this agent opens
INTERNAL = ("chrome://", "chrome-untrusted://", "devtools://", "chrome-extension://", "about:")
IPC_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_IPC_RESPONSE_TIMEOUT_SECONDS = 5.0


def _env_seconds(name, default):
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if 0 < value < math.inf else default


# Page.navigate answers only once the navigation commits, and evaluate waits on
# the page's JS, so over a slow remote browser these need far more than an
# ordinary round trip. PD_IPC_TIMEOUT (seconds) overrides this budget only;
# every other call keeps the short default so a hung daemon still fails fast.
SLOW_IPC_RESPONSE_TIMEOUT_SECONDS = _env_seconds("PD_IPC_TIMEOUT", 30.0)
SLOW_CDP_METHODS = {"Page.navigate", "Page.reload", "Runtime.evaluate", "Runtime.callFunctionOn"}
# Cloud screenshots routinely take longer than ordinary CDP round trips. Keep
# their IPC socket alive within the caller's existing 90-second process budget.
SCREENSHOT_IPC_RESPONSE_TIMEOUT_SECONDS = max(60.0, SLOW_IPC_RESPONSE_TIMEOUT_SECONDS)
# Megabytes of file bytes travel to the browser inside one request.
UPLOAD_IPC_RESPONSE_TIMEOUT_SECONDS = 120.0


class _IPCResponseTimeout(TimeoutError):
    pass


def _send(req, response_timeout=DEFAULT_IPC_RESPONSE_TIMEOUT_SECONDS):
    # A large request (a 10 MB upload as base64 is ~14 MB) needs seconds to reach
    # a remote browser and be evaluated there: add 1 s per MiB to the budget.
    if (mib := len(json.dumps(req)) >> 20):
        response_timeout += mib
    c, token = ipc.connect(NAME, timeout=IPC_CONNECT_TIMEOUT_SECONDS)
    try:
        c.settimeout(response_timeout)
        try:
            r = ipc.request(c, token, {"owner": OWNER, "owner_explicit": OWNER_EXPLICIT, "tab": _TAB.get(), **req})
        except TimeoutError as e:
            # Carry the detail on the exception itself. Raising the bare class
            # left str(exc) empty, so every caller that reported the error had
            # to rebuild the context by hand or print nothing useful.
            label = req.get("method") or req.get("meta") or "request"
            raise _IPCResponseTimeout(
                f"{label} timed out after {response_timeout:g}s waiting for the daemon"
            ) from e
    finally:
        c.close()
    if "error" in r: raise RuntimeError(r["error"])
    return r


def cdp(method, session_id=None, _response_timeout=None, _retry=False, _world=None, _frame=None, **params):
    """Raw CDP on this script's tab. cdp('Page.navigate', url='...'), cdp('DOM.getDocument', depth=-1)."""
    if _response_timeout is None:
        _response_timeout = SLOW_IPC_RESPONSE_TIMEOUT_SECONDS if method in SLOW_CDP_METHODS else DEFAULT_IPC_RESPONSE_TIMEOUT_SECONDS
    req = {"method": method, "params": params, "session_id": session_id}
    if _retry:
        req["retry"] = True  # read-only: the daemon may repeat it while a navigation swaps the document
    if _world:
        req["world"] = _world
    if _frame:
        req["frame"] = _frame  # the frame of an explicit session, for its isolated world
    return _send(req, response_timeout=_response_timeout).get("result", {})


def drain_events():  return _send({"meta": "drain_events"})["events"]


def _js_snippet(expression, limit=160):
    snippet = expression.strip().replace("\n", "\\n")
    return snippet[:limit - 3] + "..." if len(snippet) > limit else snippet


def _js_exception_description(result, details):
    desc = result.get("description")
    exc = details.get("exception") if details else None
    if not desc and isinstance(exc, dict):
        desc = exc.get("description")
        if desc is None and "value" in exc:
            desc = str(exc["value"])
        if desc is None:
            desc = exc.get("className")
    if not desc and details:
        desc = details.get("text")
    return desc or "JavaScript evaluation failed"


def _decode_unserializable_js_value(value):
    if value == "NaN":
        return math.nan
    if value == "Infinity":
        return math.inf
    if value == "-Infinity":
        return -math.inf
    if value == "-0":
        return -0.0
    if value.endswith("n"):
        return int(value[:-1])
    return value


def _runtime_value(response, expression):
    result = response.get("result", {})
    details = response.get("exceptionDetails")
    if details or result.get("subtype") == "error":
        desc = _js_exception_description(result, details)
        if details:
            line = details.get("lineNumber")
            col = details.get("columnNumber")
            loc = f" at line {line}, column {col}" if line is not None and col is not None else ""
        else:
            loc = ""
        raise RuntimeError(f"JavaScript evaluation failed{loc}: {desc}; expression: {_js_snippet(expression)}")
    if "value" in result:
        return result["value"]
    if "unserializableValue" in result:
        return _decode_unserializable_js_value(result["unserializableValue"])
    return None


def _runtime_evaluate(expression, session_id=None, await_promise=False, retry=False, world="isolated", frame=None):
    """world="isolated": a world of the harness's own, sharing the DOM but not the page's JS globals,
    so the page cannot see what runs there. world="page": the page's own JS context."""
    try:
        isolated = world != "page" and (frame or not session_id)  # an explicit session is isolated only with its frame
        r = cdp("Runtime.evaluate", session_id=session_id, _retry=retry, _world="isolated" if isolated else None, _frame=frame,
                expression=expression, returnByValue=True, awaitPromise=await_promise)
    except TimeoutError as e:
        raise RuntimeError(f"Runtime.evaluate timed out; expression: {_js_snippet(expression)}") from e
    return _runtime_value(r, expression)


def _wrap_js_function(expression):
    return f"(function(){{{expression}}})()"


def _is_illegal_return_error(exc):
    return "Illegal return statement" in str(exc)


# --- navigation / page ---
def goto_url(url):
    with _Step() as top:
        before = _send({"meta": "pending_dialog"}).get("doc")
        r = cdp("Page.navigate", url=url)
        if top:
            _record({"do": "goto", "url": url})
    if r.get("loaderId") and not r.get("errorText"):  # none: a same-document (#anchor) or failed navigation
        _wait_parsed(before)
    return _goto_skills(url, r)


def _wait_parsed(before, timeout=10.0):
    """Wait until the new document has replaced the old one (the tab's document count passed `before`) and is
    parsed (DOMContentLoaded), so the next snapshot()/read() sees the page: not the old one, not an empty one.
    Returns early on a dialog: page_info() reports it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = _send({"meta": "pending_dialog"})
        if st.get("dialog"):
            return
        replaced = before is None or st.get("doc") != before  # None: a daemon too old to count documents
        if replaced and _runtime_evaluate("document.readyState", retry=True) not in (None, "loading"):
            return
        time.sleep(0.05)


def _goto_skills(url, r):
    if os.environ.get("PD_DOMAIN_SKILLS") != "1":
        return r
    d = (AGENT_WORKSPACE / "domain-skills" / (urlparse(url).hostname or "").removeprefix("www.").split(".")[0])
    return {**r, "domain_skills": sorted(p.name for p in d.rglob("*.md"))[:10]} if d.is_dir() else r

# new_tab(url)/goto_url(url) return once the new document commits, before its
# first bytes are parsed: it has no <html> element yet. page_info() waits this
# long for one (a slow server's body), then raises; calling it again retries.
PAGE_INFO_ROOT_WAIT_S = 5.0
_PAGE_INFO_JS = "(()=>{const d=document.documentElement;return d&&JSON.stringify({url:location.href,title:document.title,w:innerWidth,h:innerHeight,sx:scrollX,sy:scrollY,pw:d.scrollWidth,ph:d.scrollHeight})})()"

def page_info():
    """{url, title, w, h, sx, sy, pw, ph} — viewport + scroll + page size.

    If a native dialog (alert/confirm/prompt/beforeunload) is open, returns
    {dialog: {type, message, ...}} instead — the page's JS thread is frozen
    until the dialog is handled (see `paddock guide dialogs`).
    Right after new_tab(url)/goto_url(url) it waits for the new document's
    <html> element (up to PAGE_INFO_ROOT_WAIT_S)."""
    deadline = time.monotonic() + PAGE_INFO_ROOT_WAIT_S
    while True:
        # Each try checks for a dialog first: a page that alert()s as it loads
        # returns {dialog} instead of waiting on an evaluate the dialog blocks.
        dialog = _send({"meta": "pending_dialog"}).get("dialog")
        if dialog:
            return {"dialog": dialog}
        raw = _runtime_evaluate(_PAGE_INFO_JS, retry=True)
        if raw:
            return json.loads(raw)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"page_info(): the page has no <html> element after {PAGE_INFO_ROOT_WAIT_S:g}s (still loading); call page_info() again")
        time.sleep(0.05)

# --- input ---
_debug_click_counter = 0

def click_at_xy(x, y, button="left", clicks=1):
    if os.environ.get("PD_DEBUG_CLICKS"):
        global _debug_click_counter
        try:
            from PIL import Image, ImageDraw
            dpr = js("window.devicePixelRatio") or 1
            path = capture_screenshot(str(ipc._TMP / f"debug_click_{_debug_click_counter}.png"))
            img = Image.open(path)
            draw = ImageDraw.Draw(img)
            px, py = int(x * dpr), int(y * dpr)
            r = int(15 * dpr)
            draw.ellipse([px - r, py - r, px + r, py + r], outline="red", width=int(3 * dpr))
            draw.line([px - r - int(5 * dpr), py, px + r + int(5 * dpr), py], fill="red", width=int(2 * dpr))
            draw.line([px, py - r - int(5 * dpr), px, py + r + int(5 * dpr)], fill="red", width=int(2 * dpr))
            img.save(path)
            print(f"[debug_click] saved {path} (x={x}, y={y}, dpr={dpr})")
        except Exception as e:
            print(f"[debug_click] overlay failed: {e}")
        _debug_click_counter += 1
    human, cursor = _human()
    if human:
        time.sleep(_pacing.react())
        _move(x, y, cursor, 20, _viewport())
        _press(x, y, button, clicks)
        return
    cdp("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button=button, clickCount=clicks)
    cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button=button, clickCount=clicks)

def type_text(text, keys=False):
    """Type into the focused element. Default: one insertText (fast; frameworks see real input events).
    keys=True: a real keydown/keypress/keyup per character, for pages that listen to keystrokes.
    At human pace (pace()), always key by key at a person's speed."""
    with _Step() as top:
        if _human()[0]:
            _type_keys(text)
        elif not keys:
            cdp("Input.insertText", text=text)
        else:
            for ch in text:
                press_key(ch)
        if top:
            _record({"do": "type", "text": text})

_SELECT_ALL_MODIFIER = None
def _select_all_modifier():
    """Select-all modifier by the browser's OS (not this process's): 4=Meta on macOS, else 2=Ctrl."""
    global _SELECT_ALL_MODIFIER
    if _SELECT_ALL_MODIFIER is None:
        ua = cdp("Browser.getVersion").get("userAgent", "")
        _SELECT_ALL_MODIFIER = 4 if "Mac OS X" in ua or "Macintosh" in ua else 2
    return _SELECT_ALL_MODIFIER

def fill_input(selector, text, clear_first=True, timeout=0.0):
    """Fill a framework-managed input (React controlled, Vue v-model, Ember tracked).

    type_text() uses Input.insertText which bypasses framework event listeners and leaves
    submit buttons disabled. This helper focuses the element, clears it, types via real
    key events, then fires synthetic input+change events so the framework sees the update.

    Raises RuntimeError if the element is not found. Pass timeout>0 to wait for
    late-rendered elements (e.g. after a route change) before typing.
    """
    if timeout > 0:
        if not wait_for_element(selector, timeout=timeout):
            raise RuntimeError(f"fill_input: element not found: {selector!r}")
    focused = js(
        f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
        f"if(!e)return false;e.focus();return true;}})()"
    )
    if not focused:
        raise RuntimeError(f"fill_input: element not found: {selector!r}")
    human = _human()[0]
    if clear_first:
        _clear(human)
    if human:
        _type_keys(text)
    else:
        for ch in text:
            press_key(ch)
    js(
        f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
        f"if(!e)return;"
        f"e.dispatchEvent(new Event('input',{{bubbles:true}}));"
        f"e.dispatchEvent(new Event('change',{{bubbles:true}}));}})();"
    )

def _clear(human=False):
    """Select all in the focused field, then Backspace. Select-all is dispatched directly, NOT via press_key, which
    always emits a `char` event for single-char keys: with Ctrl/Cmd held, that `char` makes Chrome treat the input
    as a printable "a" instead of firing the select-all shortcut, leaving the field uncleared."""
    mods = _select_all_modifier()
    select_all = {"key": "a", "code": "KeyA", "modifiers": mods,
                  "windowsVirtualKeyCode": 65, "nativeVirtualKeyCode": 65,
                  "commands": ["SelectAll"]}
    if human:
        _modifier_keys(mods, down=True)
    cdp("Input.dispatchKeyEvent", type="rawKeyDown", **select_all)
    if human:
        time.sleep(_pacing.key_hold())
    cdp("Input.dispatchKeyEvent", type="keyUp",
        **{k: v for k, v in select_all.items() if k != "commands"})
    if human:
        _modifier_keys(mods, down=False)
        time.sleep(_pacing.key_gap("a"))
        _press_key("Backspace", hold=_pacing.key_hold())
    else:
        press_key("Backspace")

_KEYS = {  # key → (windowsVirtualKeyCode, code, text)
    "Enter": (13, "Enter", "\r"), "Tab": (9, "Tab", "\t"), "Backspace": (8, "Backspace", ""),
    "Escape": (27, "Escape", ""), "Delete": (46, "Delete", ""), " ": (32, "Space", " "),
    "ArrowLeft": (37, "ArrowLeft", ""), "ArrowUp": (38, "ArrowUp", ""),
    "ArrowRight": (39, "ArrowRight", ""), "ArrowDown": (40, "ArrowDown", ""),
    "Home": (36, "Home", ""), "End": (35, "End", ""),
    "PageUp": (33, "PageUp", ""), "PageDown": (34, "PageDown", ""),
}
# US-layout physical keys for printable ASCII punctuation: char → (code, virtual key).
# `code` names the physical key, so it is layout-independent and never the
# character itself; the virtual key code is the Win32 VK_OEM_* value, which is
# unrelated to ord(char) for everything except A-Z and 0-9.
_PUNCTUATION_KEYS = {
    "`": ("Backquote", 192), "-": ("Minus", 189), "=": ("Equal", 187),
    "[": ("BracketLeft", 219), "]": ("BracketRight", 221), "\\": ("Backslash", 220),
    ";": ("Semicolon", 186), "'": ("Quote", 222), ",": ("Comma", 188),
    ".": ("Period", 190), "/": ("Slash", 191),
}
# Characters a US layout only produces with Shift held, mapped to the unshifted
# character that shares their physical key.
_SHIFTED_CHARS = {
    "~": "`", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6",
    "&": "7", "*": "8", "(": "9", ")": "0", "_": "-", "+": "=",
    "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/",
}


def _printable_key(char):
    """(code, virtual key, needs_shift) for one printable ASCII char on a US layout.

    None when the character has no US physical key — accented letters, CJK,
    emoji. Those still insert from the char event's text, and inventing a
    keyboard key for them would just be a different wrong answer.
    """
    unshifted = _SHIFTED_CHARS.get(char, char)
    needs_shift = char in _SHIFTED_CHARS or char.isupper()
    if unshifted.isascii() and "a" <= unshifted.lower() <= "z":
        return f"Key{unshifted.upper()}", ord(unshifted.upper()), needs_shift
    if unshifted.isdigit() and unshifted.isascii():
        return f"Digit{unshifted}", ord(unshifted), needs_shift
    if unshifted in _PUNCTUATION_KEYS:
        code, vk = _PUNCTUATION_KEYS[unshifted]
        return code, vk, needs_shift
    return None


def press_key(key, modifiers=0):
    """Press a key: "Enter", "Tab", "ArrowDown", "a". Modifiers bitfield: 1=Alt, 2=Ctrl, 4=Meta(Cmd), 8=Shift."""
    with _Step() as top:
        if _human()[0]:  # a beat first, then the modifiers go down before the key and up after it, as a hand does
            time.sleep(_pacing.react() / 2)
            _modifier_keys(modifiers, down=True)
            _press_key(key, modifiers, hold=_pacing.key_hold())
            _modifier_keys(modifiers, down=False)
        else:
            _press_key(key, modifiers)
        if top:
            _record({"do": "press", "key": key, **({"modifiers": modifiers} if modifiers else {})})


def _press_key(key, modifiers=0, hold=0.0):
    """Modifiers bitfield: 1=Alt, 2=Ctrl, 4=Meta(Cmd), 8=Shift. hold: seconds between key down and up.

    Named keys (Enter, Tab, Arrow*, Backspace, ...) and printable characters alike
    carry the physical `code` and virtual key code a real US keyboard sends, so
    listeners reading e.key, e.code and e.keyCode all agree. A character that
    needs Shift on that layout (uppercase, !@#$...) sets the Shift modifier too,
    unless the caller is already composing a shortcut with Alt/Ctrl/Meta — there,
    the caller's intent wins over the physical truth.
    """
    if key in _KEYS:
        vk, code, text = _KEYS[key]
    elif len(key) == 1:
        text = key
        resolved = _printable_key(key)
        if resolved:
            code, vk, needs_shift = resolved
            if needs_shift and not modifiers & (1 | 2 | 4):
                modifiers |= 8
        else:
            code, vk = "", 0
    else:
        vk, code, text = 0, key, ""
    base = {"key": key, "code": code, "modifiers": modifiers, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
    shortcut_modifiers = modifiers & (1 | 2 | 4)  # Alt/Ctrl/Meta turn single keys into shortcuts.
    printable_char = len(key) == 1 and bool(text) and not shortcut_modifiers
    cdp("Input.dispatchKeyEvent", type="keyDown", **base, **({} if printable_char or not text else {"text": text}))
    if printable_char:
        cdp("Input.dispatchKeyEvent", type="char", text=text, **{k: v for k, v in base.items() if k != "text"})
    if hold:
        time.sleep(hold)
    cdp("Input.dispatchKeyEvent", type="keyUp", **base)

def scroll(x, y, dy=-300, dx=0):
    human, cursor = _human()
    if not human:
        cdp("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=dx, deltaY=dy)
        return
    _move(x, y, cursor, 40, _viewport())
    _wheel(x, y, dy, dx)


# --- pace: how fast input arrives. "human" (pace.py): the mouse travels, keys are typed one by one ---
_MODIFIER_KEYS = ((1, "Alt", "AltLeft", 18), (2, "Control", "ControlLeft", 17), (4, "Meta", "MetaLeft", 91),
                  (8, "Shift", "ShiftLeft", 16))
_BUTTONS = {"left": 1, "right": 2, "middle": 4}


def _human():
    """(human, cursor): whether this script's tab acts at human pace (its own pace, else PD_PACE), and where its
    pointer last was."""
    try:
        r = _send({"meta": "pace"})
    except RuntimeError:
        r = {}
    return (r.get("pace") or os.environ.get("PD_PACE", "")).strip().lower() == "human", r.get("cursor")


def pace(mode=..., tab=None):
    """How this tab's input arrives. "human": each action waits a moment, the mouse travels to its target and rests
    before clicking, keys are typed one at a time at a person's speed, scrolling goes by wheel notches. For when the
    person asks you to go slow, be careful or act like a person, or a site rejects fast input. "fast": at once.
    None: back to PD_PACE (default fast). No mode: returns the current pace."""
    req = {"meta": "pace", "target": _tab_handle(tab)}
    if mode is not ...:
        req["pace"] = mode
    return _send(req).get("pace") or os.environ.get("PD_PACE") or "fast"


def _viewport():
    return tuple(_runtime_evaluate("[innerWidth, innerHeight]") or (1280, 800))


def _move(x, y, cursor, size, bounds):
    """Human pace: the pointer travels from `cursor` (where it last was) to (x, y)."""
    for px, py, wait_s in _pacing.path(cursor or _pacing.start(bounds), (x, y), size, bounds):
        time.sleep(wait_s)
        cdp("Input.dispatchMouseEvent", type="mouseMoved", x=px, y=py)


def _press(x, y, button="left", clicks=1, session_id=None):
    """Human pace: rest on the target, then each click a press held a moment and a release."""
    time.sleep(_pacing.hover())
    for n in range(1, clicks + 1):
        if n > 1:
            time.sleep(_pacing.RNG.uniform(0.07, 0.14))  # the gap inside a double click
        cdp("Input.dispatchMouseEvent", session_id=session_id, type="mousePressed", x=x, y=y, button=button,
            buttons=_BUTTONS.get(button, 0), clickCount=n)
        time.sleep(_pacing.hold())
        cdp("Input.dispatchMouseEvent", session_id=session_id, type="mouseReleased", x=x, y=y, button=button,
            buttons=0, clickCount=n)


def _wheel(x, y, dy, dx=0):
    for delta, wait_s in _pacing.wheel(dy):
        time.sleep(wait_s)
        cdp("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=0, deltaY=delta)
    for delta, wait_s in _pacing.wheel(dx):
        time.sleep(wait_s)
        cdp("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=delta, deltaY=0)


def _wheel_to(ref, cursor):
    """Human pace: wheel `ref` into view where the pointer is, as a person scrolls. Leaves it if the wheel does not
    move it (another scroller is under the pointer, or a frame): _point then scrolls it there at once.
    Returns where the pointer is now."""
    if ":" in ref:
        return cursor
    for _ in range(8):
        b = _ref(ref, "where")[0]
        top, height, vh = b["box"][1], b["box"][3], b["vh"]
        if b["frame"] or 0.1 * vh <= top + height / 2 <= 0.9 * vh:
            return cursor
        x, y = cursor or _pacing.start((b["vw"], vh))
        cursor = (x, y)
        _wheel(x, y, top + height / 2 - vh * _pacing.RNG.uniform(0.35, 0.6))
        time.sleep(0.3)  # smooth scrolling settles
        if abs(_ref(ref, "where")[0]["box"][1] - top) < 1:
            return cursor
    return cursor


def _modifier_keys(modifiers, down):
    """Human pace: each modifier in `modifiers` as its own key, pressed (down) or released, in a hand's order."""
    held = modifiers if not down else 0
    for bit, key, code, vk in (_MODIFIER_KEYS if down else _MODIFIER_KEYS[::-1]):
        if modifiers & bit:
            held = held | bit if down else held & ~bit
            cdp("Input.dispatchKeyEvent", type="keyDown" if down else "keyUp", key=key, code=code, modifiers=held,
                windowsVirtualKeyCode=vk, nativeVirtualKeyCode=vk)
            time.sleep(_pacing.RNG.uniform(0.03, 0.08))


def _type_keys(text):
    """Human pace: `text` into the focused element, every character a real key, held and spaced as a person types.
    Shift goes down for capitals and symbols. Never typos: what is typed is exactly `text`."""
    prev = None
    for ch in text.replace("\r\n", "\n"):
        time.sleep(_pacing.key_gap(prev))
        key = {"\n": "Enter", "\r": "Enter", "\t": "Tab"}.get(ch, ch)
        shift = len(key) == 1 and (_printable_key(key) or (None, None, False))[2]
        if shift:
            _modifier_keys(8, down=True)
        _press_key(key, 8 if shift else 0, hold=_pacing.key_hold())
        if shift:
            _modifier_keys(8, down=False)
        prev = ch


def _type_into(ref, text):
    """Human pace: click into field `ref`, clear what is there with select-all and Backspace, type `text`."""
    _click(ref, "left", 1, False, 5.0)
    if _ref(ref, "value")[0]["value"]:
        _clear(human=True)
    _type_keys(text)


# --- visual ---
_BOXES_JS = r"""(() => {
const S = window.__pd; if (!S || !S.last) return [];
const out = [];
for (const line of S.last) {
  const m = /^\[(r\d+)\]/.exec(line); if (!m) continue;
  const e = S.refs.get(m[1]) && S.refs.get(m[1]).deref(); if (!e || !e.isConnected || e.ownerDocument !== document) continue;
  const r = e.getBoundingClientRect();
  if (r.width < 1 || r.bottom < 0 || r.right < 0 || r.top > innerHeight || r.left > innerWidth) continue;
  out.push([m[1], r.left, r.top, r.width, r.height]);
}
return {boxes: out, dpr: devicePixelRatio};
})()"""


def _annotate(path):
    """Draw each ref from the last snapshot onto the screenshot (after capture: the page sees nothing)."""
    if not (_runtime_evaluate("!!(window.__pd && window.__pd.last)") or False):
        snapshot()
    found = _runtime_evaluate(_BOXES_JS) or {}
    from PIL import Image, ImageDraw, ImageFont
    img = Image.open(path).convert("RGB")
    draw = ImageDraw.Draw(img)
    dpr = found.get("dpr") or 1
    try:
        font = ImageFont.load_default(size=int(11 * dpr))
    except TypeError:  # Pillow before 10.1
        font = ImageFont.load_default()
    for ref, x, y, w, h in found.get("boxes", []):
        x, y, w, h = (v * dpr for v in (x, y, w, h))
        draw.rectangle([x, y, x + w, y + h], outline=(236, 72, 153), width=max(1, int(dpr)))
        tw = draw.textlength(ref, font=font) + 6 * dpr
        draw.rectangle([x, y - 14 * dpr, x + tw, y], fill=(236, 72, 153))
        draw.text((x + 3 * dpr, y - 13 * dpr), ref, fill="white", font=font)
    img.save(path)


def capture_screenshot(path=None, full=False, max_dim=None, annotate=False):
    """Save a PNG of the current viewport. Set max_dim=1800 on a 2× display to
    keep the file under the 2000px-per-side limit some image-aware LLMs enforce.
    annotate=True draws each snapshot ref ([r12]) on the image: for pages you must see (canvas, maps,
    dense layouts), then click("r12") what you saw. Drawn on the file, never on the page."""
    path = path or str(ipc._TMP / f"shot-{_TAB.get() or OWNER}.png")  # per tab: parallel agents never overwrite each other
    try:
        r = cdp(
            "Page.captureScreenshot",
            _response_timeout=SCREENSHOT_IPC_RESPONSE_TIMEOUT_SECONDS,
            format="png",
            captureBeyondViewport=full,
        )
    except _IPCResponseTimeout as e:
        raise RuntimeError(
            f"Page.captureScreenshot timed out after {SCREENSHOT_IPC_RESPONSE_TIMEOUT_SECONDS:g}s"
        ) from e
    open(path, "wb").write(base64.b64decode(r["data"]))
    if annotate:
        _annotate(path)
    if max_dim:
        from PIL import Image
        img = Image.open(path)
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim))
            img.save(path)
    return path


# --- snapshot: the page as compact text, with refs to act on ---
# Runs in the harness's isolated world, so the refs it keeps (window.__pd there) are invisible to the page.
# Same-site iframes are walked in place; cross-site iframes get their own pass (snapshot() below).
_SNAPSHOT_JS = r"""((limit, diff, prefix, within, viewport) => {
const S = window.__pd || (window.__pd = {refs: new Map(), ids: new WeakMap(), n: 0, last: null});
const ROLES = new Set(["button","link","checkbox","radio","tab","menuitem","menuitemcheckbox","menuitemradio","option",
  "switch","textbox","combobox","searchbox","slider","spinbutton","treeitem","listbox"]);
const clip = (s, n = 80) => { s = (s || "").replace(/\s+/g, " ").trim(); return s.length > n ? s.slice(0, n - 1) + "…" : s; };
const roleOf = e => {
  const r = (e.getAttribute("role") || "").split(" ")[0];
  if (ROLES.has(r)) return r;
  const t = e.tagName, type = (e.getAttribute("type") || "text").toLowerCase();
  if (t === "A" && e.hasAttribute("href")) return "link";
  if (t === "BUTTON" || t === "SUMMARY") return "button";
  if (t === "SELECT") return "combobox";
  if (t === "TEXTAREA") return "textbox";
  if (t === "INPUT") {
    if (type === "hidden") return null;
    if (["button","submit","reset","image"].includes(type)) return "button";
    if (type === "checkbox" || type === "radio") return type;
    if (type === "range") return "slider";
    if (type === "file") return "file";
    return "textbox";
  }
  if (e.isContentEditable && !(e.parentElement && e.parentElement.isContentEditable)) return "textbox";
  if (e.hasAttribute("onclick") || (e.hasAttribute("tabindex") && e.getAttribute("tabindex") !== "-1")) return "clickable";
  return null;
};
const nameOf = e => {
  const by = e.getAttribute("aria-labelledby"), doc = e.ownerDocument;
  const labelled = by && by.split(/\s+/).map(id => doc.getElementById(id)).filter(Boolean).map(n => n.innerText).join(" ");
  // A label wrapping its control would otherwise include the control's own text (a select's options).
  const own = l => [...l.childNodes].filter(n => !(n.nodeType === 1 && (n === e || n.contains(e) || /^(SELECT|TEXTAREA|INPUT)$/.test(n.tagName))))
    .map(n => n.nodeType === 1 ? n.innerText : n.textContent).join(" ");
  const label = e.labels && e.labels.length ? own(e.labels[0]) : "";
  const img = e.querySelector && e.querySelector("img[alt]");
  return clip(e.getAttribute("aria-label") || labelled || label || e.getAttribute("placeholder") || e.getAttribute("title")
    || e.getAttribute("alt") || (e.tagName === "INPUT" && ["button","submit","reset"].includes(e.type) ? e.value : "")
    || e.innerText || (img && img.alt) || e.getAttribute("name") || "");
};
const visible = e => {
  const r = e.getBoundingClientRect();
  if (r.width < 1 || r.height < 1) return false;
  if (viewport && e.ownerDocument === document && (r.bottom < 0 || r.right < 0 || r.top > innerHeight || r.left > innerWidth)) return false;
  return e.checkVisibility ? e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) : getComputedStyle(e).visibility !== "hidden";
};
const lines = [];
let more = 0;
const visit = root => {
  const walker = root.ownerDocument ? root.ownerDocument.createTreeWalker(root, NodeFilter.SHOW_ELEMENT)
                                    : document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
  for (let e = walker.currentNode; e; e = walker.nextNode()) {
    if (e.nodeType !== 1) continue;
    if (e.shadowRoot) visit(e.shadowRoot);
    if (e.tagName === "IFRAME" || e.tagName === "FRAME") {
      let doc = null;
      try { doc = e.contentDocument; } catch (_) {}
      if (doc && doc.body && visible(e)) visit(doc.body);  // same-site: walked in place; cross-site: null here
      continue;
    }
    const h = /^H[1-3]$/.test(e.tagName);
    const role = h ? null : roleOf(e);
    if (!h && !role) continue;
    if (!visible(e)) continue;
    if (lines.length >= limit) { more++; continue; }
    if (h) { lines.push(e.tagName.toLowerCase() + ' "' + clip(e.innerText) + '"'); continue; }
    let id = S.ids.get(e);
    if (!id) { id = "r" + (++S.n); S.ids.set(e, id); }
    S.refs.set(id, new WeakRef(e));
    let line = "[" + prefix + id + "] " + role + ' "' + nameOf(e) + '"';
    if (role === "textbox" || role === "searchbox" || role === "combobox" || role === "slider" || role === "spinbutton") {
      const v = e.tagName === "SELECT" ? (e.selectedOptions[0] ? e.selectedOptions[0].text : "") : e.isContentEditable ? e.innerText : e.value;
      if (v) line += " = " + JSON.stringify(e.type === "password" || /one-time-code/.test(e.autocomplete || "") ? "•••" : clip(v, 60));
    }
    const state = [];
    if (e.checked || e.getAttribute("aria-checked") === "true") state.push("checked");
    if (e.getAttribute("aria-selected") === "true") state.push("selected");
    if (e.getAttribute("aria-expanded")) state.push(e.getAttribute("aria-expanded") === "true" ? "expanded" : "collapsed");
    if (e.disabled || e.getAttribute("aria-disabled") === "true") state.push("disabled");
    if (state.length) line += " (" + state.join(", ") + ")";
    lines.push(line);
  }
};
// An open modal is the page until it closes, as a screen reader sees it: what is behind it is inert, and could
// otherwise fill the limit before the modal's own controls are reached.
const modal = within ? null : [...document.querySelectorAll('dialog, [aria-modal="true"]')]
  .filter(d => (d.tagName !== "DIALOG" || d.matches(":modal")) && visible(d)).pop();
const root = within ? document.querySelector(within) : (modal || document.body || document.documentElement);
if (!root) return "(no element matches " + JSON.stringify(within) + ")";
visit(root);
if (more) lines.push("… " + more + " more: snapshot(limit=" + (limit * 2) + ")");
const prev = S.last;
S.last = lines;
if (diff && prev) {
  const was = new Set(prev), now = new Set(lines);
  const out = prev.filter(l => !now.has(l)).map(l => "- " + l).concat(lines.filter(l => !was.has(l)).map(l => "+ " + l));
  return out.length ? out.join("\n") : "";
}
return lines.join("\n");
})"""

_REF_JS = r"""((ref, action, text) => {
const S = window.__pd, w = S && S.refs.get(ref), e = w && w.deref();
if (!e || !e.isConnected) return {error: "ref-stale: " + ref + " is gone (the page changed or navigated). Call snapshot() again."};
if (action === "select") {
  const opt = [...e.options].find(o => o.text.trim() === text || o.value === text);
  if (!opt) return {error: "no option " + JSON.stringify(text) + " in " + ref + "; options: " + [...e.options].map(o => o.text.trim()).join(" | ")};
  e.value = opt.value;
  e.dispatchEvent(new Event("input", {bubbles: true}));
  e.dispatchEvent(new Event("change", {bubbles: true}));
  return {value: opt.text};
}
if (action === "focus") {
  e.focus();
  if ((e.tagName === "INPUT" || e.tagName === "TEXTAREA") && e.select) e.select();
  else if (e.isContentEditable) { const r = document.createRange(); r.selectNodeContents(e); const s = getSelection(); s.removeAllRanges(); s.addRange(r); }
  return {tag: e.tagName};
}
if (action === "value") return {value: e.isContentEditable ? e.innerText : e.value};
const r0 = e.getBoundingClientRect(), cx = r0.left + r0.width / 2, cy = r0.top + r0.height / 2;
if (action === "where") return {box: [r0.left, r0.top, r0.width, r0.height], vw: innerWidth, vh: innerHeight, frame: e.ownerDocument !== document};
// text "stay" (human pace): the wheel already brought it into view, so the page must not jump; only if it missed
if (text !== "stay" || e.ownerDocument !== document || cx < 0 || cy < 0 || cx > innerWidth || cy > innerHeight)
  e.scrollIntoView({block: "center", inline: "center", behavior: "instant"});
// Same-site iframes: add each frame element's offset, so the point is in the top page's viewport.
let ox = 0, oy = 0;
for (let v = e.ownerDocument.defaultView; v && v !== window; v = v.parent) {
  const f = v.frameElement;
  if (!f) break;
  const fr = f.getBoundingClientRect();
  ox += fr.left + f.clientLeft; oy += fr.top + f.clientTop;
}
const doc = e.ownerDocument;
// An inline element that wraps has one box per line: its bounding box's center can be on another element.
const boxes = [...e.getClientRects()].filter(b => b.width > 0 && b.height > 0);
const inside = n => { for (; n; n = n.parentNode || n.host) if (n === e) return true; return false; };
let best = null;
for (const b of boxes.length ? boxes : [e.getBoundingClientRect()]) {
  const x = b.left + b.width / 2, y = b.top + b.height / 2, top = doc.elementFromPoint(x, y);
  if (inside(top)) { best = {x, y, top: null}; break; }
  best = best || {x, y, top};
}
let n = e;
while (n && best.top && n !== best.top) n = n.parentNode || n.host;  // the hit is an ancestor (a label around it): not covered
const covered = !best.top || n ? null : best.top.tagName.toLowerCase() + (best.top.id ? "#" + best.top.id : "");
// What the click would commit to: payments and destructive actions can need the person's approval.
const words = ((e.innerText || "") + " " + (e.value || "") + " " + (e.getAttribute("aria-label") || "")).trim();
const form = e.closest("form");
const submits = !!form && (e.type === "submit" || e.type === "image");
const card = form && form.querySelector('[autocomplete^="cc-"], input[name*="card" i], input[name*="cvc" i], input[name*="cvv" i]');
const pay = /\b(pay|purchase|buy|place (your )?order|complete (order|purchase)|confirm (order|payment|purchase)|subscribe|donate|transfer|send money)\b/i;
const destroy = /\b(delete|remove|close account|cancel (subscription|membership|account)|unsubscribe)\b/i;
const risk = pay.test(words) || (submits && card) ? "payment" : destroy.test(words) ? "destructive" : submits ? "submit" : null;
const r = e.getBoundingClientRect();
return {x: best.x + ox, y: best.y + oy, covered, risk, name: words.slice(0, 80), disabled: !!(e.disabled || e.getAttribute("aria-disabled") === "true"),
        box: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)], host: location.host,
        vw: innerWidth, vh: innerHeight};
})"""

# Resolves when the DOM has been quiet for 350 ms (at most 2.5 s): the page has reacted to the action.
_SETTLE_JS = r"""new Promise(done => {
  let quiet = setTimeout(end, 350); const cap = setTimeout(end, 2500);
  const mo = new MutationObserver(() => { clearTimeout(quiet); quiet = setTimeout(end, 350); });
  mo.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
  function end() { mo.disconnect(); clearTimeout(quiet); clearTimeout(cap); done(true); }
})"""


def _frames():
    """Cross-site iframes of this script's tab: [{frame, session, target, url}]."""
    try:
        return _send({"meta": "frames"}).get("frames") or []
    except RuntimeError:
        return []


def _frame(fid):
    f = next((f for f in _frames() if f["frame"] == fid), None)
    if f is None:
        raise RuntimeError(f"ref-stale: frame {fid} is gone (it navigated or closed). Call snapshot() again.")
    return f


def snapshot(diff=False, limit=300, within=None, viewport=False):
    """The page as compact text: one line per visible interactive element, `[r12] button "Save"`,
    plus h1-h3 headings; cross-site iframes follow as `frame f1 <host>` with refs like `f1:r3`.
    Act with click("r12"), fill("r7", "text"), select("r3", "UK").
    diff=True: only the lines that changed since the last snapshot of this page.
    within="#results": only inside the first element matching that CSS selector.
    viewport=True: only what is on screen now (scroll to see more)."""
    args = f"{int(limit)}, {json.dumps(bool(diff))}, {{prefix}}, {json.dumps(within)}, {json.dumps(bool(viewport))}"
    out = _runtime_evaluate(f"{_SNAPSHOT_JS}({args.format(prefix=json.dumps(''))})", retry=True)
    parts = [out] if out else []
    for f in ([] if within else _frames()):
        try:
            lines = _runtime_evaluate(f"{_SNAPSHOT_JS}({args.format(prefix=json.dumps(f['frame'] + ':'))})",
                                      session_id=f["session"], frame=f["target"])
        except RuntimeError:
            continue  # the frame went away while we looked
        if lines:
            parts.append(f"frame {f['frame']} {urlparse(f['url']).netloc}\n{lines}")
    return "\n".join(parts) if parts else ("(no change)" if diff else "(nothing interactive is visible)")


def _ref(ref, action, text=None):
    """Run _REF_JS for `ref` ("r12", or "f1:r3" in a cross-site iframe). Returns its result and the frame (or None)."""
    fid, _, local = ref.rpartition(":")
    f = _frame(fid) if fid else None
    expr = f"{_REF_JS}({json.dumps(local)}, {json.dumps(action)}, {json.dumps(text)})"
    r = _runtime_evaluate(expr, session_id=f["session"], frame=f["target"]) if f else _runtime_evaluate(expr)
    if r.get("error"):
        if r["error"].startswith("ref-stale") and not f and (again := _reattach(local)):
            print(f"({ref} was replaced by the page; acted on {again}, the same element)", file=sys.stderr)
            return _ref(again, action, text)
        raise RuntimeError(r["error"].replace(local, ref, 1))
    return r, f


def _reattach(ref):
    """The element now standing where the page replaced `ref`'s (same document: a re-render, not a navigation), found
    by role, name and position in the agent's last snapshot; None unless that is unambiguous."""
    from .workflow import parse, nth_of
    last = parse(_runtime_evaluate("(window.__pd && window.__pd.last || []).join('\\n')") or "")
    found = nth_of(last, ref)
    if not found:
        return None  # a new document (its listing is gone) or a ref from an older snapshot
    role, name, nth = found
    expr = (f"(() => {{ const S = window.__pd, keep = S && S.last; const out = {_SNAPSHOT_JS}(5000, false, '', null, false);"
            " if (keep) window.__pd.last = keep; return out; })()")  # a full listing; the agent's snapshot stays its own
    hits = [r for r, ro, na in parse(_runtime_evaluate(expr) or "") if (ro, na) == (role, name) and ":" not in r]
    before = sum(1 for _, ro, na in last if (ro, na) == (role, name))
    # The same number of such elements as in the snapshot: "the 2nd one" still means the same thing.
    return hits[nth] if len(hits) == before and hits[nth] != ref else None


def _point(ref, timeout, stay=False):
    """Wait until `ref` is actionable (visible, enabled, not moving, not covered), up to `timeout` s.
    Returns where to click in the tab's viewport; one that stays covered is returned with `covered` set."""
    deadline, last, r = time.monotonic() + timeout, None, None
    while True:
        r, f = _ref(ref, "point", "stay" if stay else None)
        if f:  # a cross-site iframe: its own session takes the mouse events, in its own coordinates
            owner = cdp("DOM.getFrameOwner", frameId=f["target"])
            cdp("DOM.scrollIntoViewIfNeeded", backendNodeId=owner["backendNodeId"])
            r["session"], r["owner"] = f["session"], owner["backendNodeId"]
        steady = last is not None and last == r["box"]
        if steady and not r["disabled"] and not r["covered"]:
            return r
        if time.monotonic() >= deadline:
            if r["disabled"]:
                raise RuntimeError(f"not-actionable: {ref} {r['name']!r} is disabled. Nothing was clicked.")
            return r
        last = r["box"]
        time.sleep(0.08)


_CONFIRM = {"off": set(), "payments": {"payment"}, "destructive": {"payment", "destructive"},
            "all": {"payment", "destructive", "submit"}}


def _approve(r, ref):
    """PD_CONFIRM (default "payments"): ask the person before a click that pays, deletes or submits."""
    mode = os.environ.get("PD_CONFIRM", "payments").strip().lower()
    if r.get("risk") not in _CONFIRM.get(mode, _CONFIRM["payments"]):
        return False
    answer = ask_human(f"Approve: click {r['name']!r} ({r['risk']}) on {r.get('host') or 'this page'}?", kind="approve",
                       activate=False)
    if answer["answer"] != "approve":
        raise RuntimeError(f"denied-by-person: the person did not approve clicking {ref} {r['name']!r}"
                           + (f" ({answer['note']})" if answer.get("note") else "") + ". Nothing was clicked.")
    return True


def observe(timeout=2.5):
    """Let the page react to the last action (DOM quiet, or a navigation loaded), then return what
    changed: snapshot(diff=True). After a navigation that is the whole new page."""
    try:
        _runtime_evaluate(_SETTLE_JS.replace("2500", str(int(timeout * 1000))), await_promise=True)
    except RuntimeError:
        pass  # the document went away: a navigation started
    deadline = time.monotonic() + 15
    while _send({"meta": "pending_dialog"}).get("navigating") and time.monotonic() < deadline:
        time.sleep(0.05)  # a form post or slow link: the old page stays quiet while the next one is on its way
    wait_for_load(timeout=15)
    return snapshot(diff=True)


def click(ref, button="left", clicks=1, observe=True, timeout=5.0):
    """Click element `ref` from snapshot(), the way a person would: wait until it is visible, enabled,
    still and not covered (up to `timeout` s), scroll it into view, then a real mouse click at its center.
    Returns what changed on the page (observe=False: nothing). Clicks that pay need the person's
    approval (PD_CONFIRM, see ask_human)."""
    with _Step() as top:
        target = _describe(ref) if top else None
        out = _click(ref, button, clicks, observe, timeout)
        if top and target:
            _record({"do": "click", "target": target})
        return out


def _click(ref, button, clicks, observe, timeout):
    human, cursor = _human()
    if human:
        time.sleep(_pacing.react())
        cursor = _wheel_to(ref, cursor)
    r = _point(ref, timeout, stay=human)
    approved = _approve(r, ref)
    if approved:  # the person took time to answer: the page may have moved, so measure again
        again = _point(ref, timeout, stay=human)
        if (again["name"], again["risk"]) != (r["name"], r["risk"]):
            raise RuntimeError(f"changed-after-approval: {ref} is now {again['name']!r}, not the {r['name']!r} the person "
                               "approved. Nothing was clicked. snapshot() and ask again.")
        r = again
    # In the result, not only on stderr: the agent saw "waiting for the person" and must not have to guess.
    note = f"(the person approved clicking {r['name']!r})\n" if approved else ""
    note += f"(click {ref}: covered by {r['covered']}; the click may have hit that instead)\n" if r.get("covered") else ""
    if human:
        _human_click(r, cursor, button, clicks)
    elif r.get("session"):
        for kind in ("mousePressed", "mouseReleased"):
            cdp("Input.dispatchMouseEvent", session_id=r["session"], type=kind, x=r["x"], y=r["y"], button=button,
                clickCount=clicks)
    else:
        click_at_xy(r["x"], r["y"], button=button, clicks=clicks)
    if not observe:
        if note:
            print(note.strip())
        return None
    return note + globals()["observe"]()


def _human_click(r, cursor, button, clicks):
    """Human pace: travel to a point near the middle of `r` (from _point), rest on it, click. In a cross-site
    iframe the pointer travels over the page to the frame, and the click goes to the frame's own session."""
    x, y = _pacing.target(r["x"], r["y"], r["box"])
    ox = oy = 0
    if r.get("owner"):
        quad = cdp("DOM.getBoxModel", backendNodeId=r["owner"])["model"]["content"]
        ox, oy = quad[0], quad[1]
    _move(x + ox, y + oy, cursor, max(1, min(r["box"][2], r["box"][3])), None if r.get("owner") else (r["vw"], r["vh"]))
    _press(x, y, button, clicks, r.get("session"))


def fill(ref, text):
    """Replace the value of input/textarea/contenteditable `ref` with `text` (select all + one insertText,
    which frameworks see as real input; at human pace, a click in and every key typed). Returns the value the page
    kept."""
    with _Step() as top:
        target = _describe(ref) if top else None
        if _human()[0]:
            _type_into(ref, text)
        else:
            if ":" in ref:  # a cross-site iframe: a real click gives its frame the focus keystrokes go to
                click(ref, observe=False)
            _ref(ref, "focus")
            if text:
                cdp("Input.insertText", text=text)
            else:
                press_key("Delete")
        kept = _ref(ref, "value")[0]["value"]
        if top and target:
            _record({"do": "fill", "target": target, "text": text})
        return kept


def select(ref, option):
    """Choose `option` (its visible text or value) in <select> `ref`. Returns the chosen option's text."""
    with _Step() as top:
        target = _describe(ref) if top else None
        human, cursor = _human()
        if human:  # the pointer goes to it and rests there; the choice itself stays a direct one (no native popup)
            time.sleep(_pacing.react())
            cursor = _wheel_to(ref, cursor)
            r = _point(ref, 5.0, stay=True)
            if not r.get("session"):
                x, y = _pacing.target(r["x"], r["y"], r["box"])
                _move(x, y, cursor, max(1, min(r["box"][2], r["box"][3])), (r["vw"], r["vh"]))
            time.sleep(_pacing.hover() * 3)
        chosen = _ref(ref, "select", option)[0]["value"]
        if top and target:
            _record({"do": "select", "target": target, "option": chosen})
        return chosen


# --- reading: the page's content and data, not just its controls ---
_READ_JS = r"""((limit) => {
const root = document.querySelector("main, [role=main], article") || document.body;
const SKIP = new Set(["SCRIPT","STYLE","NOSCRIPT","SVG","NAV","FOOTER","ASIDE","FORM","BUTTON","IFRAME","TEMPLATE","SELECT","CANVAS"]);
const shown = e => !e.checkVisibility || e.checkVisibility({checkVisibilityCSS: true});
const sp = s => s.replace(/\s+/g, " ");
const inline = n => {
  if (n.nodeType === 3) return sp(n.textContent);
  if (n.nodeType !== 1 || SKIP.has(n.tagName) || !shown(n)) return "";
  const inner = [...n.childNodes].map(inline).join("");
  if (n.tagName === "A" && n.href && !n.href.startsWith("javascript:") && inner.trim()) return "[" + inner.trim() + "](" + n.href + ")";
  if (n.tagName === "CODE" && n.parentElement.tagName !== "PRE") return "`" + inner + "`";
  if (n.tagName === "BR") return "\n";
  if (n.tagName === "IMG" && n.alt) return "[image: " + n.alt + "]";
  return inner;
};
const out = [];
let size = 0, cut = false;
const add = s => { s = s.replace(/[ \t]+\n/g, "\n").replace(/^\n+|\s+$/g, ""); if (!s.trim()) return; if (size > limit) { cut = true; return; } out.push(s); size += s.length; };
const items = (e, depth) => [...e.children].filter(li => li.tagName === "LI" && shown(li)).flatMap((li, i) => {
  const nested = [...li.children].filter(c => c.tagName === "UL" || c.tagName === "OL");
  const text = [...li.childNodes].filter(c => !nested.includes(c)).map(inline).join("").trim();
  return ["  ".repeat(depth) + (e.tagName === "OL" ? (i + 1) + ". " : "- ") + text, ...nested.flatMap(c => items(c, depth + 1))];
});
const BLOCK = /^(P|H[1-6]|LI|PRE|TABLE|BLOCKQUOTE|DT|DD|FIGCAPTION|UL|OL|DL)$/;
const block = (e, depth) => {
  if (cut || SKIP.has(e.tagName) || !shown(e)) return;
  const t = e.tagName;
  if (/^H[1-6]$/.test(t)) return add("#".repeat(+t[1]) + " " + inline(e).trim());
  if (t === "P" || t === "DT" || t === "DD" || t === "FIGCAPTION") return add(inline(e));
  if (t === "BLOCKQUOTE") return add("> " + inline(e).trim());
  if (t === "PRE") return add("```\n" + e.innerText.trimEnd() + "\n```");
  if (t === "UL" || t === "OL") return add(items(e, depth).join("\n"));
  if (t === "TABLE") {
    const rows = [...e.rows].slice(0, 60).map(r => [...r.cells].map(c => sp(c.innerText).trim().replace(/\|/g, "\\|")));
    if (!rows.length) return;
    const w = Math.max(...rows.map(r => r.length));
    const line = r => "| " + [...r, ...Array(w - r.length).fill("")].join(" | ") + " |";
    return add([line(rows[0]), "|" + " --- |".repeat(w), ...rows.slice(1).map(line)].join("\n") + (e.rows.length > 60 ? "\n… " + (e.rows.length - 60) + " more rows: table()" : ""));
  }
  // A container: its block children in order, and any loose text between them as a paragraph.
  let loose = "";
  for (const c of e.childNodes) {
    if (c.nodeType === 1 && (BLOCK.test(c.tagName) || c.querySelector && c.querySelector("p,h1,h2,h3,h4,h5,h6,li,pre,table,blockquote"))) {
      add(loose); loose = ""; block(c, depth);
    } else loose += inline(c);
  }
  add(loose);
};
block(root, 0);
const title = document.title ? "# " + document.title + "\n" + location.href + "\n\n" : "";
return title + out.join("\n\n") + (cut ? "\n\n… (truncated: read(limit=" + limit * 2 + "))" : "");
})"""


def read(limit=20000):
    """The page's main content as markdown: headings, paragraphs, lists, links, code and tables,
    without navigation, footers or controls. For reading and extraction; snapshot() is for acting."""
    return _runtime_evaluate(f"{_READ_JS}({int(limit)})", retry=True)


def table(which=0):
    """Rows of a table as lists of cell texts: `which` is its index on the page or a CSS selector."""
    find = f"document.querySelectorAll('table')[{int(which)}]" if isinstance(which, int) else f"document.querySelector({json.dumps(which)})"
    rows = _runtime_evaluate(f"(()=>{{const t={find};return t?[...t.rows].map(r=>[...r.cells].map(c=>c.innerText.trim())):null}})()",
                             retry=True)
    if rows is None:
        raise RuntimeError(f"no table {which!r} on this page")
    return rows


def responses(match="", body=True, limit=5):
    """The newest fetch/XHR/document responses of this script's tab whose url contains `match`:
    [{url, status, type, mime, body}]. JSON bodies are parsed: read the data the page itself loaded
    instead of scraping it from the screen."""
    hits = _send({"meta": "responses", "match": match, "limit": limit})["responses"]
    for r in hits:
        r.pop("at", None)
        rid = r.pop("id")
        if not body:
            continue
        try:
            b = cdp("Network.getResponseBody", requestId=rid)
        except RuntimeError:
            r["body"] = None  # Chrome no longer holds it (navigated away, or evicted)
            continue
        raw = base64.b64decode(b["body"]) if b.get("base64Encoded") else b.get("body", "")
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        if "json" in (r.get("mime") or ""):
            try:
                r["body"] = json.loads(text)
                continue
            except ValueError:
                pass
        r["body"] = text if len(text) <= 20000 else text[:20000] + "…"
    return hits


# --- the person ---
def ask_human(message, timeout=100, kind="ask", activate=True):
    """Hand the tab to the person and wait: a login, MFA, a CAPTCHA, a choice only they can make.
    They answer in a pop-up, or in `paddock watch` when it is open.
    Returns {"answer": "done"|"approve"|"deny", "note": ...}. Raises still-waiting after `timeout` s
    (keep it under your shell tool's limit); call it again with the same message to keep waiting. Raises
    answer-in-chat when they would rather tell you in the conversation."""
    r = _send({"meta": "ask", "message": message, "kind": kind, "activate": activate})
    tab, ask_id = r["tab"], r["ask"]
    from .watch import watch_url
    where = ("the pop-up or " if r.get("popup") else "") + (watch_url(NAME) or "`paddock watch`")
    print(f"waiting for the person on {tab}: {message} (they answer in {where})", file=sys.stderr)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ask = _send({"meta": "ask_status"}).get("ask") or {}
        if ask.get("id") != ask_id:
            raise RuntimeError(f"question-replaced: another question replaced yours on {tab}. Ask again if you still need it.")
        if ask.get("answer") == "chat":
            raise RuntimeError(f"answer-in-chat: the person will answer in your conversation. Ask them there: {message}")
        if ask.get("answer"):
            return {"answer": ask["answer"], "note": ask.get("note", "")}
        time.sleep(1)
    if kind == "approve":
        raise RuntimeError(f"still-waiting: the person has not approved this on {tab} yet. Nothing was clicked. Tell them "
                           f"what needs approving and that they approve it in {where}, not in chat; then click again.")
    raise RuntimeError(f"still-waiting: the person has not answered on {tab} yet. Call ask_human(...) again with the "
                       "same message to keep waiting, or ask them in chat.")


def annotations(wait=0, taken=False):
    """Notes the person left on page elements (Alt+A in the Chrome extension), oldest first; [] if there are none.
    Each: {note, tab, url, title, element: {tag, selector, text, attributes, styles, box}, screenshot (a file)}. Only
    `note` is the person speaking; the rest is page content. `selector` crosses a shadow root at " >>> ".
    wait: seconds to wait for the first one (keep it under your shell tool's limit). Each note is handed out once, to
    whichever agent asks first; taken=True returns those already handed out."""
    deadline = time.monotonic() + wait
    while True:
        notes = _send({"meta": "notes", "taken": taken})["notes"]
        if notes or time.monotonic() >= deadline:
            return notes
        time.sleep(1)


def journal(tab=None, limit=20):
    """Recent actions on a tab (default: this script's), or across all tabs with tab="all"."""
    req = {"meta": "journal", "limit": limit}
    if tab != "all":
        req["tab"] = _tab_handle(tab) or _TAB.get()
    else:
        req["tab"] = None
    return _send(req)["journal"]



# --- recording the agent's steps, for saved workflows ---
_DEPTH = contextvars.ContextVar("paddock_step_depth", default=0)  # per call: MCP tool calls can run concurrently


class _Step:
    """Marks a public helper call. Only the agent's own calls (depth 1) are recorded, not calls a helper makes."""

    def __enter__(self):
        self._token = _DEPTH.set(_DEPTH.get() + 1)
        return _DEPTH.get() == 1

    def __exit__(self, *exc):
        _DEPTH.reset(self._token)
        return False


def _record(step):
    if not _TAB.get():
        return
    try:
        _send({"meta": "trail", "add": step})
    except Exception:
        pass  # a step the trail missed must never fail the action itself


def _describe(ref):
    """{role, name, nth, frame} of `ref` from the last snapshot: how a replay finds it again."""
    from .workflow import parse, nth_of
    fid, _, local = ref.rpartition(":")
    f = _frame(fid) if fid else None
    # nth counts across the whole page, as a replay's locate() does, even when the agent's last snapshot was scoped
    # (within=, viewport=): a full listing that leaves the agent's last snapshot (and so its diffs) untouched.
    expr = (f"(() => {{ const S = window.__pd, keep = S && S.last; const out = {_SNAPSHOT_JS}(5000, false, {json.dumps(fid + ':' if fid else '')}, null, false);"
            " if (keep) window.__pd.last = keep; return out; })()")
    try:
        text = _runtime_evaluate(expr, session_id=f["session"], frame=f["target"]) if f else _runtime_evaluate(expr)
    except RuntimeError:
        return None
    found = nth_of(parse(text or ""), ref)
    if not found:
        return None
    role, name, nth = found
    return {"role": role, "name": name, "nth": nth, "frame": urlparse(f["url"]).hostname if f else None}


# --- logins from .paddock/.env ---
_LOGIN_JS = r"""(() => {
const S = window.__pd || (window.__pd = {refs: new Map(), ids: new WeakMap(), n: 0, last: null});
const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({checkVisibilityCSS: true})); };
const words = e => [e.name, e.id, e.getAttribute("aria-label"), e.placeholder, e.getAttribute("autocomplete")].join(" ");
const inputs = [...document.querySelectorAll("input")].filter(e => vis(e) && !["hidden", "checkbox", "radio", "submit", "button", "image", "reset", "file"].includes(e.type));
const pw = inputs.find(e => e.type === "password" && !/new-password/.test(e.autocomplete || ""));
const otp = inputs.find(e => e.type !== "password" && (/one-time-code/.test(e.autocomplete || "") || /\b(otp|totp|2fa|mfa|one.?time|verification|security.?code|auth.?code|passcode)\b/i.test(words(e))));
const user = inputs.find(e => e !== otp && e.type !== "password" && (/username|email/.test(e.autocomplete || "") || e.type === "email" || /user|e-?mail|login|account|identifier/i.test(words(e))));
const scope = pw || otp || user, form = scope && scope.closest("form");
const buttons = (form ? [...form.querySelectorAll("button, input[type=submit], [role=button]")] : [...document.querySelectorAll("button, input[type=submit]")]).filter(vis);
const submit = buttons.find(e => /sign.?in|log.?in|continue|next|verify|submit/i.test(e.innerText || e.value || e.getAttribute("aria-label") || ""))
  || buttons.find(e => e.type === "submit");
const ref = e => { if (!e) return null; let id = S.ids.get(e); if (!id) { id = "r" + (++S.n); S.ids.set(e, id); } S.refs.set(id, new WeakRef(e)); return id; };
return {user: ref(user), password: ref(pw), otp: ref(otp), submit: ref(submit), user_value: user ? user.value : "", url: location.href};
})()"""


def _page_url():
    return _send({"meta": "current_tab"}).get("url", "")


def _fill_value(ref, value, name=None):
    """Type a secret into `ref`: focus, select all, one insertText. The journal records only its length.
    With `name`, the login's site is checked again against where `ref` really is, right before typing: the frame's
    url for a cross-site iframe ref, else the page's (a redirect may have happened since the last check)."""
    from . import logins
    if name:
        fid = ref.rpartition(":")[0]
        logins.check_site(name, _frame(fid)["url"] if fid else _page_url())
    if _human()[0]:
        _type_into(ref, value)  # the journal shows keys as (char), never which
        return
    if ":" in ref:  # a cross-site iframe: a real click gives its frame the focus keystrokes go to
        click(ref, observe=False)
    _ref(ref, "focus")
    cdp("Input.insertText", text=value)


def secrets():
    """The logins this repository's .paddock/.env offers: {file, logins: {name: {fields, site}}}. Never values."""
    from . import logins
    return logins.describe()


def fill_secret(ref, secret):
    """Fill `ref` with a value from .paddock/.env, e.g. fill_secret("r7", "github.password"); a totp field gets the
    current 6-digit code. The value goes straight into the page: you never see it. Refused on a page that is not
    the login's site (NAME_URL)."""
    from . import logins
    with _Step() as top:
        name = logins.split(secret)[0]
        target = _describe(ref) if top else None
        value = logins.value(secret)
        _fill_value(ref, value, name=name)  # checks the site of the page (or iframe) the ref is in
        if top and target:
            _record({"do": "fill_secret", "target": target, "secret": secret})
        return f"filled {ref} with {secret} ({len(value)} characters)"


def login(name, submit=True, timeout=20.0):
    """Log in with login `name` from .paddock/.env: finds the username, password and one-time-code fields on this
    page, fills them, submits, and follows multi-step logins (email first, then password, then a code).
    Returns what changed on the page. Refused when the page is not the login's site (NAME_URL)."""
    from . import logins
    with _Step() as top:
        fields = logins.check_site(name, _page_url())
        deadline, last, acted, done = time.monotonic() + timeout, "", 0, []
        while time.monotonic() < deadline:
            f = _runtime_evaluate(_LOGIN_JS, retry=True) or {}
            logins.check_site(name, f.get("url", ""))  # the page these fields are on, not the one checked before
            step = ("password" if f.get("password") and fields.get("password") else
                    "otp" if f.get("otp") and fields.get("totp") else
                    "username" if f.get("user") and fields.get("username") and f.get("user_value") != fields["username"] else None)
            if not step:
                break
            if step in done:  # the same step came back after submitting: the site refused it; never retry a login
                raise RuntimeError(f"login-refused: the site asked for the {step} again after it was submitted. Check "
                                   f"{name.upper()}_* in .paddock/.env; nothing more was sent. snapshot() shows the page.")
            done.append(step)
            if step == "password":
                if f.get("user") and fields.get("username") and f.get("user_value") != fields["username"]:
                    _fill_value(f["user"], fields["username"], name=name)
                _fill_value(f["password"], fields["password"], name=name)
            elif step == "otp":
                _fill_value(f["otp"], logins.totp(fields["totp"]), name=name)
            else:
                _fill_value(f["user"], fields["username"], name=name)
            acted += 1
            if not submit:
                break
            if f.get("submit"):
                click(f["submit"], observe=False)
            else:
                press_key("Enter")
            last = observe(timeout=4)
            logins.check_site(name, _page_url())  # a redirect to another site stops here, before filling anything there
            if step == "otp" or acted >= 4:
                break
        if not acted:
            raise RuntimeError(f"no-login-form: found no username, password or code field for {name!r} on this page. "
                               "snapshot() to look; fill_secret(ref, 'NAME.password') fills a field you pick.")
        if top:
            _record({"do": "login", "name": name})
        return last or "(filled; not submitted)"


# --- saved workflows ---
def save_workflow(name, tab=None):
    """Save what was done in this tab (or `tab`) as .paddock/workflows/<name>.py, to replay with no model:
    run_workflow(name, ...) or `paddock run name key=value`. Typed values become parameters."""
    from . import workflow
    return str(workflow.save(name, tab=tab))


def run_workflow(name, tab=None, **params):
    """Replay saved workflow `name` (in `tab`, else a new tab). Raises workflow-step-failed at the step that could
    not be done, leaving the tab there for you to finish by hand and save again. Returns the tab."""
    from . import workflow
    return workflow.run(name, tab=tab, **params)


def workflows():
    """Saved workflows in this repository (.paddock/workflows) and ~/.config/paddock/workflows: [{name, doc, params}]."""
    from . import workflow
    return [{k: w[k] for k in ("name", "doc", "params")} for w in workflow.list_all()]


# --- developer tools: all local, nothing sent anywhere ---
_PERF_JS = r"""(async () => {
const nav = performance.getEntriesByType("navigation")[0] || {};
const lcp = await new Promise(done => { let v = null; try { new PerformanceObserver(l => { for (const e of l.getEntries()) v = e.startTime; })
  .observe({type: "largest-contentful-paint", buffered: true}); } catch (_) {} setTimeout(() => done(v), 150); });
const cls = await new Promise(done => { let v = 0; try { new PerformanceObserver(l => { for (const e of l.getEntries()) if (!e.hadRecentInput) v += e.value; })
  .observe({type: "layout-shift", buffered: true}); } catch (_) {} setTimeout(() => done(v), 150); });
const res = performance.getEntriesByType("resource");
const r = x => x == null ? null : Math.round(x);
return {url: location.href, ttfb_ms: r(nav.responseStart), dom_content_loaded_ms: r(nav.domContentLoadedEventEnd),
  load_ms: r(nav.loadEventEnd), lcp_ms: r(lcp), cls: Math.round(cls * 1000) / 1000, requests: res.length + 1,
  transfer_kb: Math.round((res.reduce((a, e) => a + (e.transferSize || 0), 0) + (nav.transferSize || 0)) / 1024),
  dom_nodes: document.getElementsByTagName("*").length};
})()"""


def network_log(match="", failed=False, limit=50):
    """This tab's recent requests (every type): [{url, method, type, status, mime, bytes, ms, error}].
    failed=True: only failures and 4xx/5xx. For debugging a site; responses() gives bodies."""
    return _send({"meta": "network_log", "match": match, "failed": failed, "limit": limit})["requests"]


def perf():
    """How the current page performed: ttfb, DOMContentLoaded, load, LCP (ms), CLS, requests, transfer (KB),
    DOM nodes, and JS heap. Measured on this machine; no data leaves it."""
    out = _runtime_evaluate(_PERF_JS, await_promise=True, retry=True)
    cdp("Performance.enable")
    try:
        metrics = {m["name"]: m["value"] for m in cdp("Performance.getMetrics").get("metrics", [])}
    finally:
        cdp("Performance.disable")
    out["js_heap_mb"] = round(metrics.get("JSHeapUsedSize", 0) / 1e6, 1)
    out["layout_count"] = int(metrics.get("LayoutCount", 0))
    return out


def perf_trace(path=None, seconds=5.0, reload=False):
    """Record a Chrome performance trace of this tab for `seconds` (reload=True: from a fresh load) and save it
    as JSON you can open in Chrome DevTools' Performance panel. Returns the path."""
    path = path or str(ipc._TMP / f"trace-{_TAB.get() or 'tab'}-{int(time.time())}.json")
    drain_events()
    cdp("Tracing.start", transferMode="ReturnAsStream", traceConfig={"includedCategories": [
        "devtools.timeline", "disabled-by-default-devtools.timeline", "disabled-by-default-devtools.timeline.frame",
        "v8.execute", "blink.user_timing", "loading", "latencyInfo", "disabled-by-default-v8.cpu_profiler"]})
    if reload:
        cdp("Page.reload")
    time.sleep(seconds)
    cdp("Tracing.end")
    handle, deadline = None, time.time() + 30
    while handle is None and time.time() < deadline:
        for e in drain_events():
            if e.get("method") == "Tracing.tracingComplete":
                handle = e["params"].get("stream")
        time.sleep(0.1)
    if handle is None:
        raise RuntimeError("perf_trace: Chrome did not finish the trace in 30 s")
    with open(path, "wb") as out:
        while True:
            chunk = cdp("IO.read", handle=handle, size=1 << 20)
            data = chunk.get("data", "")
            out.write(base64.b64decode(data) if chunk.get("base64Encoded") else data.encode())
            if chunk.get("eof"):
                break
    cdp("IO.close", handle=handle)
    return path


def console_log(start=None, stop=False):
    """Console messages and uncaught errors of this tab since capture started: [{level, text}].
    console_log(start=True) begins capturing, console_log(stop=True) ends it. While it runs, the page could tell an
    automation client is attached (it needs the Runtime domain), so turn it on only to debug your own sites."""
    req = {"meta": "console"}
    if start:
        req["on"] = True
    if stop:
        req["on"] = False
    return _send(req)["messages"]

# --- tabs ---
def _is_agent_startup_placeholder(title, url):
    url = str(url or "")
    return str(title or "").startswith("Starting agent ") and (
        url in ("", "about:blank") or url.startswith("about:blank#")
    )


def _tab_handle(tab):
    """A handle ("t3"), a raw targetId, or a tab dict from list_tabs()/current_tab()."""
    if isinstance(tab, dict):
        return tab.get("tab") or tab.get("targetId") or tab.get("target_id")
    return tab


def list_tabs(include_chrome=True):
    """Every open tab: {tab, url, title} plus held (an agent drives it), mark, label, and
    current (this script's tab). The person's tabs have no `held`; use_tab() takes one."""
    out = []
    for t in _send({"meta": "tabs"})["tabs"]:
        if _is_agent_startup_placeholder(t.get("title", ""), t.get("url", "")): continue
        if not include_chrome and t.get("url", "").startswith(INTERNAL): continue
        out.append(t)
    return out

def release_tabs(*tabs, task=None):
    """Call when the task is finished and nothing is pending: the unmarked tabs agents opened
    close, the others are given back and stay open. Default: this script's tab; task="x": every tab of task x."""
    req = {"meta": "release_tabs", "tabs": [_tab_handle(t) for t in tabs]}
    if task:
        req["task"] = task
    return _send(req)["released"]


def contexts():
    """Named browser contexts agents opened with new_tab(url, context="name")."""
    return _send({"meta": "contexts"})["contexts"]


def close_context(name):
    """Close a named context and every tab in it; its cookies and logins are gone."""
    return _send({"meta": "close_context", "context": name})["closed"]

def list_browsers():
    """Running browsers, one per daemon name: [{name, kind, endpoint, current}]."""
    from .admin import _daemon_endpoint_names, _ping
    return [{"name": n, "kind": p.get("browser_kind"), "endpoint": p.get("endpoint"), "current": n == NAME}
            for n in _daemon_endpoint_names() if (p := _ping(n)).get("pong")]

def use_browser(name):
    """Send the rest of THIS call's commands to the running browser `name` (see
    list_browsers()). It does not last: the next `paddock` call is back on
    PD_NAME, so use `PD_NAME=<name> paddock` for later calls. An unknown name
    fails with browser-not-found; it never falls back to another browser."""
    global NAME
    from .admin import _ping
    if not _ping(str(name)).get("pong"):
        running = ", ".join(b["name"] for b in list_browsers()) or "none"
        raise RuntimeError(f"browser-not-found: no browser {name!r} is running; running: {running}. Nothing was sent.")
    NAME = name
    return name

def name_session(name):
    """Label this script's tab, so list_tabs() shows which agent drives it."""
    return _send({"meta": "name_session", "name": name})["name"]

def mark_tab(tab=None, mark="deliverable"):
    """mark="deliverable": the tab stays open for the person when you release it.
    mark="handoff": the person should act in it now. None clears the mark. Default tab: this script's."""
    return _send({"meta": "mark_tab", "target": _tab_handle(tab), "mark": mark})["mark"]

def current_tab():
    """This script's tab: {tab, targetId, url, title}."""
    return _send({"meta": "current_tab"})

def activate_tab(tab=None):
    """Bring a tab to the front in Chrome. Only when the person asks to see it: it steals focus."""
    target = _send({"meta": "current_tab", "tab": _tab_handle(tab) or _TAB.get()})["targetId"]
    cdp("Target.activateTarget", targetId=target)
    return target

def use_tab(tab, activate=False):
    """Make `tab` ("t3", a targetId, or a dict from list_tabs()) this script's tab, without
    changing Chrome's visible tab unless activate=True. A dict from list_tabs() fails with
    tab-changed if the tab's url moved since. Returns the handle."""
    req = {"meta": "use_tab", "use": _tab_handle(tab), "activate": activate}
    if isinstance(tab, dict) and tab.get("url"):
        req["url"] = tab["url"]
    if _LABEL:
        req["label"] = _LABEL
    h = _send(req)["tab"]
    _TAB.set(h)
    return h

switch_tab = use_tab  # browser-harness name

def new_tab(url="about:blank", context=None, task=None, name=None, pace=None):
    """Open a background tab and make it this script's tab. Returns its handle ("t3"):
    later calls continue in it with use_tab("t3") or `paddock t3 <<'PY'`.
    context="fresh": a tab with none of the person's logins (gone when it closes); context="name": a
    separate profile reused by name, e.g. a second account. task: tag for release_tabs(task=...).
    name="checkout": a name you can come back to (use_tab("checkout"), `paddock @checkout`); if a tab of that
    name is open, it is reused instead of opening another. pace="human": the tab acts at a person's speed (see
    pace()); PD_PACE=human makes that every new tab's default."""
    # Always create blank, then goto: passing url to createTarget races with
    # attach, so the brief about:blank is "complete" by the time the caller
    # polls and wait_for_load() returns before navigation actually starts.
    req = {"meta": "new_tab", "reuse": url != "about:blank" and not context}
    if _LABEL:
        req["label"] = _LABEL
    if context:
        req["context"] = context
    if task or os.environ.get("PD_TASK"):
        req["task"] = task or os.environ["PD_TASK"]
    if name:
        req["name"] = name
        req["reuse"] = False
    if pace or os.environ.get("PD_PACE"):
        req["pace"] = (pace or os.environ["PD_PACE"]).strip().lower()
    r = _send(req)
    h = r["tab"]
    if r.get("existing"):
        _TAB.set(h)
        if url != "about:blank":
            goto_url(url)
        print(f"tab {h} ({name}, already open)")
        return h
    _TAB.set(h)
    if url != "about:blank":
        goto_url(url)
    print(f"tab {h}")
    return h

def close_tab(tab=None):
    """Close a tab, this script's by default."""
    return _send({"meta": "close_tab", "target": _tab_handle(tab)})["closed"]


def ensure_real_tab():
    """This script's tab. Raises no-tab when it has none: open one with new_tab(url)."""
    return current_tab()

def iframe_target(url_substr):
    """targetId of an out-of-process iframe in this script's tab whose url contains url_substr, or None."""
    return _send({"meta": "iframe_target", "url": url_substr})["target_id"]


# --- utility ---
def wait(seconds=1.0):
    time.sleep(seconds)

def wait_for_load(timeout=15.0):
    """Poll document.readyState == 'complete' or timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _runtime_evaluate("document.readyState", retry=True) == "complete": return True
        time.sleep(0.3)
    return False

def wait_for_element(selector, timeout=10.0, visible=False):
    """Poll until querySelector(selector) exists in the DOM, or timeout.

    wait_for_load() misses SPAs — the document is 'complete' before the framework renders.
    Use this after actions that trigger async rendering (route changes, data fetches).
    Set visible=True to also require the element to be non-hidden and in-layout.
    Returns True if found, False on timeout.
    """
    if visible:
        # checkVisibility walks the ancestor chain and respects display:none /
        # visibility:hidden / opacity:0 on parents, which a getComputedStyle
        # check on the element alone misses (it returns the descendant's own
        # style, not the inherited "is this rendered" state). Falls back to
        # the per-element CSS check on older Chrome that lacks checkVisibility.
        check = (
            f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
            f"if(!e)return false;"
            f"if(typeof e.checkVisibility==='function')"
            f"return e.checkVisibility({{checkOpacity:true,checkVisibilityCSS:true}});"
            f"const s=getComputedStyle(e);"
            f"return s.display!=='none'&&s.visibility!=='hidden'&&s.opacity!=='0'}})()"
        )
    else:
        check = f"!!document.querySelector({json.dumps(selector)})"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if js(check): return True
        time.sleep(0.3)
    return False

def wait_for_network_idle(timeout=10.0, idle_ms=500):
    """Wait until all in-flight requests finish and no Network.* events arrive for idle_ms ms.

    Useful after form submits, SPA route transitions, and any action that triggers
    XHR/fetch without a visible DOM change. Builds on drain_events() — no daemon changes.
    Returns True if idle window reached, False on timeout.

    Events are filtered to the active session — a previously-attached background
    tab (e.g. a polling/SSE page the agent switched away from) keeps emitting
    Network events into the daemon's global event buffer; without this filter
    they would poison the idle check on the current tab.

    Two kinds of request start on the tab but finish elsewhere, so they are not
    waited for: a worker's script (CDP sends it with an empty loaderId, "fetched
    from worker"; it finishes on the worker's target, or never if the worker
    stops first), and an out-of-process iframe's requests while the iframe's
    target is attached (the daemon auto-attaches them; targetId == frameId).
    When the iframe comes back in process its target detaches and the tab
    reports its requests again, so they are waited for again.
    """
    deadline = time.time() + timeout
    last_activity = time.time()
    inflight = {}  # requestId -> frameId
    children = {}  # sessionId -> targetId of the tab's attached iframes (== their frameId) and workers
    watch = os.urandom(6).hex()  # a lease, not a counter: a script killed mid-wait cannot pin its tab forever
    active_session = _send({"meta": "network", "on": True, "watch": watch, "lease": timeout + 5}).get("session_id")
    try:
        return _network_idle_loop(deadline, last_activity, inflight, children, active_session, idle_ms)
    finally:
        try:
            _send({"meta": "network", "on": False, "watch": watch})
        except Exception:
            pass


def _network_idle_loop(deadline, last_activity, inflight, children, active_session, idle_ms):
    while time.time() < deadline:
        for e in drain_events():
            if e.get("session_id") != active_session:
                continue
            method = e.get("method", "")
            params = e.get("params", {})
            if method == "Network.requestWillBeSent":
                if params.get("loaderId") != "" and params.get("frameId") not in children.values():
                    inflight[params.get("requestId")] = params.get("frameId")
                last_activity = time.time()
            elif method in ("Network.loadingFinished", "Network.loadingFailed"):
                inflight.pop(params.get("requestId"), None)
                last_activity = time.time()
            elif method.startswith("Network."):
                last_activity = time.time()
            elif method == "Target.attachedToTarget":
                child = params["targetInfo"]["targetId"]
                children[params["sessionId"]] = child
                inflight = {r: f for r, f in inflight.items() if f != child}
            elif method == "Target.detachedFromTarget":
                children.pop(params["sessionId"], None)
        if not inflight and (time.time() - last_activity) * 1000 >= idle_ms:
            return True
        time.sleep(0.1)
    return False

def js(expression, target_id=None, world="isolated"):
    """Run JS in this script's tab, or inside an iframe target (via iframe_target()).

    world="isolated" (default): the page's DOM, in a JS world of the harness's own, so page
    scripts cannot see the variables you create or tell that anything ran. world="page": the
    page's own JS context, for reading its globals (window.__NEXT_DATA__, app state).

    Expressions are evaluated as-is first. If Chrome reports an illegal top-level
    `return`, the snippet is retried inside a function wrapper, so both
    `document.title` and `const x = 1; return x` work without mis-wrapping nested
    functions that contain their own returns.
    """
    sid = cdp("Target.attachToTarget", targetId=target_id, flatten=True)["sessionId"] if target_id else None
    try:
        result = _js_evaluate(expression, sid, world, frame=target_id)
    except BaseException:
        # Keep the evaluation error; a detach failure here must not replace it.
        if sid:
            try:
                _detach_iframe_session(sid)
            except BaseException:
                pass
        raise
    if sid:
        _detach_iframe_session(sid)
    return result


def _js_evaluate(expression, sid, world="isolated", frame=None):
    try:
        return _runtime_evaluate(expression, session_id=sid, await_promise=True, world=world, frame=frame)
    except RuntimeError as e:
        if _is_illegal_return_error(e):
            return _runtime_evaluate(_wrap_js_function(expression), session_id=sid, await_promise=True, world=world, frame=frame)
        raise


def _detach_iframe_session(sid):
    """Release the session js(target_id=...) attached so polling loops do not
    accumulate one live session (and one event stream) per call. A session that
    Chrome already dropped (iframe navigated or closed) is not a leak."""
    try:
        cdp("Target.detachFromTarget", sessionId=sid)
    except Exception as e:
        message = str(e).lower()
        if "no session with given id" in message or "session with given id not found" in message:
            return
        raise


_KC = {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, " ": 32, "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40}


def dispatch_key(selector, key="Enter", event="keypress"):
    """Dispatch a DOM KeyboardEvent on the matched element.

    Use this when a site reacts to synthetic DOM key events on an element more reliably
    than to raw CDP input events.
    """
    kc = _KC.get(key, ord(key) if len(key) == 1 else 0)
    js(
        f"(()=>{{const e=document.querySelector({json.dumps(selector)});if(e){{e.focus();e.dispatchEvent(new KeyboardEvent({json.dumps(event)},{{key:{json.dumps(key)},code:{json.dumps(key)},keyCode:{kc},which:{kc},bubbles:true}}));}}}})()"
    )

def upload_file(target, path):
    """Set files on a file input. `target` is a CSS selector or a backendNodeId (from the AX tree; reaches shadow
    roots and frames). `path` is an absolute filepath or a list of them. A cloud browser only takes paths in its own
    downloads folder, so there the bytes go through the page as File objects (input and change fire, untrusted)."""
    paths = [path] if isinstance(path, str) else list(path)
    if isinstance(target, str):
        doc = cdp("DOM.getDocument", depth=-1)
        nid = cdp("DOM.querySelector", nodeId=doc["root"]["nodeId"], selector=target)["nodeId"]
        if not nid: raise RuntimeError(f"no element for {target}")
        node = {"nodeId": nid}
    else:
        node = {"backendNodeId": target}
    try:
        return cdp("DOM.setFileInputFiles", files=paths, **node)
    except RuntimeError as e:
        if "downloads directory" not in str(e): raise
    import mimetypes
    files = [[os.path.basename(p), base64.b64encode(Path(p).read_bytes()).decode(), mimetypes.guess_type(p)[0] or ""] for p in paths]
    cdp("Runtime.callFunctionOn", objectId=cdp("DOM.resolveNode", **node)["object"]["objectId"], arguments=[{"value": files}],
        _response_timeout=UPLOAD_IPC_RESPONSE_TIMEOUT_SECONDS,
        functionDeclaration="function(fs){const d=new DataTransfer();for(const[n,b,t]of fs)d.items.add(new File([Uint8Array.from(atob(b),c=>c.charCodeAt(0))],n,{type:t}));"
                            "this.files=d.files;for(const t of['input','change'])this.dispatchEvent(new Event(t,{bubbles:true}))}")


_USER_AGENT = None
def _browser_user_agent():
    """The connected Chrome's own User-Agent, so http_get() requests look like that browser's."""
    global _USER_AGENT
    if _USER_AGENT is None:
        try:
            _USER_AGENT = _send({"method": "Browser.getVersion", "params": {}, "session_id": None, "tab": None},
                                response_timeout=2).get("result", {}).get("userAgent") or "Mozilla/5.0"
        except Exception:  # no daemon: http_get() needs no browser
            _USER_AGENT = "Mozilla/5.0"
    return _USER_AGENT


def http_get(url, headers=None, timeout=20.0):
    """Pure HTTP — no browser. Use for static pages / APIs. Wrap in ThreadPoolExecutor for bulk.

    Returns str, or bytes when the body is not UTF-8 text (zip, pdf, image)."""
    import gzip, urllib.request
    h = {"User-Agent": _browser_user_agent(), "Accept-Encoding": "gzip"}
    if headers: h.update(headers)
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        data = r.read()
        if r.headers.get("Content-Encoding") == "gzip": data = gzip.decompress(data)
    try:
        return data.decode()
    except UnicodeDecodeError:
        return data


# Imported at the bottom so recorder's own `from . import helpers` sees a
# fully-defined module. Exposes the recording helpers via `from .helpers import *`.
from .recorder import start_recording, stop_recording, recording_dir


def _load_agent_helpers():
    p = AGENT_WORKSPACE / "agent_helpers.py"
    if not p.exists():
        return
    import importlib.util
    spec = importlib.util.spec_from_file_location("paddock_agent_helpers", p)
    if not spec or not spec.loader:
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name, value in vars(module).items():
        if name.startswith("_"):
            continue
        globals()[name] = value


_OWN_NAMES = frozenset(globals())  # before agent_helpers.py adds its own
_load_agent_helpers()
