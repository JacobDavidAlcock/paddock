"""Logins from .paddock/.env, saved workflows, recording, named tabs, scoped snapshots and annotated screenshots."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from paddock import logins

SECRET = "JBSWY3DPEHPK3PXP"
SEEN = {}

PAGES = {
    "/login": """<!doctype html><title>Sign in</title><form id=f onsubmit="return go(event)">
<div id=s1><label>Email <input id=email type=email autocomplete=username></label><button>Next</button></div>
<div id=s2 hidden><label>Password <input id=pw type=password></label><button>Sign in</button></div>
<div id=s3 hidden><label>Code <input id=code autocomplete=one-time-code></label><button>Verify</button></div></form><p id=out></p>
<script>let stage=1;function go(e){e.preventDefault();
if(stage===1){s1.hidden=true;s2.hidden=false;stage=2;return false}
if(stage===2){s2.hidden=true;s3.hidden=false;stage=3;return false}
fetch('/api/login?'+new URLSearchParams({email:email.value,pw:pw.value,code:code.value})).then(()=>out.textContent='Welcome');return false}</script>""",
    "/simple": """<!doctype html><title>Simple</title><form onsubmit="event.preventDefault();
fetch('/api/login?'+new URLSearchParams({email:u.value,pw:p.value})).then(()=>document.title='in')">
<input id=u name=username placeholder=Username><input id=p type=password placeholder=Password><button>Log in</button></form>""",
    "/expense": """<!doctype html><title>New expense</title><h1>New expense</h1>
<label>Amount <input id=amount></label><label>Description <input id=desc></label>
<label>Category <select id=cat><option>Food</option><option>Travel</option></select></label>
<button id=save onclick="fetch('/api/expense?'+new URLSearchParams({amount:amount.value,desc:desc.value,cat:cat.value})).then(()=>document.body.innerHTML='<h1>Saved</h1>')">Save expense</button>""",
    "/long": "<!doctype html><title>Long</title><div id=top><button>Top</button></div>" + "<p style='height:900px'>x</p>"
             + "<div id=bottom><button>Bottom</button><a href='/x'>Far link</a></div>",
}


def _site_hooks(site):
    """Record what the test pages send to /api/*."""
    orig = site.server.RequestHandlerClass.do_GET

    def do_GET(self):
        if self.path.startswith("/api/"):
            from urllib.parse import parse_qs, urlparse
            SEEN[urlparse(self.path).path] = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        return orig(self)
    site.server.RequestHandlerClass.do_GET = do_GET


def _repo(tmp_path, site, url_bind=True):
    (tmp_path / ".git").mkdir()
    env_file = tmp_path / ".paddock" / ".env"
    env_file.parent.mkdir()
    env_file.write_text(f"""# test logins
ACME_USERNAME=ada@example.com
ACME_PASSWORD="s3cret pass#word"
ACME_TOTP={SECRET}
{"ACME_URL=127.0.0.1" if url_bind else ""}
OTHER_PASSWORD=other-secret-value
OTHER_URL=example.org
""")
    return tmp_path


def test_logins_file_parsing_and_totp(tmp_path, browser):
    run, site = browser
    repo = _repo(tmp_path, site)
    f = logins.find_file(repo / "sub" if (repo / "sub").mkdir() is None else repo)
    assert f == repo / ".paddock" / ".env"
    assert logins.entry("acme", f)["password"] == "s3cret pass#word"  # quotes keep a '#'
    assert logins.totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", at=59, digits=8) == "94287082"  # RFC 6238, SHA-1 vector
    assert "other-secret-value" in logins.values(f) and "ada@example.com" not in logins.values(f)


def test_login_follows_a_three_step_form_and_never_shows_the_secret(tmp_path, browser):
    run, site = browser
    _site_hooks(site)
    repo = _repo(tmp_path, site)
    tab = run("print(new_tab('BASE/login')); wait_for_load()", cwd=repo).split()[-1]
    out = run("print(secrets()); print(login('acme')); print(js('document.getElementById(\"pw\").value'))", tab, cwd=repo)
    got = SEEN["/api/login"]
    assert got["email"] == "ada@example.com" and got["pw"] == "s3cret pass#word"
    assert got["code"] in {logins.totp(SECRET, at=time.time() + d) for d in (-30, 0, 30)}
    assert "s3cret pass#word" not in out and "•••" in out  # redacted even when the script prints it
    assert "'fields': ['password', 'totp', 'username'], 'site': '127.0.0.1'" in out
    journal = run("import json; print(json.dumps(journal(limit=200)))", tab, cwd=repo)
    assert "s3cret" not in journal and SECRET not in journal


def test_a_login_is_refused_on_another_site(tmp_path, browser):
    run, _ = browser
    repo = _repo(tmp_path, None)
    tab = run("print(new_tab('BASE/simple')); wait_for_load()", cwd=repo).split()[-1]
    bad = run("fill_secret(snapshot().split(']')[0][1:], 'other.password')", tab, check=False, cwd=repo)
    assert bad.returncode == 1 and "wrong-site" in bad.stderr and "Nothing was filled" in bad.stderr


def test_a_saved_workflow_replays_with_new_parameters(tmp_path, browser):
    run, site = browser
    _site_hooks(site)
    repo = _repo(tmp_path, site)
    tab = run("print(new_tab('BASE/expense')); wait_for_load()", cwd=repo).split()[-1]
    run("""
s = snapshot()
r = lambda w: next(l.split(']')[0][1:] for l in s.splitlines() if w in l)
fill(r('Amount'), '12.50'); fill(r('Description'), 'Taxi'); select(r('combobox'), 'Travel'); click(r('Save expense'))
""", tab, cwd=repo)
    saved = subprocess.run([sys.executable, "-m", "paddock.run", "save", tab, "expense"], env=run.env, cwd=repo,
                           capture_output=True, encoding="utf-8", timeout=60)
    assert saved.returncode == 0, saved.stderr
    text = (repo / ".paddock" / "workflows" / "expense.py").read_text()
    assert 'p = params(amount="12.50", description="Taxi")' in text and "step.select('combobox', 'Category Food Travel'" not in text
    assert "step.click('button', 'Save expense')" in text
    SEEN.clear()
    replay = subprocess.run([sys.executable, "-m", "paddock.run", "run", "expense", "amount=99", "description=Hotel"],
                            env=run.env, cwd=repo, capture_output=True, encoding="utf-8", timeout=120)
    assert replay.returncode == 0, replay.stderr
    assert SEEN["/api/expense"] == {"amount": "99", "desc": "Hotel", "cat": "Travel"}
    listed = subprocess.run([sys.executable, "-m", "paddock.run", "workflows"], env=run.env, cwd=repo,
                            capture_output=True, encoding="utf-8", timeout=60).stdout
    assert "expense" in listed and "amount='12.50'" in listed


def test_a_broken_step_stops_and_hands_the_tab_over(tmp_path, browser):
    run, site = browser
    repo = _repo(tmp_path, site)
    wf = repo / ".paddock" / "workflows"
    wf.mkdir(parents=True)
    (wf / "broken.py").write_text("from paddock.workflow import params, step\np = params()\n"
                                  "step.goto('BASE/expense')\nstep.click('button', 'No such button')\n".replace("BASE", site.base))
    out = subprocess.run([sys.executable, "-m", "paddock.run", "run", "broken"], env=run.env, cwd=repo,
                         capture_output=True, encoding="utf-8", timeout=120)
    assert out.returncode == 1 and "workflow-step-failed: broken step 2" in out.stderr and "paddock save" in out.stderr
    assert "✓  1  go to" in out.stdout


def test_recording_the_persons_steps(tmp_path, browser):
    run, site = browser
    _site_hooks(site)
    repo = _repo(tmp_path, site)
    rec = subprocess.Popen([sys.executable, "-m", "paddock.run", "record", "byhand", site.base + "/expense"], env=run.env,
                           cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
    line = ""
    while "recording in tab" not in line:
        line = rec.stdout.readline()
    tab = line.split("recording in tab ")[1].split(":")[0]
    time.sleep(1.0)
    # The "person": real mouse and keyboard events, as Chrome would send for a hand on the mouse.
    run("""
def at(sel):
    b = js(f"(()=>{{const r=document.querySelector('{sel}').getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]}})()")
    click_at_xy(*b)
at('#amount'); type_text('7'); at('#desc'); type_text('Lunch'); at('#amount'); wait(0.3)
js("document.getElementById('cat').value='Travel'; document.getElementById('cat').dispatchEvent(new Event('change', {bubbles: true}))")
wait(0.5); at('#save'); wait(1.0)
""", tab, cwd=repo)
    time.sleep(1.0)
    out, err = rec.communicate("\n", timeout=30)
    assert rec.returncode == 0, err
    text = (repo / ".paddock" / "workflows" / "byhand.py").read_text()
    assert 'amount="7"' in text and 'description="Lunch"' in text and "step.click('button', 'Save expense')" in text
    SEEN.clear()
    replay = subprocess.run([sys.executable, "-m", "paddock.run", "run", "byhand", "amount=8"], env=run.env, cwd=repo,
                            capture_output=True, encoding="utf-8", timeout=120)
    assert replay.returncode == 0, replay.stderr + replay.stdout
    assert SEEN["/api/expense"]["amount"] == "8" and SEEN["/api/expense"]["desc"] == "Lunch"


def test_named_tabs_scoped_snapshots_and_annotated_screenshots(tmp_path, browser):
    run, _ = browser
    first = run("print(new_tab('BASE/long', name='reading')); wait_for_load()").split()[1]
    again = run("print(new_tab('BASE/long', name='reading'))")
    assert f"tab {first} (reading, already open)" in again
    assert run("print(page_info()['title'])", "@reading").strip() == "Long"
    scoped = run("print(snapshot(within='#bottom'))", "@reading")
    assert "Bottom" in scoped and "Top" not in scoped
    on_screen = run("print(snapshot(viewport=True))", "@reading")
    assert "Top" in on_screen and "Far link" not in on_screen
    # In headless Chrome a background tab's screenshot can stall once another tab was brought to the front (the
    # recording test does); this test is about the annotation, so it brings its own tab forward first.
    shot = run(f"activate_tab(); print(capture_screenshot({str(tmp_path / 'a.png')!r}, annotate=True))", "@reading").strip().splitlines()[-1]
    from PIL import Image
    img = Image.open(shot).convert("RGB")
    assert any(img.getpixel((x, y)) == (236, 72, 153) for x in range(0, img.width, 2) for y in range(0, 120, 2))


def test_a_refused_password_is_never_submitted_twice(tmp_path, browser):
    run, site = browser
    hits = []
    site.pages["/badlogin"] = """<!doctype html><title>Bad</title><form onsubmit="event.preventDefault();
fetch('/api/attempt').then(()=>{p.value='';err.textContent='Wrong password'})"><input id=u autocomplete=username>
<input id=p type=password><button>Sign in</button></form><p id=err></p>"""
    _site_hooks(site)
    repo = _repo(tmp_path, site)
    tab = run("print(new_tab('BASE/badlogin')); wait_for_load()", cwd=repo).split()[-1]
    SEEN.clear()
    out = run("login('acme')", tab, check=False, cwd=repo)
    assert out.returncode == 1 and "login-refused" in out.stderr and "s3cret" not in out.stderr


def test_a_secret_is_never_filled_into_a_frame_from_another_site(tmp_path, browser):
    run, site = browser
    inner = site.base.replace("127.0.0.1", "localhost") + "/simple"
    site.pages["/framed"] = f"<!doctype html><title>Framed</title><iframe src='{inner}' style='width:600px;height:200px'></iframe>"
    repo = _repo(tmp_path, site)  # ACME_URL=127.0.0.1: the top page's site, not the frame's
    tab = run("print(new_tab('BASE/framed')); wait_for_load(); wait(0.8)", cwd=repo).split()[-1]
    out = run("s = snapshot(); r = next(l.split(']')[0][1:] for l in s.splitlines() if l.startswith('[f1:') and 'Password' in l)\n"
              "fill_secret(r, 'acme.password')", tab, check=False, cwd=repo)
    assert out.returncode == 1 and "wrong-site" in out.stderr and "localhost" in out.stderr
