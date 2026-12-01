"""snapshot() and refs on a real page, and what the page can (not) see of the harness."""
import json

# Detects an automation client the way bot-detection scripts do: with Runtime enabled, CDP serializes
# console arguments and so reads the `stack` getter. A plain browser never calls it.
DETECT = """<script>
window.cdpSeen = false;
setInterval(() => { const e = new Error(); Object.defineProperty(e, "stack", {get() { window.cdpSeen = true; return ""; }});
  console.debug(e); }, 50);
window.titleChanges = 0;
new MutationObserver(() => window.titleChanges++).observe(document.querySelector("title"), {childList: true, characterData: true, subtree: true});
</script>"""

FORM = """<!doctype html><html><head><title>Form</title></head><body>
<h1>Sign in</h1>
<label for="email">Email</label><input id="email" type="email">
<input id="pw" type="password" placeholder="Password" value="hunter2">
<label><input id="keep" type="checkbox"> Keep me signed in</label>
<select id="country"><option>UK</option><option value="us">United States</option></select>
<button id="go" onclick="document.getElementById('out').textContent = document.getElementById('email').value">Sign in</button>
<a href="/other">Forgot password?</a>
<div style="display:none"><button>Hidden</button></div>
<div id="host"></div>
<div id="out"></div>
<script>
const root = document.getElementById("host").attachShadow({mode: "open"});
root.innerHTML = '<button onclick="document.getElementById(\\'out\\').textContent=\\'shadow\\'">Shadow button</button>';
</script>
""" + DETECT + "</body></html>"

# More controls than a snapshot lists, then a modal: the modal is all a snapshot shows while it is open.
MODAL = ("<!doctype html><title>Modal</title>" + "".join(f"<button>Item {i}</button>" for i in range(400))
         + '<dialog id="ask"><h2>Delete?</h2><button>Confirm</button></dialog>'
         + '<div id="sheet" role="dialog" aria-modal="true" hidden><button>Apply</button></div>'
         + '<script>document.getElementById("ask").showModal()</script>')

PAGES = {"/form": FORM, "/other": "<!doctype html><title>Other</title><h1>Other page</h1>", "/modal": MODAL}


def _ref(snap, needle):
    return next(line.split("]")[0][1:] for line in snap.splitlines() if needle in line)


def test_snapshot_lists_interactive_elements_compactly(browser):
    run, _ = browser
    tab = run("print(new_tab('BASE/form')); wait_for_load()").split()[-1]
    snap = run("print(snapshot())", tab)
    lines = snap.strip().splitlines()
    assert lines[0] == 'h1 "Sign in"'
    assert any(l.endswith('textbox "Email"') for l in lines)
    assert any('textbox "Password" = "•••"' in l for l in lines)  # never the password itself
    assert any('checkbox "Keep me signed in"' in l for l in lines)
    assert any('combobox "UK' in l and '= "UK"' in l for l in lines)
    assert any('button "Shadow button"' in l for l in lines)  # open shadow roots are included
    assert not any("Hidden" in l for l in lines)
    assert len(snap) < 600, snap  # compact: the whole form in a few hundred characters


def test_refs_click_fill_select_and_act_then_observe(browser):
    run, _ = browser
    tab = run("print(new_tab('BASE/form')); wait_for_load()").split()[-1]
    snap = run("print(snapshot())", tab)
    email, go, country, keep = (_ref(snap, n) for n in ('textbox "Email"', 'button "Sign in"', "combobox", "checkbox"))
    out = run.json(f"""
import json
kept = fill({email!r}, "me@example.com")
seen = click({go!r})  # waits until clickable, clicks, returns what changed
chosen = select({country!r}, "United States")
seen2 = click({keep!r})
print(json.dumps({{"kept": kept, "out": js("document.getElementById('out').textContent"), "chosen": chosen,
                  "country": js("document.getElementById('country').value"), "keep": js("document.getElementById('keep').checked"),
                  "seen": seen, "seen2": seen2}}))
""", tab)
    assert (out["kept"], out["out"], out["chosen"], out["country"], out["keep"]) == \
        ("me@example.com", "me@example.com", "United States", "us", True)
    assert f'+ [{email}] textbox "Email" = "me@example.com"' in out["seen"]
    assert f"+ [{keep}] checkbox" in out["seen2"] and "(checked)" in out["seen2"]


def test_a_ref_from_an_old_page_is_ref_stale(browser):
    run, _ = browser
    tab = run("print(new_tab('BASE/form')); wait_for_load()").split()[-1]
    ref = _ref(run("print(snapshot())", tab), 'link "Forgot')
    run(f"click({ref!r}); wait_for_load()", tab)
    out = run(f"click({ref!r})", tab, check=False)
    assert out.returncode == 1 and "ref-stale" in out.stderr


def test_a_ref_whose_element_the_page_re_rendered_finds_its_replacement(browser):
    """Same document, element replaced by an identical one (a framework re-render): act on the new one, and say so."""
    run, _ = browser
    tab = run("print(new_tab('BASE/form')); wait_for_load()").split()[-1]
    email = _ref(run("print(snapshot())", tab), 'textbox "Email"')
    run("js(\"const e = document.querySelector('input[type=email]'); e.replaceWith(e.cloneNode(true))\", world='page')", tab)
    out = run(f"fill({email!r}, 'me@example.com'); print(js(\"document.querySelector('input[type=email]').value\"))",
              tab, check=False)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "me@example.com" and "was replaced by the page" in out.stderr


def test_an_open_modal_is_the_whole_snapshot(browser):
    run, _ = browser
    tab = run("print(new_tab('BASE/modal')); wait_for_load()").split()[-1]
    native = run("print(snapshot())", tab).strip().splitlines()
    sheet = run("js(\"document.getElementById('ask').close(); document.getElementById('sheet').hidden = false\", world='page'); "
                "print(snapshot())", tab).strip().splitlines()
    page = run("js(\"document.getElementById('sheet').hidden = true\", world='page'); print(snapshot())", tab)
    assert native[0] == 'h2 "Delete?"' and native[1].endswith('button "Confirm"') and len(native) == 2
    assert len(sheet) == 1 and sheet[0].endswith('button "Apply"')
    assert 'button "Item 0"' in page and "more: snapshot(limit=600)" in page  # closed: the page again


def test_the_page_sees_no_harness(browser):
    run, _ = browser
    tab = run("print(new_tab('BASE/form')); wait_for_load()").split()[-1]
    snap = run("print(snapshot()); print(page_info())", tab)
    email = _ref(snap, 'textbox "Email"')
    run(f"fill({email!r}, 'x'); js('window.mine = 1'); wait(0.3)", tab)
    seen = run.json("""
import json
print(json.dumps({"cdp": js("window.cdpSeen", world="page"), "titles": js("window.titleChanges", world="page"),
                  "title": js("document.title", world="page"), "leak": js("typeof window.__pd + typeof window.mine", world="page")}))
""", tab)
    assert seen == {"cdp": False, "titles": 0, "title": "Form", "leak": "undefinedundefined"}


def test_requests_carry_only_the_browsers_own_headers(browser):
    run, site = browser
    tab = run("print(new_tab('BASE/form?h=1')); wait_for_load()").split()[-1]
    headers = next(h for p, h in site.requests if p == "/form?h=1")
    assert not [k for k in headers if k.lower().startswith(("x-", "paddock", "browser-use"))], headers
    assert "HeadlessChrome" in headers["User-Agent"] or "Chrome" in headers["User-Agent"]


PAGES["/outer"] = "<!doctype html><title>Outer</title><iframe src='INNER'></iframe>"
PAGES["/inner"] = "<!doctype html><title>Inner</title><p id=t>inside</p>"


def test_js_in_a_cross_site_iframe_stays_out_of_its_page(browser):
    run, site = browser
    inner = site.base.replace("127.0.0.1", "localhost") + "/inner"
    site.pages["/outer"] = PAGES["/outer"].replace("INNER", inner)
    tab = run("print(new_tab('BASE/outer')); wait_for_load(); wait(0.5)").split()[-1]
    out = run.json("""
import json
f = iframe_target("/inner")
text = js("document.getElementById('t').textContent", target_id=f)
js("window.mine = 1", target_id=f)
print(json.dumps({"text": text, "leak": js("typeof window.mine", target_id=f, world="page")}))
""", tab)
    assert out == {"text": "inside", "leak": "undefined"}
