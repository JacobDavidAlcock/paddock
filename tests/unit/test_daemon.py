import asyncio
import json
import os
import socket
import time

import pytest

from paddock import daemon


def test_publish_own_pid_never_truncates_parent_record(tmp_path, monkeypatch):
    pid_file = tmp_path / "daemon.pid"
    pid_file.write_text('{"pid":4321,"started":"process start with spaces"}')
    real_replace = os.replace
    observed = []

    def replace(src, dst):
        observed.append(pid_file.read_text())
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    daemon._publish_own_pid(pid_file, pid=4321)

    expected = '{"pid":4321,"started":"process start with spaces"}'
    assert observed == [expected]
    assert pid_file.read_text() == expected


@pytest.mark.parametrize(
    ("url", "label"),
    [
        (
            "ws://openclaw-internal:secret@127.0.0.1:18792/devtools/browser/id?token=x",
            "ws://127.0.0.1:18792",
        ),
        ("wss://provider.example/session/private-id?token=secret", "wss://provider.example"),
        ("wss://0123abcd-session.cdp.browser-use.com/devtools/browser/uuid", "wss://*.browser-use.com"),
        ("ws://10.0.0.7:9222/devtools/browser/id", "ws://10.0.0.7:9222"),
        ("wss://[::1]:9222/devtools/browser/id", "wss://[::1]:9222"),
        ("not-a-url", "<redacted-cdp-endpoint>"),
    ],
)
def test_safe_connection_label_removes_credentials_paths_and_queries(url, label):
    assert daemon._safe_connection_label(url) == label



@pytest.mark.parametrize(("kind", "marked"), [("cdp", True), ("local", False)])
def test_connecting_to_a_remote_browser_binds_the_name(monkeypatch, kind, marked):
    import types

    written = []

    class FakeClient:
        def __init__(self, url):
            self._event_registry = types.SimpleNamespace(handle_event=None)

        async def start(self):
            pass

        async def send_raw(self, method, params=None, session_id=None):
            return {"targetInfos": []}

    monkeypatch.setattr(daemon, "log", lambda msg: None)
    monkeypatch.setattr(daemon, "get_ws_url", lambda: "ws://127.0.0.1:1/devtools/browser/x")
    monkeypatch.setattr(daemon, "CDPClient", FakeClient)
    monkeypatch.setattr(daemon, "_PatientCDPClient", FakeClient)
    monkeypatch.setattr(daemon, "BROWSER_KIND", kind)
    monkeypatch.setattr(daemon.ipc, "write_remote_marker", lambda *a: written.append(a))

    asyncio.run(daemon.Daemon().start())

    assert written == ([(daemon.NAME, kind)] if marked else [])


def test_explicit_shutdown_frees_the_remote_name(monkeypatch):
    cleared = []
    d = daemon.Daemon()
    d.stop = asyncio.Event()
    monkeypatch.setattr(daemon.ipc, "clear_remote_marker", cleared.append)

    assert asyncio.run(d.handle({"meta": "shutdown"})) == {"ok": True}
    assert cleared == [daemon.NAME]


def test_daemon_exits_when_the_cdp_websocket_goes_away(monkeypatch):
    """A cloud browser timing out closes CDP with 1001. The daemon used to stay
    alive and stale forever; now the end of the socket stops it."""
    import types
    import websockets
    from cdp_use.client import CDPClient

    logs = []
    monkeypatch.setattr(daemon, "log", logs.append)

    async def main():
        async def close_going_away(ws):
            await asyncio.sleep(0.05)
            await ws.close(1001, "browser session ended")

        async with websockets.serve(close_going_away, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = CDPClient(f"ws://127.0.0.1:{port}")
            await client.start()
            d = types.SimpleNamespace(cdp=client, stop=asyncio.Event())
            await asyncio.wait_for(daemon._watch_cdp(d), 5)
            return d.stop.is_set()

    assert asyncio.run(main()) is True
    assert any("code=1001" in line for line in logs)


def test_owner_watch_stops_the_daemon_only_after_the_owner_dies(monkeypatch):
    import subprocess
    import sys
    import types

    monkeypatch.setattr(daemon, "log", lambda msg: None)
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

    async def main():
        d = types.SimpleNamespace(stop=asyncio.Event())
        watch = asyncio.create_task(daemon._watch_owner(d, owner.pid, interval=0.05))
        await asyncio.sleep(0.3)
        alive_stop = d.stop.is_set()
        owner.kill()
        owner.wait()
        await asyncio.wait_for(watch, 5)
        return alive_stop, d.stop.is_set()

    try:
        assert asyncio.run(main()) == (False, True)
    finally:
        owner.kill()


@pytest.mark.parametrize(("raw", "pid"), [("", None), ("abc", None), ("0", None), ("-3", None), ("4242", 4242)])
def test_owner_pid_is_opt_in_and_validated(monkeypatch, raw, pid):
    monkeypatch.setattr(daemon, "log", lambda msg: None)
    monkeypatch.setenv("PD_OWNER_PID", raw)

    assert daemon._owner_pid() == pid


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP"])
def test_sigterm_and_sighup_run_the_normal_shutdown(tmp_path, sig):
    """Without a handler SIGTERM killed the daemon outright, so its finally
    block never stopped the cloud browser. Run in a child: if the handler is
    missing the signal kills that child, not pytest."""
    import subprocess
    import sys

    code = f"""
import asyncio, os, signal, types
from paddock import daemon
daemon.log = lambda msg: None
async def main():
    d = types.SimpleNamespace(stop=asyncio.Event())
    daemon._stop_on_signals(d)
    os.kill(os.getpid(), signal.{sig})
    await asyncio.wait_for(d.stop.wait(), 5)
    print("graceful")
asyncio.run(main())
"""
    env = {**os.environ, "PD_HOME": str(tmp_path), "ANONYMIZED_TELEMETRY": "false"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)

    assert (out.returncode, out.stdout.strip()) == (0, "graceful"), out.stderr


class _Browser:
    """A fake browser: pages by target id, sessions, and every CDP call it received."""

    def __init__(self, *pages):
        self.calls = []  # (method, params, session_id)
        self.pages = dict(pages)  # target_id -> url
        self.stale = set()  # sessions Chrome no longer knows
        self.fail = {}  # method -> exception raised once
        self.n = 0

    def info(self, tid):
        return {"targetId": tid, "type": "page", "url": self.pages[tid], "title": tid}

    async def send_raw(self, method, params=None, session_id=None):
        params = params or {}
        self.calls.append((method, params, session_id))
        if session_id in self.stale:
            raise RuntimeError("{'code': -32001, 'message': 'Session with given id not found'}")
        if method in self.fail:
            raise self.fail.pop(method)
        tid = params.get("targetId")
        if method in ("Target.getTargetInfo", "Target.attachToTarget") and tid not in self.pages:
            raise RuntimeError("No target with given id found")
        if method == "Target.getTargets":
            return {"targetInfos": [self.info(t) for t in self.pages]}
        if method == "Target.getTargetInfo":
            return {"targetInfo": self.info(tid)}
        if method == "Target.createTarget":
            self.n += 1
            self.pages[f"tab-{self.n}"] = params["url"]
            return {"targetId": f"tab-{self.n}"}
        if method == "Target.attachToTarget":
            self.n += 1
            return {"sessionId": f"s{self.n}-{tid}"}
        if method == "Target.attachToBrowserTarget":
            return {"sessionId": "browser-session"}
        if method == "Target.closeTarget":
            self.pages.pop(tid, None)
        if method == "Target.detachFromTarget":
            self.stale.add(params["sessionId"])
        if method == "Page.createIsolatedWorld":
            self.n += 1
            return {"executionContextId": 100 + self.n}
        return {}

    def sent(self, method):
        return [s for m, _p, s in self.calls if m == method]

    def tab_of(self, session):
        return session.split("-", 1)[1]


def _daemon(*pages):
    d = daemon.Daemon()
    d.cdp = _Browser(*pages)
    d.info = {t: d.cdp.info(t) for t in d.cdp.pages}
    return d


def _run(d, *reqs):
    async def go():
        return [await d.handle(r) for r in reqs]
    return asyncio.run(go())




# --- owners and their tabs ---


def _frames(d, *frames):
    """Iframe targets as Chrome reports them: (target id, url, parent frame id or None)."""
    for tid, url, parent in frames:
        d.cdp.pages[tid] = url  # attachable in the fake browser
        d.info[tid] = {"targetId": tid, "type": "iframe", "url": url, **({"parentFrameId": parent} if parent else {})}



def test_connection_status_is_healthy_before_any_tab():
    d = _daemon(PERSON)

    [r] = _run(d, meta("connection_status"))

    assert r == {"target_id": None, "session_id": None, "page": None}
    assert d.cdp.sent("Target.createTarget") == []



# --- stale sessions (S1) ---


def test_explicit_stale_session_is_not_redirected():
    """Explicit session requests keep their exact-session semantics."""
    d = _daemon()
    d.cdp.stale.add("explicit-stale-session")

    [r] = _run(d, {**req(None, "Runtime.evaluate", expression="1"), "session_id": "explicit-stale-session"})

    assert "Session with given id not found" in r["error"]
    assert d.cdp.calls == [("Runtime.evaluate", {"expression": "1"}, "explicit-stale-session")]


# --- tab marker and domains ---

def _titles(d):
    """Title prefixes the daemon wrote, in order, as (prefix, tab)."""
    return [(json.loads(p["expression"].rsplit("(", 1)[1].rstrip(")")), d.cdp.tab_of(s))
            for m, p, s in d.cdp.calls if m == "Runtime.evaluate"]


def _settle(d, *reqs, events=()):
    async def go():
        out = [await d.handle(r) for r in reqs]
        for e in events:
            d._record_event(*e)
        for _ in range(3):
            await asyncio.sleep(0)
        return out
    return asyncio.run(go())




def test_local_handshake_retries_an_immediate_403_then_connects(monkeypatch):
    """Cold launch: Chrome's DevTools server is up before its first window, so the
    first connection is denied at once (no dialog). The daemon retries instead of
    reporting permission-blocked."""
    import asyncio
    attempts = []

    class Client:
        def __init__(self, url):
            self.url = url
        async def start(self):
            attempts.append(1)
            if len(attempts) < 3:
                raise RuntimeError("server rejected WebSocket connection: HTTP 403")

    slept = []
    async def fake_sleep(s):
        slept.append(s)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "local")
    monkeypatch.setattr(daemon, "_PatientCDPClient", Client)
    monkeypatch.setattr(daemon.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    logged = []
    monkeypatch.setattr(daemon, "log", lambda m: logged.append(m))
    d = daemon.Daemon()
    d.cdp = Client("ws://x")
    asyncio.run(d._start_cdp_retrying_early_denials("ws://x"))
    assert len(attempts) == 3 and slept == [daemon.EARLY_DENIAL_DELAY] * 2
    assert logged[-1].startswith("handshake-wait"), "ensure_daemon keys off the log tail"


def test_local_handshake_does_not_retry_a_slow_403_or_a_timeout(monkeypatch):
    import asyncio
    monkeypatch.setattr(daemon, "BROWSER_KIND", "local")
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "EARLY_DENIAL_WINDOW", -1.0)  # every 403 counts as slow (a person clicked Cancel)
    attempts = []

    class Client:
        def __init__(self, url): pass
        async def start(self):
            attempts.append(1)
            raise RuntimeError("server rejected WebSocket connection: HTTP 403")
    d = daemon.Daemon(); d.cdp = Client("ws://x")
    with pytest.raises(RuntimeError):
        asyncio.run(d._start_cdp_retrying_early_denials("ws://x"))
    assert attempts == [1]

    monkeypatch.setattr(daemon, "EARLY_DENIAL_WINDOW", 1.5)
    class Timeout(Client):
        async def start(self):
            attempts.append(2)
            raise RuntimeError("timed out during opening handshake")
    d = daemon.Daemon(); d.cdp = Timeout("ws://x")
    with pytest.raises(RuntimeError):
        asyncio.run(d._start_cdp_retrying_early_denials("ws://x"))
    assert attempts == [1, 2]


def test_close_inspect_tabs_only_when_the_harness_opened_one(monkeypatch, tmp_path):
    monkeypatch.setenv("PD_CONFIG_DIR", str(tmp_path))
    inspect = ("inspect-tab", "chrome://inspect/#remote-debugging")
    d = _daemon(inspect, PERSON)
    monkeypatch.setattr(daemon, "harness_opened_inspect", lambda: False)
    asyncio.run(d._close_inspect_tabs([d.cdp.info(t) for t in list(d.cdp.pages)]))
    assert d.cdp.sent("Target.closeTarget") == []

    monkeypatch.setattr(daemon, "harness_opened_inspect", lambda: True)
    asyncio.run(d._close_inspect_tabs([d.cdp.info(t) for t in list(d.cdp.pages)]))
    assert list(d.cdp.pages) == ["person-tab"]


# --- lifecycle ---


def test_ping_is_not_activity():
    d = _daemon()
    d.last = 0
    _run(d, {"meta": "ping"})
    assert d.last == 0
    _run(d, meta("tabs"))
    assert d.last > 0


@pytest.mark.parametrize(("name", "kind", "required", "opted_in", "exits"), [
    ("work", "local", False, False, True),
    ("default", "local", False, True, False),  # Chrome would ask to Allow again
    ("remote", "cloud", False, True, False),  # exit stops the paid browser and its logins
    ("rig", "cdp", False, False, False),  # provisioned: its first client may come 31 minutes later
    ("rig", "cdp", False, True, True), ("default", "cdp", False, True, True),  # only with PD_IDLE_EXIT set
    ("rig", "cdp", True, True, False), ("work", "local", True, False, False),  # an orchestrator requires it
])
def test_only_unused_named_local_daemons_idle_exit_by_default(monkeypatch, name, kind, required, opted_in, exits):
    monkeypatch.delenv("PD_IDLE_EXIT", raising=False)
    if opted_in:
        monkeypatch.setenv("PD_IDLE_EXIT", "1800")
    monkeypatch.setattr(daemon, "NAME", name)
    monkeypatch.setattr(daemon, "BROWSER_KIND", kind)
    monkeypatch.setattr(daemon, "log", lambda _m: None)
    d = _daemon()
    d.stop = asyncio.Event()
    _run(d, {"meta": "ping", "keep": required})
    d.last = time.time() - daemon.IDLE_EXIT - 1

    asyncio.run(d.sweep())

    assert d.stop.is_set() is exits


def test_a_daemon_started_under_require_existing_never_idle_exits(monkeypatch):
    monkeypatch.setenv("PD_REQUIRE_EXISTING_DAEMON", "1")
    assert daemon.Daemon().keep is True



def test_recent_activity_keeps_a_named_daemon(monkeypatch):
    monkeypatch.setattr(daemon, "NAME", "work")
    d = _daemon()
    d.stop = asyncio.Event()

    asyncio.run(d.sweep())

    assert not d.stop.is_set()


def test_daemon_exits_when_the_browser_connection_closes(monkeypatch):
    monkeypatch.setattr(daemon, "log", lambda _m: None)
    monkeypatch.setattr(daemon.ipc, "cleanup_endpoint", lambda _name: None)

    async def serve_forever(*_a):
        await asyncio.Event().wait()
    monkeypatch.setattr(daemon.ipc, "serve", serve_forever)

    async def go():
        d = _daemon()
        d.stop = asyncio.Event()
        d.cdp._message_handler_task = asyncio.create_task(asyncio.sleep(0.01))  # the websocket reader ends
        await asyncio.wait_for(daemon.serve(d), timeout=2)
    asyncio.run(go())


# --- owner state survives a daemon restart ---


# --- tabs: every script names the tab it drives ---

SESSION = "4aed3631-b114-4fa0-b29d-bce6a6c01a06"  # every Claude Code sub-agent reports its parent's session id


def req(tab=None, method="Input.insertText", owner=SESSION, **params):
    return {"owner": owner, "tab": tab, "method": method, "params": params or {"text": "x"}}


def meta(kind, tab=None, owner=SESSION, **fields):
    return {"owner": owner, "tab": tab, "meta": kind, **fields}


PERSON = ("person-tab", "https://mail.example/")


def _session_tabs(d, method="Input.insertText"):
    return [d.cdp.tab_of(s) for s in d.cdp.sent(method)]


def test_new_tab_opens_a_background_tab_and_names_it_by_handle():
    d = _daemon(PERSON)
    [r] = _run(d, meta("new_tab"))
    assert r == {"tab": "t1", "target_id": "tab-1"}
    [(method, params, _)] = [c for c in d.cdp.calls if c[0] == "Target.createTarget"]
    assert params == {"url": "about:blank", "background": True}
    assert d.tabs["t1"].held and d.tabs["t1"].created


def test_a_fresh_session_enables_nothing_a_page_could_notice():
    d = _daemon()
    _run(d, meta("new_tab"))
    enabled = sorted(m for m, _p, _s in d.cdp.calls if m.endswith(".enable") or m == "Target.setAutoAttach")
    assert enabled == ["Network.enable", "Page.enable", "Target.setAutoAttach"]  # never Runtime or DOM


def test_a_command_without_a_tab_is_no_tab_and_sends_nothing():
    d = _daemon(PERSON)
    [r] = _run(d, req())
    assert r["error"].startswith("no-tab:")
    assert d.cdp.calls == []


def test_sub_agents_sharing_one_session_id_never_share_a_tab():
    d = _daemon()
    a, b = _run(d, meta("new_tab"), meta("new_tab"))
    _run(d, req(a["tab"]), req(b["tab"]), req(a["tab"]))
    assert _session_tabs(d) == [a["target_id"], b["target_id"], a["target_id"]]


def test_concurrent_agents_each_drive_their_own_tab():
    d = _daemon()

    async def agent(i):
        h = (await d.handle(meta("new_tab")))["tab"]
        for _ in range(5):
            await d.handle(req(h, text=h))
        return h

    async def go():
        return await asyncio.gather(*(agent(i) for i in range(8)))
    handles = asyncio.run(go())
    assert sorted(handles) == sorted(f"t{i}" for i in range(1, 9))
    for method, params, sid in d.cdp.calls:
        if method == "Input.insertText":
            assert d.by_target[d.cdp.tab_of(sid)] == params["text"]  # every command landed on its own tab


def test_use_tab_takes_the_persons_tab_in_the_background():
    d = _daemon(PERSON)
    [tabs] = _run(d, meta("tabs"))
    [person] = tabs["tabs"]
    assert person == {"tab": "t1", "url": PERSON[1], "title": "person-tab"}  # not held yet
    [r] = _run(d, meta("use_tab", use="t1"))
    assert r["tab"] == "t1" and d.tabs["t1"].held
    assert d.cdp.sent("Target.activateTarget") == []
    _run(d, meta("use_tab", use="t1", activate=True))
    assert len(d.cdp.sent("Target.activateTarget")) == 1


def test_use_tab_accepts_a_raw_target_id_and_checks_the_url():
    d = _daemon(PERSON)
    [r] = _run(d, meta("use_tab", use="person-tab"))
    assert r["tab"] == "t1"
    [r] = _run(d, meta("use_tab", use="t1", url="https://other.example/"))
    assert r["error"].startswith("tab-changed:")


def test_unknown_tab_is_tab_unknown():
    d = _daemon()
    assert _run(d, req("t9"))[0]["error"].startswith("tab-unknown:")
    assert _run(d, meta("use_tab", use="t9"))[0]["error"].startswith("tab-unknown:")


def test_a_tab_the_person_closes_is_tab_closed_for_its_agent():
    d = _daemon()
    [r] = _run(d, meta("new_tab"))
    d._record_event("Target.targetDestroyed", {"targetId": "tab-1"})
    [r] = _run(d, req("t1"))
    assert r["error"].startswith("tab-closed: tab t1")


def test_a_crashed_tab_is_tab_crashed():
    d = _daemon()
    _run(d, meta("new_tab"))
    d._record_event("Target.targetCrashed", {"targetId": "tab-1"})
    assert _run(d, req("t1"))[0]["error"].startswith("tab-crashed:")


def test_an_explicit_owner_keeps_one_current_tab_across_calls():
    d = _daemon()
    _run(d, meta("new_tab", owner="me", owner_explicit=True))
    _run(d, {**req(owner="me"), "owner_explicit": True})
    assert _session_tabs(d) == ["tab-1"]
    # an implicit session id never gets that fallback, so sub-agents cannot collide through it
    assert _run(d, req())[0]["error"].startswith("no-tab:")


def test_release_closes_what_agents_opened_unless_marked_and_gives_back_the_rest():
    d = _daemon(PERSON)
    a, b = _run(d, meta("new_tab"), meta("new_tab"))
    _run(d, meta("use_tab", use="person-tab"), meta("mark_tab", tab=b["tab"], mark="deliverable"))
    [r] = _run(d, meta("release_tabs", tabs=["t1", "t2", "t3"]))
    assert r == {"released": {"t1": "closed", "t2": "released", "t3": "released"}}
    assert d.cdp.sent("Target.closeTarget") == [None] and a["target_id"] not in d.cdp.pages
    assert not d.tabs["t2"].held and b["target_id"] in d.cdp.pages and "person-tab" in d.cdp.pages


def test_release_never_closes_the_browsers_last_real_page():
    d = _daemon()
    _run(d, meta("new_tab"))
    assert _run(d, meta("release_tabs", tab="t1"))[0] == {"released": {"t1": "released"}}
    assert "tab-1" in d.cdp.pages


def test_mark_tab_rejects_unknown_marks():
    d = _daemon()
    _run(d, meta("new_tab"))
    assert "mark must be one of" in _run(d, meta("mark_tab", tab="t1", mark="pin"))[0]["error"]


def test_events_dialogs_and_child_sessions_belong_to_their_tab():
    d = _daemon()
    _run(d, meta("new_tab"), meta("new_tab"))
    s1, s2 = d.tabs["t1"].session, d.tabs["t2"].session
    d._record_event("Target.attachedToTarget", {"sessionId": "child", "targetInfo": {"targetId": "frame"}}, s1)
    d._record_event("Network.requestWillBeSent", {"requestId": "r"}, "child")
    d._record_event("Page.javascriptDialogOpening", {"type": "alert", "message": "hi"}, s2)
    [e1, e2] = _run(d, meta("drain_events", tab="t1"), meta("drain_events", tab="t2"))
    assert [e["method"] for e in e1["events"]] == ["Target.attachedToTarget", "Network.requestWillBeSent"]
    assert [e["method"] for e in e2["events"]] == ["Page.javascriptDialogOpening"]
    assert _run(d, meta("pending_dialog", tab="t2"))[0] == {"dialog": {"type": "alert", "message": "hi"}}
    assert _run(d, meta("pending_dialog", tab="t1"))[0] == {"dialog": None}


def test_downloads_reach_the_tab_they_came_from():
    d = _daemon()
    _run(d, meta("new_tab"))
    d._record_event("Browser.downloadWillBegin", {"frameId": "tab-1", "guid": "g", "url": "https://a.example/r.pdf"})
    d._record_event("Browser.downloadProgress", {"guid": "g", "state": "completed"})
    [r] = _run(d, meta("drain_events", tab="t1"))
    assert [e["method"] for e in r["events"]] == ["Browser.downloadWillBegin", "Browser.downloadProgress"]
    assert d.downloads == {}


def test_a_popup_an_agents_tab_opens_is_that_agents():
    d = _daemon()
    _run(d, meta("new_tab"))
    d._record_event("Target.targetCreated", {"targetInfo": {"targetId": "pop", "type": "page", "url": "https://p/", "openerId": "tab-1"}})
    assert d.tabs[d.by_target["pop"]].held and d.tabs[d.by_target["pop"]].created


def test_stale_session_reattaches_the_same_tab_once():
    d = _daemon()
    _run(d, meta("new_tab"))
    d.cdp.stale.add(d.tabs["t1"].session)
    [r] = _run(d, req("t1"))
    assert r == {"result": {}}
    attaches = [p["targetId"] for m, p, _s in d.cdp.calls if m == "Target.attachToTarget"]
    assert attaches == ["tab-1", "tab-1"]


def test_transient_errors_are_retried_only_for_read_only_calls():
    d = _daemon()
    _run(d, meta("new_tab"))
    d.cdp.fail["DOM.getBoxModel"] = RuntimeError("Could not find node with given id")
    assert _run(d, req("t1", "DOM.getBoxModel", backendNodeId=1))[0] == {"result": {}}
    d.cdp.fail["Input.dispatchMouseEvent"] = RuntimeError("Execution context was destroyed")
    assert "destroyed" in _run(d, req("t1", "Input.dispatchMouseEvent", type="mousePressed"))[0]["error"]
    d.cdp.fail["Runtime.evaluate"] = RuntimeError("Execution context was destroyed")
    assert _run(d, {**req("t1", "Runtime.evaluate", expression="1"), "retry": True})[0] == {"result": {}}


def test_js_runs_in_one_isolated_world_per_document():
    d = _daemon()
    _run(d, meta("new_tab"))
    evaluate = {**req("t1", "Runtime.evaluate", expression="document.title"), "world": "isolated"}
    _run(d, evaluate, evaluate)
    worlds = [p for m, p, _s in d.cdp.calls if m == "Page.createIsolatedWorld"]
    contexts = [p.get("contextId") for m, p, _s in d.cdp.calls if m == "Runtime.evaluate"]
    assert len(worlds) == 1 and worlds[0]["frameId"] == "tab-1"
    assert contexts[0] == contexts[1] is not None
    d._record_event("Page.frameNavigated", {"frame": {"id": "tab-1"}}, d.tabs["t1"].session)
    _run(d, evaluate)
    assert len([1 for m, _p, _s in d.cdp.calls if m == "Page.createIsolatedWorld"]) == 2


def test_a_lost_isolated_world_is_recreated_once():
    d = _daemon()
    _run(d, meta("new_tab"))
    evaluate = {**req("t1", "Runtime.evaluate", expression="1"), "world": "isolated"}
    _run(d, evaluate)
    d.cdp.fail["Runtime.evaluate"] = RuntimeError("Cannot find context with specified id")
    assert _run(d, evaluate)[0] == {"result": {}}


def test_a_tab_being_watched_for_network_idle_is_never_detached_by_the_sweep():
    d = _daemon()
    d.stop = asyncio.Event()
    _run(d, meta("new_tab"), meta("network", tab="t1", on=True, watch="w1", lease=30))
    d.tabs["t1"].seen = time.time() - daemon.TAB_IDLE - 1
    asyncio.run(d.sweep())
    assert d.tabs["t1"].session is not None
    _run(d, meta("network", tab="t1", on=False, watch="w1"))
    assert not d.tabs["t1"].watched()


def test_sweep_detaches_idle_tabs_but_keeps_their_handles():
    d = _daemon()
    d.stop = asyncio.Event()
    _run(d, meta("new_tab"))
    d.tabs["t1"].seen = time.time() - daemon.TAB_IDLE - 1
    asyncio.run(d.sweep())
    assert d.tabs["t1"].session is None and "tab-1" in d.cdp.pages
    assert _run(d, req("t1"))[0] == {"result": {}}  # re-attached on use


def test_sweep_closes_idle_opened_tabs_only_when_asked(monkeypatch):
    monkeypatch.setenv("PD_CLOSE_IDLE_TABS", "1")
    d = _daemon(PERSON)
    d.stop = asyncio.Event()
    _run(d, meta("new_tab"))
    d.tabs["t1"].seen = time.time() - daemon.TAB_IDLE - 1
    asyncio.run(d.sweep())
    assert "tab-1" not in d.cdp.pages


def test_handles_marks_and_owners_survive_a_daemon_restart():
    d = _daemon(PERSON)
    _run(d, meta("new_tab", owner="me", owner_explicit=True), meta("mark_tab", tab="t1", mark="handoff"))
    again = _daemon(PERSON, ("tab-1", "about:blank"))
    again.cdp.n = 10
    again._load({"person-tab", "tab-1"})
    assert again.tabs["t1"].mark == "handoff" and again.owner_tab == {"me": "t1"}
    assert _run(again, meta("new_tab"))[0]["tab"] == "t2"  # handles are never reused


@pytest.mark.parametrize("content", ["[]", '{"tabs": {"t1": null}}', '{"next": "x"}', "{not json"])
def test_a_damaged_state_file_never_keeps_the_daemon_from_starting(monkeypatch, content):
    monkeypatch.setattr(daemon, "log", lambda _m: None)
    daemon.STATE.write_text(content)
    d = _daemon(("t", "https://x.example/"))
    d._load({"t"})
    assert _run(d, meta("new_tab"))[0]["tab"].startswith("t")


def test_event_errors_never_reach_the_websocket_reader(monkeypatch):
    """An exception in the event tap would end the reader and with it the daemon."""
    logged = []
    monkeypatch.setattr(daemon, "log", logged.append)
    d = _daemon()
    _run(d, meta("new_tab"))
    monkeypatch.setattr(daemon, "STATE", daemon.STATE.parent / "missing-dir" / "tabs.json")
    d._record_event("Target.targetDestroyed", {"targetId": "tab-1"})
    d._record_event("Target.attachedToTarget", {}, d.tabs["t1"].session or "x")


def test_shutdown_closes_no_tabs():
    d = _daemon()
    d.stop = asyncio.Event()
    _run(d, meta("new_tab"))
    [r] = _run(d, {"meta": "shutdown"})
    assert r == {"ok": True} and d.stop.is_set()
    assert d.cdp.sent("Target.closeTarget") == []
    assert json.loads(daemon.STATE.read_text())["tabs"]["t1"]["target"] == "tab-1"


def test_ping_reports_protocol_and_active_tabs():
    d = _daemon()
    _run(d, meta("new_tab"))
    [r] = _run(d, {"meta": "ping"})
    assert r["protocol"] == daemon.ipc.PROTOCOL == 3 and r["active"] == 1


def test_an_iframe_is_reachable_only_from_its_tab():
    d = _daemon()
    _run(d, meta("new_tab"), meta("new_tab"))
    d.info["frame"] = {"targetId": "frame", "type": "iframe", "url": "https://ads/", "parentFrameId": "tab-1"}
    d.cdp.pages["frame"] = "https://ads/"
    attach = lambda tab: req(tab, "Target.attachToTarget", targetId="frame", flatten=True)
    assert _run(d, attach("t2"))[0]["error"].startswith("frame-not-yours:")
    [ok] = _run(d, attach("t1"))
    assert d.by_session[ok["result"]["sessionId"]] == "t1"


def test_an_unknown_request_opens_no_tab():
    d = _daemon()
    _run(d, meta("new_tab"))
    n = len(d.cdp.calls)
    assert "unknown request" in _run(d, meta("bogus", tab="t1"))[0]["error"]
    assert len(d.cdp.calls) == n


def test_browser_wide_calls_need_no_tab():
    d = _daemon()
    assert _run(d, req(None, "Browser.getVersion"))[0] == {"result": {}}
    assert [(m, s) for m, _p, s in d.cdp.calls] == [("Browser.getVersion", None)]


# --- review findings ---


def test_a_listed_handle_is_never_handed_out_again_after_a_restart():
    d = _daemon(PERSON)
    assert _run(d, meta("tabs"))[0]["tabs"][0]["tab"] == "t1"  # listed only: nothing held
    again = _daemon(PERSON)
    again.cdp.n = 10
    again._load({"person-tab"})
    assert _run(again, meta("new_tab"))[0]["tab"] == "t2"


def test_concurrent_js_on_a_fresh_document_shares_one_world():
    d = _daemon()
    _run(d, meta("new_tab"))
    evaluate = {**req("t1", "Runtime.evaluate", expression="1"), "world": "isolated"}

    async def go():
        return await asyncio.gather(*(d.handle(evaluate) for _ in range(5)))
    asyncio.run(go())
    assert len([1 for m, _p, _s in d.cdp.calls if m == "Page.createIsolatedWorld"]) == 1
    assert len({p["contextId"] for m, p, _s in d.cdp.calls if m == "Runtime.evaluate"}) == 1


def test_a_world_created_across_a_navigation_is_not_cached():
    d = _daemon()
    _run(d, meta("new_tab"))
    t = d.tabs["t1"]
    real = d.cdp.send_raw

    async def navigating(method, params=None, session_id=None):
        r = await real(method, params, session_id)
        if method == "Page.createIsolatedWorld":
            d._record_event("Page.frameNavigated", {"frame": {"id": "tab-1"}}, t.session)
        return r
    d.cdp.send_raw = navigating
    _run(d, {**req("t1", "Runtime.evaluate", expression="1"), "world": "isolated"})
    assert t.world is None


def test_js_in_an_iframe_session_gets_its_own_isolated_world():
    d = _daemon()
    [r] = _run(d, {**req(None, "Runtime.evaluate", expression="1"), "session_id": "frame-session", "world": "isolated", "frame": "f1"})
    [(m1, p1, _), (m2, p2, s2)] = d.cdp.calls
    assert (m1, p1["frameId"]) == ("Page.createIsolatedWorld", "f1")
    assert m2 == "Runtime.evaluate" and p2["contextId"] and s2 == "frame-session"


def test_a_dialog_is_forgotten_with_its_session():
    d = _daemon()
    _run(d, meta("new_tab"))
    t = d.tabs["t1"]
    d._record_event("Page.javascriptDialogOpening", {"type": "alert"}, t.session)
    asyncio.run(d._detach(t))
    assert _run(d, meta("pending_dialog", tab="t1"))[0] == {"dialog": None}


def test_a_killed_watchers_lease_runs_out():
    d = _daemon()
    _run(d, meta("new_tab"), meta("network", tab="t1", on=True, watch="dead", lease=1))
    d.tabs["t1"].network["dead"] = time.time() - 1
    assert not d.tabs["t1"].watched()


def test_release_accepts_a_target_id():
    d = _daemon(PERSON)
    _run(d, meta("use_tab", use="person-tab"))
    assert _run(d, meta("release_tabs", tabs=["person-tab"]))[0] == {"released": {"person-tab": "released"}}
    assert not d.tabs["t1"].held


def test_detached_child_sessions_are_forgotten():
    d = _daemon()
    _run(d, meta("new_tab"))
    s1 = d.tabs["t1"].session
    d._record_event("Target.attachedToTarget", {"sessionId": "child", "targetInfo": {"targetId": "f"}}, s1)
    d._record_event("Target.detachedFromTarget", {"sessionId": "child"}, s1)
    assert "child" not in d.by_session and d.by_session[s1] == "t1"
