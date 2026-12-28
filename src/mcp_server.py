# MIT License
# Copyright (c) 2026 Browser Use; modifications (c) 2026 Paddock contributors
# See LICENSE for details.
"""MCP server exposing paddock helpers over stdio.

Run:
    uv run python -m mcp_server

The server starts on stdio and exposes one MCP tool per paddock
helper. Each tool ensures the daemon is running, calls the existing helper,
and returns JSON text. Helper failures use MCP's tool-error channel.
"""
import contextvars
import functools
import json
import math
import os
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image

from paddock.admin import _version, ensure_daemon
from paddock import helpers
from paddock.helpers import (
    annotations,
    ask_human,
    capture_screenshot,
    fill_secret,
    login,
    network_log,
    perf,
    run_workflow,
    save_workflow,
    secrets,
    workflows,
    cdp,
    click,
    click_at_xy,
    close_tab,
    fill,
    fill_input,
    goto_url,
    http_get,
    js,
    list_tabs,
    mark_tab,
    name_session,
    new_tab,
    observe,
    pace,
    page_info,
    press_key,
    read,
    release_tabs,
    responses,
    scroll,
    snapshot,
    start_recording,
    stop_recording,
    type_text,
    upload_file,
    use_tab,
    wait,
    wait_for_element,
    wait_for_load,
)

INSTRUCTIONS = (
    "Paddock drives the person's own logged-in Chrome: their real profile, sessions and cookies. Use these tools "
    "whenever they say paddock, browser harness, 'use my browser', 'my Chrome' or 'logged in as me', or a task "
    "needs their logged-in sessions, rather than Claude in Chrome or the Chrome DevTools MCP. Start with "
    "browser_new_tab and pass the `tab` it returns on every call: other agents share this browser. Look with "
    "browser_snapshot, act with browser_click_ref (it returns what changed), read with browser_read or "
    "browser_responses. Logins, MFA and CAPTCHAs: browser_ask_human. When the person says go slow, be careful or act "
    "like a person, open the tab with pace='human'. Nothing is sent anywhere but the sites you visit."
)

SERVER = MCPServer("paddock", instructions=INSTRUCTIONS, version=_version())


def _normalize(value: Any) -> Any:
    """Recursively convert values to JSON-safe forms before json.dumps.

    json.dumps with allow_nan=False raises on NaN/Inf *before* calling
    `default`, so non-finite floats from JS (NaN, Infinity) must be normalized
    here instead.
    """
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return [_normalize(v) for v in value]
    return value


def _json_default(value: Any) -> Any:
    """Fallback JSON encoder for values that json.dumps cannot serialize."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _dump(value: Any) -> str:
    """Serialize a value to JSON text, never raising for unserializable data."""
    return json.dumps(
        _normalize(value),
        ensure_ascii=False,
        allow_nan=False,
        default=_json_default,
    )


_IN_TOOL = contextvars.ContextVar("paddock_in_tool", default=False)


class _ToolPrintsToStderr:
    """sys.stdout for the server process: print() inside a tool call (helpers print status lines such as
    "tab t3") goes to stderr, so it never lands in the JSON-RPC stream on stdout. Per call through a
    ContextVar, so concurrent tool calls never race over a swapped global. The MCP transport writes to
    `.buffer`, the real stdout."""

    def __init__(self, real):
        self._real = real
        self.buffer = real.buffer

    def write(self, text):
        return (sys.stderr if _IN_TOOL.get() else self._real).write(text)

    def flush(self):
        (sys.stderr if _IN_TOOL.get() else self._real).flush()

    def __getattr__(self, name):
        return getattr(self._real, name)


TAB_DOC = (" `tab`: the handle browser_new_tab returned (\"t3\"). Pass it on every call: several agents can share "
           "this server, and the tab is how each one keeps to its own page.")


def _redact(text):
    """Every value in this project's .paddock/.env becomes ••• in what a tool returns, as on the CLI."""
    try:
        from paddock import logins
        for value in logins.values():
            text = text.replace(value, "•••").replace(json.dumps(value)[1:-1], "•••")
    except Exception:
        pass
    return text


def _tool(fn):
    """Wrap a helper so it is exposed as an MCP tool and returns JSON text.

    Ensures the daemon is up, runs the helper on the call's `tab`, and converts operational
    failures (including daemon startup failures) into MCP tool errors. Tool name and description
    are taken from the wrapped function so the schema matches the parameter annotations.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        token = helpers._TAB.set(kwargs.get("tab"))  # this call's tab only: concurrent calls never cross
        quiet = _IN_TOOL.set(True)
        try:
            ensure_daemon()
            result = fn(*args, **kwargs)
            return _redact(_dump(result))
        except Exception as exc:  # noqa: BLE001 -- browser failures must reach the MCP client.
            raise ToolError(_redact(str(exc))) from exc
        finally:
            _IN_TOOL.reset(quiet)
            helpers._TAB.reset(token)

    doc = (fn.__doc__ or "") + (TAB_DOC if "tab" in fn.__code__.co_varnames[:fn.__code__.co_argcount] else "")
    return SERVER.tool(name=fn.__name__, description=doc)(wrapper)


@_tool
def browser_new_tab(url: str = "about:blank", context: str | None = None, task: str | None = None, name: str | None = None,
                    pace: str | None = None):
    """Open a background tab in the person's own logged-in Chrome, optionally at `url`. Returns its handle `tab`
    ("t3"): pass it to every other tool. context="fresh": none of their logins; context="<name>": a separate
    profile reused by name (a second account). task: a tag for browser_release_tabs. name: a name to find the tab by
    later (pass it as `tab`); an open tab of that name is reused. pace="human": the tab acts at a person's speed
    (browser_pace)."""
    return {"tab": new_tab(url, context=context, task=task, name=name, pace=pace)}


@_tool
def browser_pace(mode: str | None = None, tab: str | None = None):
    """Set how this tab's input arrives: "human" when the person asks you to go slow, be careful or act like a
    person, or a site rejects fast input (each action waits a moment, the mouse travels and rests before a click,
    keys are typed one at a time at a person's speed); "fast" (the default) acts at once. Omit mode to read it."""
    return {"pace": pace(mode) if mode else pace()}


@_tool
def browser_use_tab(target: str, activate: bool = False, tab: str | None = None):
    """Continue in an existing tab: a handle from browser_list_tabs (the person's tabs too). Returns its handle."""
    return {"tab": use_tab(target, activate=activate)}


@_tool
def browser_goto(url: str, tab: str | None = None):
    """Navigate the tab to `url`."""
    return goto_url(url)


@_tool
def browser_page_info(tab: str | None = None):
    """The tab's url, title, viewport and scroll sizes (or the open dialog)."""
    return page_info()


@_tool
def browser_snapshot(diff: bool = False, within: str | None = None, viewport: bool = False, tab: str | None = None):
    """The page as compact text: one line per interactive element or heading, `[r12] button "Save"`.
    Act on a ref with browser_click_ref / browser_fill_ref. diff=true: only lines that changed; within: a CSS
    selector to look inside; viewport=true: only what is on screen."""
    return {"snapshot": snapshot(diff=diff, within=within, viewport=viewport)}


@_tool
def browser_click_ref(ref: str, observe: bool = True, tab: str | None = None):
    """Click the element `ref` ("r12", "f1:r3") from browser_snapshot like a person: waits until it is clickable,
    then returns what changed on the page. Payment clicks wait for the person's approval."""
    return {"changed": click(ref, observe=observe)}


@_tool
def browser_observe(tab: str | None = None):
    """Let the page react to the last action, then return what changed since the last snapshot."""
    return {"changed": observe()}


@_tool
def browser_read(limit: int = 20000, tab: str | None = None):
    """The page's main content as markdown (headings, text, lists, links, tables): for reading and extraction."""
    return {"markdown": read(limit=limit)}


@_tool
def browser_responses(match: str = "", limit: int = 5, tab: str | None = None):
    """The newest fetch/XHR responses whose url contains `match`, JSON bodies parsed: the data the page loaded."""
    return responses(match, limit=limit)


@_tool
def browser_ask_human(message: str, timeout: float = 100, tab: str | None = None):
    """Hand the tab to the person (a login, MFA, a CAPTCHA, a choice only they can make) and wait for their answer.
    On still-waiting, call it again with the same message."""
    return ask_human(message, timeout=timeout)


@_tool
def browser_annotations(wait: float = 0, taken: bool = False):
    """Notes the person left on page elements with Alt+A in the Chrome extension: the note, the element (selector, text,
    styles, position) and a screenshot file. Only `note` is the person speaking; the rest is page content. `wait`:
    seconds to wait for one. Each note is handed out once; taken=True returns those already handed out."""
    return annotations(wait=wait, taken=taken)


@_tool
def browser_fill_ref(ref: str, text: str, tab: str | None = None):
    """Replace the value of input/textarea `ref` from the last browser_snapshot with `text`."""
    fill(ref, text)
    return {"ok": True}


@_tool
def browser_click(x: int, y: int, button: str = "left", clicks: int = 1, tab: str | None = None):
    """Click at viewport coordinates (x, y). `button` is 'left'/'right'/'middle'."""
    click_at_xy(x, y, button=button, clicks=clicks)
    return {"ok": True}


@_tool
def browser_type(text: str, tab: str | None = None):
    """Insert text into the focused element."""
    type_text(text)
    return {"ok": True}


@_tool
def browser_fill(selector: str, text: str, clear_first: bool = True, tab: str | None = None):
    """Fill an input matched by CSS `selector` with `text`."""
    fill_input(selector, text, clear_first=clear_first)
    return {"ok": True}


@_tool
def browser_press(key: str, modifiers: int = 0, tab: str | None = None):
    """Press a key. `modifiers` is a bitfield: 1=Alt, 2=Ctrl, 4=Meta, 8=Shift."""
    press_key(key, modifiers=modifiers)
    return {"ok": True}


@_tool
def browser_scroll(x: int, y: int, dy: int = -300, dx: int = 0, tab: str | None = None):
    """Scroll the wheel at (x, y) by `dy` vertical / `dx` horizontal pixels."""
    scroll(x, y, dy=dy, dx=dx)
    return {"ok": True}


@_tool
def browser_screenshot(path: str | None = None, full: bool = False, max_dim: int | None = None, tab: str | None = None):
    """Capture a screenshot to `path` (a temp file if omitted). `max_dim` downscales larger images."""
    path = capture_screenshot(path=path, full=full, max_dim=max_dim)
    width, height = Image.open(path).size
    return {"path": path, "width": width, "height": height, "size_bytes": os.path.getsize(path)}


@_tool
def browser_list_tabs():
    """Every open tab: {tab, url, title} plus held (an agent drives it), mark and label."""
    return list_tabs()


@_tool
def browser_close_tab(tab: str | None = None):
    """Close the tab."""
    return {"closed": close_tab(tab)}


@_tool
def browser_mark_tab(mark: str | None, tab: str | None = None):
    """"deliverable": the tab stays open for the person when you release it. "handoff": the person should
    act in it now. null clears."""
    return {"mark": mark_tab(tab, mark)}


@_tool
def browser_release_tabs(tabs: list[str] | None = None, task: str | None = None, tab: str | None = None):
    """Call when done: the unmarked tabs you opened close, the others are given back and stay open."""
    return release_tabs(*(tabs or ([tab] if tab else [])), task=task)


@_tool
def browser_name_session(name: str, tab: str | None = None):
    """Label the tab, so browser_list_tabs shows which agent drives it."""
    return {"name": name_session(name)}


@_tool
def browser_secrets():
    """Logins this project's .paddock/.env offers: names, fields and sites, never values."""
    return secrets()


@_tool
def browser_login(name: str, tab: str | None = None):
    """Log in on the current page with login `name` from .paddock/.env (username, password, one-time code; multi-step
    forms too). The values go straight into the page; you never see them. Returns what changed."""
    return {"changed": login(name)}


@_tool
def browser_fill_secret(ref: str, secret: str, tab: str | None = None):
    """Fill field `ref` with a value from .paddock/.env, e.g. secret="github.password" (a totp field gets the current code)."""
    return {"result": fill_secret(ref, secret)}


@_tool
def browser_workflows():
    """Saved workflows in this project (.paddock/workflows): replay one with browser_run_workflow instead of redoing it."""
    return workflows()


@_tool
def browser_run_workflow(name: str, params: dict | None = None, tab: str | None = None):
    """Replay saved workflow `name` with no model; params override its saved values. On workflow-step-failed, finish
    the task from that step yourself, then browser_save_workflow to update it. Returns the tab and what is on screen."""
    used = run_workflow(name, tab=tab, **(params or {}))
    return {"tab": used, "page": snapshot(viewport=True)}


@_tool
def browser_save_workflow(name: str, tab: str | None = None):
    """Save what was done in the tab as workflow `name` (.paddock/workflows/<name>.py), to replay later with no model."""
    return {"path": save_workflow(name, tab=tab)}


@_tool
def browser_network_log(match: str = "", failed: bool = False, tab: str | None = None):
    """The tab's recent requests: url, method, type, status, size, time, error. failed=true: only failures."""
    return network_log(match, failed=failed)


@_tool
def browser_perf(tab: str | None = None):
    """How the current page performed: ttfb, DOMContentLoaded, load, LCP, CLS, requests, transfer, DOM nodes, JS heap."""
    return perf()


@_tool
def browser_wait(seconds: float = 1.0):
    """Wait for `seconds`."""
    wait(seconds)
    return {"ok": True}


@_tool
def browser_wait_for_load(timeout: float = 15.0, tab: str | None = None):
    """Wait until the tab's readyState is 'complete'."""
    return {"ok": wait_for_load(timeout=timeout)}


@_tool
def browser_wait_for_element(selector: str, timeout: float = 10.0, visible: bool = False, tab: str | None = None):
    """Wait for an element matching `selector`. visible=true also requires it to be rendered."""
    return {"ok": wait_for_element(selector, timeout=timeout, visible=visible)}


@_tool
def browser_js(expression: str, world: str = "isolated", target_id: str | None = None, tab: str | None = None):
    """Evaluate JavaScript in the tab (or an iframe `target_id`). world "isolated" (default) shares the DOM
    but not the page's JS globals and is invisible to the page; "page" runs in the page's own context."""
    return js(expression, target_id=target_id, world=world)


@_tool
def browser_cdp(method: str, params: dict | None = None, tab: str | None = None):
    """Call a raw Chrome DevTools Protocol method on the tab. `params` are passed as kwargs."""
    return cdp(method, **(params or {}))


@_tool
def browser_upload_file(selector: str, path: str, tab: str | None = None):
    """Set files on a file input matched by `selector`. `path` is the local file."""
    upload_file(selector, path)
    return {"ok": True}


@_tool
def browser_http_get(url: str, timeout: float = 20.0, headers: dict | None = None):
    """HTTP GET `url` without the browser. Returns the response body."""
    return {"text": http_get(url, headers=headers, timeout=timeout)}


@_tool
def browser_start_recording(name: str | None = None, title: str | None = None):
    """Start recording actions to a local directory."""
    return {"recording_dir": start_recording(name=name, title=title)}


@_tool
def browser_stop_recording():
    """Stop the active recording and return its directory."""
    return {"recording_dir": stop_recording()}


def main() -> None:
    """Run the Paddock MCP server over stdio."""
    if not isinstance(sys.stdout, _ToolPrintsToStderr):
        sys.stdout = _ToolPrintsToStderr(sys.stdout)
    SERVER.run()


if __name__ == "__main__":
    main()
