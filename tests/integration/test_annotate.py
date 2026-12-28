"""Annotate: the person picks an element, in a real browser. The page must see neither the hover nor the click."""
import json
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

LISTEN = """<script>window.saw = []; for (const e of ["pointermove", "mousemove", "mouseover", "mousedown", "mouseup", "click", "focusin"])
addEventListener(e, v => saw.push(e), true)</script>"""
PAGES = {
    "/note": f"""<!doctype html><title>Notes</title>{LISTEN}<body style="margin:0">
<button class=buy style="position:absolute;left:50px;top:40px;width:200px;height:60px;background:#00f">Buy <b>now</b></button>
<input type=password value=hunter2 style="position:absolute;left:50px;top:140px;width:200px;height:40px">
<iframe src=INNER style="position:absolute;left:300px;top:40px;width:300px;height:200px;border:0"></iframe>""",
    "/card": f"""<!doctype html><title>Card</title>{LISTEN}<body style="margin:0">
<button id=pay style="position:absolute;left:20px;top:30px;width:100px;height:40px">Pay</button>""",
}
BUTTON = {"mousedown", "mouseup", "click", "focusin"}  # not the pointer itself: it is still there when the picker goes off
PERSON = "from paddock.helpers import _send\nimport json\n"


@pytest.fixture
def page(browser):
    run, site = browser
    site.pages.update({**PAGES, "/note": PAGES["/note"].replace("INNER", site.base.replace("127.0.0.1", "localhost") + "/card")})
    tab, target = run("print(new_tab('BASE/note')); wait_for_load(); cdp('Page.bringToFront'); wait(0.5); "
                      "print(next(t['target'] for t in __import__('paddock.helpers').helpers._send({'meta': 'tabs', 'targets': True})['tabs'] if t.get('current')))").split()[-2:]
    return run, tab, target


def _person(run, tab, **req):
    return run.json(f"{PERSON}print(json.dumps(_send({{**{req!r}, 'person': True, 'via': 'extension'}}, response_timeout=60)))", tab)


def _pick(run, tab, target, act, before=None):
    """Start a pick, let `act` happen on the page, return the pick's result."""
    out = {}
    if before:
        run(before, tab)
    worker = threading.Thread(target=lambda: out.update(_person(run, tab, meta="annotate", target=target)))
    worker.start()
    start = time.monotonic()
    while "tab-busy" not in run("page_info()", tab, check=False).stderr:  # the picker is on: a slow machine needs a while
        assert time.monotonic() - start < 25 and worker.is_alive(), f"the picker never came on: {out}"
    on = time.monotonic() - start
    time.sleep(0.5)  # the frames in the page get theirs a moment later
    act()
    worker.join(40)
    log = Path(run.env["PD_HOME"]) / "tmp" / f"pd-{run.env['PD_NAME']}.log"
    print("\n".join(l for l in log.read_text(errors="replace").splitlines() if "annotate" in l))
    print(f"picker on after {on:.1f} s, done after {time.monotonic() - start:.1f} s: {str(out)[:200]}")
    return out


def _mouse(run, tab, x, y, kinds=("mouseMoved", "mousePressed", "mouseReleased")):
    run(f"""{PERSON}
for kind in {kinds!r}:
    _send({{"method": "Input.dispatchMouseEvent", "person": True, "params": {{"type": kind, "x": {x}, "y": {y}, "clickCount": 1,
           "button": "none" if kind == "mouseMoved" else "left"}}}})
    wait(0.3)  # a person holds the button for a moment""", tab)


def test_a_pick_becomes_a_note_and_the_page_sees_nothing(page):
    run, tab, target = page
    busy = {}

    def act():
        busy["error"] = run("click_at_xy(150, 70)", tab, check=False).stderr
        _mouse(run, tab, 60, 50)

    note = _pick(run, tab, target, act)["note"]
    assert note["preview"].startswith("data:image/jpeg;base64,")
    assert "tab-busy" in busy["error"]  # an agent's click must not become the person's pick
    e = note["element"]
    assert (e["tag"], e["text"], e["box"]) == ("button", "Buy now", [50, 40, 200, 60]) and e["styles"]["background-color"] == "rgb(0, 0, 255)"
    assert run.json(f"import json; print(json.dumps(js('document.querySelectorAll({e['selector']!r}).length')))".replace("'document", '"document').replace("length'", 'length"'), tab) == 1
    shot = Image.open(note["screenshot"]).convert("RGB")
    assert shot.width == 232 and shot.getpixel((20, 25)) == (0, 0, 255)  # the element, without the highlight
    assert not BUTTON & set(run.json("import json; print(json.dumps(js('saw', world='page')))", tab))
    assert run.json("import json; print(json.dumps(annotations()))", tab) == []  # not written yet
    _person(run, tab, meta="note", id=note["id"], text="Buy this one")
    [got] = run.json("import json; print(json.dumps(annotations(wait=5)))", tab)
    assert "preview" not in got  # it is for the person: the agent has the file
    assert got["note"] == "Buy this one" and got["tab"] == tab
    assert run.json("import json; print(json.dumps([annotations(), len(annotations(taken=True))]))", tab) == [[], 1]
    _mouse(run, tab, 60, 50)  # the picker is off: the page is itself again
    assert "click" in run.json("import json; print(json.dumps(js('saw', world='page')))", tab)


def test_a_pick_in_a_cross_site_iframe_does_not_press_its_button(page):
    run, tab, target = page
    e = _pick(run, tab, target, lambda: _mouse(run, tab, 340, 90))["note"]["element"]
    assert (e["selector"], e["box"]) == ("#pay", [320, 70, 100, 40])
    seen = run.json("import json; print(json.dumps(js('saw', target_id=iframe_target('/card'), world='page')))", tab)
    assert not BUTTON & set(seen)


def test_a_password_is_never_in_a_note(page):
    run, tab, target = page
    note = _pick(run, tab, target, lambda: _mouse(run, tab, 100, 160))["note"]
    assert note["element"]["attributes"]["type"] == "password" and "hunter2" not in json.dumps(note)


def test_esc_or_the_shortcut_again_turns_it_off(page):
    run, tab, target = page
    esc = f"""{PERSON}
for kind in ("rawKeyDown", "keyUp"):
    _send({{"method": "Input.dispatchKeyEvent", "person": True, "params": {{"type": kind, "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27}}}})"""
    assert _pick(run, tab, target, lambda: run(esc, tab)) == {"cancelled": "cancelled"}
    assert _pick(run, tab, target, lambda: _person(run, tab, meta="annotate", target=target)) == {"cancelled": "cancelled"}


def test_an_agent_cannot_start_the_picker(page):
    run, tab, target = page
    assert "person-only" in run(f"{PERSON}_send({{'meta': 'annotate', 'target': {target!r}}})", tab, check=False).stderr


def test_a_click_without_moving_the_mouse_is_a_pick_too(page):
    run, tab, target = page
    _mouse(run, tab, 60, 50, kinds=("mouseMoved",))  # the pointer already rests on the button
    run("js('saw.length = 0', world='page')", tab)
    got = _pick(run, tab, target, lambda: _mouse(run, tab, 60, 50, kinds=("mousePressed", "mouseReleased")))
    assert not BUTTON & set(run.json("import json; print(json.dumps(js('saw', world='page')))", tab))
    assert got["note"]["element"]["tag"] == "button"


def test_a_click_without_moving_the_mouse_in_a_cross_site_iframe_is_a_pick_too(page):
    run, tab, target = page
    _mouse(run, tab, 340, 90, kinds=("mouseMoved",))
    got = _pick(run, tab, target, lambda: _mouse(run, tab, 340, 90, kinds=("mousePressed", "mouseReleased")))
    assert not BUTTON & set(run.json("import json; print(json.dumps(js('saw', target_id=iframe_target('/card'), world='page')))", tab))
    assert got["note"]["element"]["selector"] == "#pay"


def test_a_click_is_taken_even_when_nothing_was_hovered(page):
    run, tab, target = page
    got = _pick(run, tab, target, lambda: _mouse(run, tab, 60, 50, kinds=("mousePressed", "mouseReleased")))
    assert "note" in got and not BUTTON & set(run.json("import json; print(json.dumps(js('saw', world='page')))", tab))


def _blue(path):
    """Where the blue button is in a screenshot, as (left, top, right, bottom) shares of its size."""
    img = Image.open(path).convert("RGB")
    hits = [(x, y) for x in range(img.width) for y in range(img.height) if img.getpixel((x, y)) == (0, 0, 255)]
    xs, ys = [x for x, _ in hits], [y for _, y in hits]
    return [round(v, 2) for v in (min(xs) / img.width, min(ys) / img.height, (max(xs) + 1) / img.width, (max(ys) + 1) / img.height)]


@pytest.mark.parametrize("before, y", [
    ("cdp('Emulation.setDeviceMetricsOverride', width=700, height=400, deviceScaleFactor=2, mobile=False)", 50),
    ("js('document.body.style.height = \"3000px\"; document.querySelector(\".buy\").style.top = \"840px\"; scrollTo(0, 800)')", 50)],
    ids=["a viewport an agent set", "a scrolled page"])
def test_the_screenshot_is_exactly_the_element(page, before, y):
    run, tab, target = page
    run("js('window.sizes = 0; addEventListener(\"resize\", () => sizes++)', world='page')", tab)
    out = _pick(run, tab, target, lambda: _mouse(run, tab, 60, y), before=before)
    seen = run.json("import json; print(json.dumps(js('sizes', world='page')))", tab)
    assert _blue(out["note"]["screenshot"]) == pytest.approx([18 / 232, 18 / 92, 214 / 232, 74 / 92], abs=0.01)  # 16 px, and its border
    assert seen <= ("Emulation" in before)  # the agent's own resize, none from the screenshot
