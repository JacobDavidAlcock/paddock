"""Replays, developer tools and the Chrome extension, against a real browser."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from conftest import Site, chrome_binary, devtools_endpoint  # noqa: E402

PAGES = {
    "/app": """<!doctype html><title>App</title><h1>Counter</h1><button id=b onclick="n.textContent=+n.textContent+1;
console.log('clicked', n.textContent)">Add</button><span id=n>0</span><input type=password id=pw>
<script>fetch('/api/data.json'); fetch('/missing.json'); setTimeout(() => { throw new Error('late boom') }, 50)</script>""",
    "/api/data.json": '{"ok": true}',
}


def test_agent_tabs_are_replayable_and_the_page_never_sees_the_recorder(browser, tmp_path):
    run, _ = browser
    tab = run("print(new_tab('BASE/app')); wait_for_load()").split()[-1]
    run("r = lambda w: next(l.split(']')[0][1:] for l in snapshot().splitlines() if w in l)\nclick(r('button'), observe=False); fill(r('textbox'), 'hunter2')", tab)
    time.sleep(4)  # the daemon collects every 1.5 s
    run("click(next(l.split(']')[0][1:] for l in snapshot().splitlines() if 'button' in l), observe=False)", tab)
    time.sleep(3)
    out = subprocess.run([sys.executable, "-m", "paddock.run", "replay", tab, "-o", str(tmp_path / "r.html")], env=run.env,
                         capture_output=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    page = (tmp_path / "r.html").read_text()
    events = json.loads(page.split("const events = ")[1].split(";\nnew rrwebPlayer")[0].replace("<\\/", "</"))
    assert events[0]["type"] == 4 and any(e["type"] == 2 for e in events) and len(events) > 3
    assert "hunter2" not in page  # password inputs are masked
    seen = run("print(js('typeof window.rrwebRecord + typeof window.__pdrr', world='page'))", tab).strip()
    assert seen == "undefinedundefined"


def test_developer_tools(browser, tmp_path):
    run, _ = browser
    tab = run("print(new_tab('BASE/app')); wait_for_load(); wait_for_network_idle()").split()[-1]
    log = run.json("import json; print(json.dumps(network_log()))", tab)
    by_url = {r["url"].rsplit("/", 1)[-1]: r for r in log}
    assert by_url["app"]["status"] == 200 and by_url["data.json"]["status"] == 200 and by_url["missing.json"]["status"] == 404
    failed = run.json("import json; print(json.dumps(network_log(failed=True)))", tab)
    assert [r["url"].rsplit("/", 1)[-1] for r in failed] == ["missing.json"]
    p = run.json("import json; print(json.dumps(perf()))", tab)
    assert p["ttfb_ms"] is not None and p["load_ms"] > 0 and p["dom_nodes"] > 5 and p["requests"] >= 2
    trace = run(f"print(perf_trace({str(tmp_path / 't.json')!r}, seconds=1))", tab).strip()
    assert "traceEvents" in Path(trace).read_text()[:2000] or json.loads(Path(trace).read_text())
    run("console_log(start=True); goto_url('BASE/app'); wait_for_load(); wait(0.3); "
        "click(next(l.split(']')[0][1:] for l in snapshot().splitlines() if 'button' in l), observe=False); wait(0.3)", tab)
    msgs = run.json("import json; print(json.dumps(console_log(stop=True)))", tab)
    texts = [m["text"] for m in msgs]
    assert "clicked 1" in texts and any("late boom" in t for t in texts)


@pytest.fixture
def chrome_with_extension(tmp_path):
    """A Chrome with the Paddock extension loaded and its native host installed by `paddock setup extension`."""
    if sys.platform == "win32":
        pytest.skip("Windows finds native hosts in the registry, not the profile: this would write the real HKCU")
    home = tmp_path / "home"
    profile = tmp_path / "profile"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PD_", "CLAUDE_CODE"))}
    env.update({"PD_HOME": str(home), "PD_NAME": f"ext{uuid.uuid4().hex[:6]}", "PD_NOTIFY": "0"})
    setup = subprocess.run([sys.executable, "-m", "paddock.run", "setup", "extension", "--browser-dir", str(profile)],
                           env=env, capture_output=True, encoding="utf-8", timeout=60)
    assert setup.returncode == 0, setup.stderr
    ext = home / "extension"
    # Branded Chrome 137+ ignores --load-extension; Chrome for Testing or Chromium still load it.
    binary = os.environ.get("PD_TEST_EXTENSION_CHROME") or chrome_binary()
    chrome = subprocess.Popen([binary, "--headless=new", f"--user-data-dir={profile}", "--remote-debugging-port=0",
                               "--no-first-run", f"--load-extension={ext}", f"--disable-extensions-except={ext}", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    port, path = devtools_endpoint(profile)
    env["PD_CDP_WS"] = f"ws://127.0.0.1:{port}{path}"
    site = Site(PAGES)
    yield env, site, setup.stdout
    subprocess.run([sys.executable, "-c", "from paddock import zygote; zygote.stop(); from paddock.admin import restart_daemon; restart_daemon()"], env=env, timeout=30)
    chrome.kill()
    site.server.shutdown()


def test_the_extension_groups_agent_tabs_and_shows_questions(chrome_with_extension):
    env, site, setup_out = chrome_with_extension
    assert "Load unpacked" in setup_out
    run = lambda code, *a: subprocess.run([sys.executable, "-m", "paddock.run", *a], input=code.replace("BASE", site.base),
                                          env=env, capture_output=True, encoding="utf-8", timeout=60)
    tab = run("print(new_tab('BASE/app')); wait_for_load(); name_session('shopper')").stdout.split()[1]
    loaded = run("print(any('ljccgmapcdldiehdgcjgdknkcipffafa' in t['url'] for t in cdp('Target.getTargets')['targetInfos']))", tab)
    if loaded.stdout.strip() != "True":
        pytest.skip("this Chrome ignores --load-extension (branded Chrome 137+): set PD_TEST_EXTENSION_CHROME to "
                    "Chrome for Testing or Chromium")
    run("ask_human('Approve the basket?', timeout=1, activate=False)", tab)
    worker = """
import json, time
sw = next(t for t in cdp('Target.getTargets')['targetInfos'] if t['type'] == 'service_worker' and 'ljccgmapcdldiehdgcjgdknkcipffafa' in t['url'])
sid = cdp('Target.attachToTarget', targetId=sw['targetId'], flatten=True)['sessionId']
deadline = time.time() + 20
while True:
    r = cdp('Runtime.evaluate', session_id=sid, awaitPromise=True, returnByValue=True, expression='''
      Promise.all([chrome.tabGroups.query({}), chrome.action.getBadgeText({}), chrome.storage.session.get("state")]).then(([g, b, s]) => ({groups: g.map(x => [x.title, x.color]), badge: b, state: s.state}))''')
    v = r['result']['value']
    if any(g[0] == '✋ shopper' for g in v['groups']) and v['badge'] == '1' or time.time() > deadline:
        break
    time.sleep(0.5)
print(json.dumps(v))
"""
    out = run(worker, tab)
    assert out.returncode == 0, out.stderr
    state = json.loads(out.stdout.strip().splitlines()[-1])
    assert state["groups"] and state["groups"][0][0] == "✋ shopper" and state["badge"] == "1", state


def test_a_note_written_in_the_extension_reaches_an_agent(chrome_with_extension):
    env, site, _ = chrome_with_extension
    run = lambda code, *a: subprocess.run([sys.executable, "-m", "paddock.run", *a], input=code.replace("BASE", site.base),
                                          env=env, capture_output=True, encoding="utf-8", timeout=90)
    tab = run("print(new_tab('BASE/app')); wait_for_load(); cdp('Page.bringToFront')").stdout.split()[1]
    if run("print(any('ljccgmapcdldiehdgcjgdknkcipffafa' in t['url'] for t in cdp('Target.getTargets')['targetInfos']))", tab).stdout.strip() != "True":
        pytest.skip("this Chrome ignores --load-extension (branded Chrome 137+): set PD_TEST_EXTENSION_CHROME")
    out = run("""
import json, time
from paddock.helpers import _send
def attach(part):
    end = time.time() + 15
    while time.time() < end:
        for t in cdp('Target.getTargets')['targetInfos']:
            if 'ljccgmapcdldiehdgcjgdknkcipffafa' in t['url'] and part in t['url']:
                return cdp('Target.attachToTarget', targetId=t['targetId'], flatten=True)['sessionId']
        time.sleep(0.2)
    raise SystemExit('no ' + part)
def ev(sid, e):
    return cdp('Runtime.evaluate', session_id=sid, awaitPromise=True, returnByValue=True, expression=e)['result'].get('value')
sw = attach('background.js')
end = time.time() + 15
while not ev(sw, 'chrome.storage.session.get("state").then(s => !!(s.state && s.state.connected))') and time.time() < end:
    time.sleep(0.3)
res = {'key': ev(sw, 'chrome.commands.getAll().then(a => a.find(c => c.name === "annotate").shortcut)')}
x, y = js("(()=>{const r=document.getElementById('b').getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()")
ev(sw, 'annotate()')
time.sleep(1)
res['badge'] = ev(sw, 'chrome.action.getBadgeText({})')
for kind in ('mouseMoved', 'mousePressed', 'mouseReleased'):
    _send({'method': 'Input.dispatchMouseEvent', 'person': True, 'params': {'type': kind, 'x': x, 'y': y, 'button': 'none' if kind == 'mouseMoved' else 'left', 'clickCount': 1}})
box = attach('note.html')
time.sleep(0.5)
res['shot'] = ev(box, 'document.getElementById("shot").naturalWidth > 0')
res['what'] = ev(box, 'document.getElementById("what").textContent')
ev(box, 'document.getElementById("text").value = "Make it green"; document.getElementById("send").click()')
res['notes'] = annotations(wait=10)
res['count'] = js("document.getElementById('n').textContent")
time.sleep(0.5)
res['said'] = ev(box, 'document.getElementById("done").innerText')
time.sleep(3)
res['open'] = any('note.html' in t['url'] for t in cdp('Target.getTargets')['targetInfos'])
res['after'] = ev(sw, 'chrome.action.getBadgeText({})')
# Esc does not throw typed text away at once; a note nobody collects is listed, and the person can take it back.
ev(sw, 'pressed = 0; annotate()'); time.sleep(1)
for kind in ('mousePressed', 'mouseReleased'):
    _send({'method': 'Input.dispatchMouseEvent', 'person': True, 'params': {'type': kind, 'x': x, 'y': y, 'button': 'left', 'clickCount': 1}})
box = attach('note.html'); time.sleep(0.5)
ev(box, 'document.getElementById("text").value = "Second"; document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape"}))')
time.sleep(0.5)
res['esc'] = ev(box, 'document.getElementById("say").textContent')
ev(box, 'document.getElementById("send").click()'); time.sleep(4)
unread = lambda: ev(sw, 'chrome.storage.session.get("state").then(s => s.state.notes.map(n => n.note))')
res['unread'] = unread()
ev(sw, 'chrome.storage.session.get("state").then(s => port.postMessage({cmd: "note", id: s.state.notes[0].id, delete: true}))'); time.sleep(1)
res['deleted'] = [unread(), annotations()]
# Holding the shortcut down repeats it: one pick on a page, one message where there is nothing to annotate.
boxes = lambda: sum('note.html' in t['url'] for t in cdp('Target.getTargets')['targetInfos'])
hold = 'new Promise(async done => { for (let i = 0; i < 20; i++) { onCommand("annotate"); await new Promise(r => setTimeout(r, 60)) } done() })'
ev(sw, hold); time.sleep(0.5)
res['held'] = [ev(sw, 'picking'), boxes()]
ev(sw, 'port.postMessage({cmd: "annotate", target})'); time.sleep(1.5)
res['cancelled'] = [ev(sw, 'picking'), boxes()]
cdp('Target.activateTarget', targetId=next(t['targetId'] for t in cdp('Target.getTargets')['targetInfos'] if t['url'] == 'about:blank' and t['type'] == 'page'))
time.sleep(0.5); ev(sw, hold); time.sleep(1)
res['nowhere'] = [ev(sw, 'picking'), boxes(), ev(attach('note.html'), 'document.getElementById("what").textContent')]
print(json.dumps(res))
""", tab)
    assert out.returncode == 0, out.stderr
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert res["key"] in ("Alt+A", "⌥A") and res["badge"] == "pick" and res["what"] == "<button> Add" and res["shot"], res
    assert [(n["note"], n["element"]["selector"]) for n in res["notes"]] == [("Make it green", "#b")]
    assert res["said"].split("\n")[0] == "Note sent" and res["esc"].startswith("Press Esc again"), res
    assert res["unread"] == ["Second"] and res["deleted"] == [[], []], res
    assert res["held"] == [True, 0] and res["cancelled"] == [False, 0], res
    assert res["nowhere"] == [False, 1, "Paddock can't annotate this page. Open a website and try again."], res
    assert res["count"] == "0" and not res["open"] and res["after"] == "", res  # not clicked; the note window closed itself
