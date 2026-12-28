"""read(), responses(), iframes in snapshot, approvals and isolated contexts on a real page."""
import json
import threading
import time

PAGES = {
    "/form": """<!doctype html><title>Form</title>
<label for="email">Email</label><input id="email" type="email">
<button id="go" onclick="document.getElementById('out').textContent = document.getElementById('email').value">Sign in</button>
<div id="out"></div>""",
    "/article": """<!doctype html><title>Article</title><nav><a href="/">Home</a></nav><main>
<h1>Release notes</h1><p>Paddock <b>0.2</b> adds <a href="/read">read()</a>.</p>
<ul><li>Faster</li><li>Safer<ul><li>Approvals</li></ul></li></ul>
<table><tr><th>Agents</th><th>Errors</th></tr><tr><td>8</td><td>0</td></tr></table>
<pre>paddock t3</pre></main><footer>(c) me</footer>
<script>fetch("/api/data.json")</script>""",
    "/api/data.json": '{"orders": [1, 2, 3]}',
    "/samesite": "<!doctype html><title>Same</title><iframe src='/form' style='width:600px;height:300px'></iframe>",
    "/shop": """<!doctype html><title>Shop</title><form onsubmit="event.preventDefault(); document.title = 'paid'">
<input autocomplete="cc-number" aria-label="Card"><button>Place order</button></form>""",
}


def _ref(snap, needle, prefix="["):
    return next(line.split("]")[0][1:] for line in snap.splitlines() if line.startswith(prefix) and needle in line)


def _tab(run, path, extra=""):
    return run(f"print(new_tab('BASE{path}')); wait_for_load(){extra}").split()[-1]


def test_read_returns_the_main_content_as_markdown(browser):
    run, _ = browser
    tab = _tab(run, "/article")
    md = run("print(read())", tab)
    assert "# Release notes" in md and "Paddock 0.2 adds [read()](" in md
    assert "- Faster" in md and "  - Approvals" in md and "| Agents | Errors |" in md and "```\npaddock t3\n```" in md
    assert "Home" not in md and "(c) me" not in md  # navigation and footer are left out
    assert run.json("import json; print(json.dumps(table(0)))", tab) == [["Agents", "Errors"], ["8", "0"]]


def test_responses_give_the_json_the_page_fetched(browser):
    run, _ = browser
    tab = _tab(run, "/article", "; wait_for_network_idle()")
    hits = run.json("import json; print(json.dumps(responses('/api/')))", tab)
    assert hits[0]["url"].endswith("/api/data.json") and hits[0]["status"] == 200


def test_same_site_iframes_are_part_of_the_snapshot(browser):
    run, _ = browser
    tab = _tab(run, "/samesite", "; wait(0.3)")
    snap = run("print(snapshot())", tab)
    email, go = _ref(snap, 'textbox "Email"'), _ref(snap, 'button "Sign in"')
    out = run(f"fill({email!r}, 'framed'); click({go!r}, observe=False)\n"
              "print(js(\"document.querySelector('iframe').contentDocument.getElementById('out').textContent\"))", tab)
    assert out.strip().endswith("framed")


def test_a_cross_site_iframe_gets_frame_refs_that_work(browser):
    run, site = browser
    inner = site.base.replace("127.0.0.1", "localhost") + "/form"
    site.pages["/outer"] = f"<!doctype html><title>Outer</title><p>top</p><iframe src='{inner}' style='width:600px;height:300px'></iframe>"
    tab = _tab(run, "/outer", "; wait(0.8)")
    snap = run("print(snapshot())", tab)
    assert "frame f1 localhost" in snap, snap
    email, go = _ref(snap, 'textbox "Email"', "[f1:"), _ref(snap, 'button "Sign in"', "[f1:")
    out = run(f"""
fill({email!r}, "cross")
click({go!r}, observe=False)
print(js("document.getElementById('out').textContent", target_id=iframe_target("/form")))
""", tab)
    assert out.strip().endswith("cross")


def test_a_payment_click_waits_for_the_persons_approval(browser):
    run, _ = browser
    tab = _tab(run, "/shop")
    order = _ref(run("print(snapshot())", tab), 'button "Place order"')
    res = {}
    worker = threading.Thread(target=lambda: res.update(out=run(f"click({order!r}, observe=False); wait(0.3); print(page_info()['title'])", tab)))
    worker.start()
    time.sleep(2)
    pending = run.json("import json; print(json.dumps([t for t in list_tabs() if t.get('ask')]))")
    assert pending and pending[0]["ask"]["kind"] == "approve" and "Place order" in pending[0]["ask"]["message"]
    assert run.json(f"import json; print(json.dumps(js('document.title')))", tab) == "Shop"  # not clicked yet
    approve = f"from paddock.helpers import _send; _send({{'meta': 'answer', 'tab': {tab!r}, 'answer': 'approve', 'person': True%s}})"
    assert "approve-in-person" in run(approve % "", check=False).stderr  # as `paddock answer` sends it: an agent could too
    run(approve % ", 'via': 'dashboard'")
    worker.join(30)
    assert res["out"].strip().endswith("paid")
    assert "the person approved clicking 'Place order" in res["out"]  # said in the result: the agent never has to guess


def test_a_denied_payment_is_not_clicked(browser):
    run, _ = browser
    tab = _tab(run, "/shop")
    order = _ref(run("print(snapshot())", tab), 'button "Place order"')
    res = {}
    worker = threading.Thread(target=lambda: res.update(out=run(f"click({order!r}, observe=False)", tab, check=False)))
    worker.start()
    time.sleep(2)
    run(f"from paddock.helpers import _send; _send({{'meta': 'answer', 'tab': {tab!r}, 'answer': 'deny', 'note': 'not now', 'person': True}})")
    worker.join(30)
    assert res["out"].returncode == 1 and "denied-by-person" in res["out"].stderr and "not now" in res["out"].stderr
    assert run.json("import json; print(json.dumps(js('document.title')))", tab) == "Shop"


def test_a_fresh_context_has_none_of_the_profiles_cookies(browser):
    run, _ = browser
    tab = _tab(run, "/form", "; js('document.cookie = \"who=me; path=/\"')")
    fresh = run("print(new_tab('BASE/form', context='fresh')); wait_for_load()").split()[-1]
    assert run("print(js('document.cookie'))", tab).strip() == "who=me"
    assert run("print(repr(js('document.cookie')))", fresh).strip() == "''"


def test_the_journal_records_what_agents_did(browser):
    run, _ = browser
    tab = _tab(run, "/form")
    run(f"fill({_ref(run('print(snapshot())', tab), 'textbox')!r}, 'secret-value')", tab)
    entries = run.json("import json; print(json.dumps(journal()))", tab)
    assert any(e["do"] == "Page.navigate" for e in entries)
    assert "secret-value" not in json.dumps(entries)
