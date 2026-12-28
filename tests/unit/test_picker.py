"""Annotate: who may start the picker, and what happens to the notes. The pick itself: tests/integration/test_annotate.py."""
import asyncio
import time

import pytest

from paddock import helpers, picker

from .test_daemon import _daemon, _run, meta

PAGE = ("p", "https://shop.example/cart")


def _person(name, **f):
    return {**meta(name, **f), "person": True, "via": "extension"}


async def _picking(d, **f):
    task = asyncio.ensure_future(d.handle(_person("annotate", target="p", **f)))
    while not d.cdp.sent("Target.setAutoAttach"):
        await asyncio.sleep(0.01)
    return task, d.cdp.sent("Overlay.setInspectMode")[0]


def _draft(d, note_id="n1"):
    d.picker.notes[note_id] = {"id": note_id, "note": "", "state": "draft", "at": time.time(), "tab": "t1", "target": "p", "url": PAGE[1],
                                "title": "Cart", "element": {"tag": "button"}}


@pytest.mark.parametrize("req", [meta("annotate", target="p"), {**meta("annotate", target="p"), "person": True}, meta("note", id="n1", text="x")])
def test_only_the_extension_can_annotate(req):
    d = _daemon(PAGE)
    assert _run(d, req)[0]["error"].startswith("person-only") and d.cdp.sent("Target.attachToTarget") == []


@pytest.mark.parametrize("url, error", [("https://shop.example/", "blocked-domain"), ("chrome://settings", "not-a-page"),
                                        ("http://127.0.0.1:9339/?t=secret", "not-a-page")])
def test_pages_agents_may_not_see_are_not_annotated(monkeypatch, url, error):
    monkeypatch.setenv("PD_DENY", "shop.example")
    d = _daemon(("p", url))
    d.dashboard = "http://127.0.0.1:9339/"
    assert _run(d, _person("annotate", target="p"))[0]["error"].startswith(error)
    assert d.cdp.sent("Target.attachToTarget") == []


def test_a_pick_leaves_the_persons_tab_as_it_was(monkeypatch):
    monkeypatch.setattr(picker, "RELEASE", 0)

    async def go():
        d = _daemon(PAGE)
        d.picker._describe = lambda *a: asyncio.sleep(0, ({"tag": "button"}, None))  # the fake browser has no page
        task, session = await _picking(d)
        assert (await d.handle({"owner": "x", "tab": "t1", "method": "Page.reload"}))["error"].startswith("tab-busy")
        d._record_event("Overlay.inspectNodeRequested", {"backendNodeId": 7}, session)
        note = (await task)["note"]
        assert note["tab"] == "t1" and note["url"] == PAGE[1]
        await asyncio.sleep(0.05)
        assert len(d.cdp.sent("Target.detachFromTarget")) == len(d.cdp.sent("Target.attachToTarget")) == 2 and not d.tabs["t1"].held and d.tabs["t1"].session is None
        assert d.picker.target is None and "Runtime.enable" not in [m for m, _p, _s in d.cdp.calls]
    asyncio.run(go())


@pytest.mark.parametrize("event, why", [(("Overlay.inspectModeCanceled", {}), "cancelled"), (None, "timeout"),
                                        (("Target.detachedFromTarget", None), "the tab closed")])
def test_the_picker_turns_itself_off(monkeypatch, event, why):
    monkeypatch.setattr(picker, "PICK_TIMEOUT", 0.3)

    async def go():
        d = _daemon(PAGE)
        task, session = await _picking(d)
        if event:
            method, params = event
            d._record_event(method, {"sessionId": session} if params is None else params, session if params is not None else None)
        assert await task == {"cancelled": why} and d.picker.target is None and d.picker.notes == {}
    asyncio.run(go())


def test_a_call_chrome_never_answers_does_not_keep_the_tab_busy(monkeypatch):
    monkeypatch.setattr(picker, "CALL_TIMEOUT", 0.05)

    async def go():
        d = _daemon(PAGE)
        answer = d.cdp.send_raw

        async def stuck(method, params=None, session_id=None):
            if method == "Page.captureScreenshot":
                await asyncio.Event().wait()
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "p"}}}
            if method == "DOM.describeNode":
                return {"node": {"localName": "button"}}
            if method == "DOM.getBoxModel":
                return {"model": {"border": [0, 0, 9, 0, 9, 9, 0, 9]}}
            return await answer(method, params, session_id)

        d.cdp.send_raw = stuck
        task, session = await _picking(d)
        d._record_event("Overlay.inspectNodeRequested", {"backendNodeId": 7}, session)
        note = (await asyncio.wait_for(task, 5))["note"]
        assert note["element"]["tag"] == "button" and "screenshot" not in note and d.picker.target is None
    asyncio.run(go())


def test_a_note_is_handed_out_once_and_only_when_written():
    d = _daemon()
    _draft(d)
    assert _run(d, meta("notes")) == [{"notes": []}]
    _run(d, _person("note", id="n1", text=" Use this one "))
    [first, second, again] = _run(d, meta("notes"), meta("notes"), meta("notes", taken=True))
    assert [n["note"] for n in first["notes"]] == ["Use this one"] and "state" not in first["notes"][0]
    assert second["notes"] == [] and len(again["notes"]) == 1


def test_a_note_closed_without_text_is_dropped(tmp_path):
    d = _daemon()
    _draft(d)
    shot = tmp_path / "n1.png"
    shot.write_bytes(b"x")
    d.picker.notes["n1"]["screenshot"] = str(shot)
    assert _run(d, _person("note", id="n1", text=""))[0] == {"dropped": "n1"} and not shot.exists()
    assert _run(d, _person("note", id="n1", text="late"))[0]["error"].startswith("note-unknown")


def test_notes_survive_a_restart(tmp_path):
    file, shot = tmp_path / "notes.json", tmp_path / "n1.png"
    shot.write_bytes(b"x")
    d = _daemon(PAGE)
    d.picker.load(file)
    _draft(d, "n1"), _draft(d, "n2")
    d.picker.notes["n1"]["screenshot"] = str(shot)
    _run(d, _person("note", id="n1", text="Mine"))
    again = _daemon(PAGE)  # the daemon after it: tab handles may have changed
    again._register("another")
    again.picker.load(file)
    assert _run(again, {**meta("unread_notes"), "person": True}) == [{"notes": [{"id": "n1", "note": "Mine", "title": "Cart"}]}]
    assert _run(again, _person("note", id="n2", text="Typed during the restart"))[0]["sent"] == "n2"
    [got] = _run(again, meta("notes"))
    assert [(n["note"], n["tab"]) for n in got["notes"]] == [("Mine", "t2"), ("Typed during the restart", "t2")]
    third = _daemon()  # the tab closed meanwhile
    third.picker.load(file)
    assert _run(third, meta("notes")) == [{"notes": []}]
    assert all("tab" not in n for n in _run(third, meta("notes", taken=True))[0]["notes"])


def test_an_unread_note_keeps_its_screenshot_and_a_collected_one_goes_after_a_day(tmp_path):
    d = _daemon()
    for i in ("old", "read"):
        _draft(d, i)
        (tmp_path / i).write_bytes(b"x")
        d.picker.notes[i].update(at=time.time() - 2 * picker.MAX_AGE, screenshot=str(tmp_path / i), state="sent" if i == "old" else "taken")
    _draft(d)
    _run(d, _person("note", id="n1", text="x"))
    assert set(d.picker.notes) == {"old", "n1"} and (tmp_path / "old").exists() and not (tmp_path / "read").exists()


def test_a_damaged_notes_file_does_not_stop_the_daemon(tmp_path):
    (tmp_path / "n.json").write_text('[{"id": 1}')
    d = _daemon()
    d.picker.load(tmp_path / "n.json")
    assert d.picker.notes == {}


def test_the_person_can_take_a_note_back_until_it_is_collected():
    d = _daemon()
    _draft(d, "n1"), _draft(d, "n2")
    _run(d, _person("note", id="n1", text="a"), _person("note", id="n1", text=""), _person("note", id="n2", text="b"))
    assert len(d.picker.unread()) == 2  # closing the box after sending does not drop it
    assert _run(d, meta("note", id="n1", delete=True))[0]["error"].startswith("person-only")
    _run(d, _person("note", id="n1", delete=True))
    [got] = _run(d, meta("notes"))
    assert [n["note"] for n in got["notes"]] == ["b"]
    _run(d, _person("note", id="n2", delete=True))
    assert len(_run(d, meta("notes", taken=True))[0]["notes"]) == 1


def test_the_person_hears_whether_an_agent_was_waiting():
    d = _daemon()
    _draft(d, "n1"), _draft(d, "n2")
    assert _run(d, _person("note", id="n1", text="a"))[0]["waiting"] is False
    _run(d, meta("notes"))
    assert _run(d, _person("note", id="n2", text="b"))[0]["waiting"] is True


def test_annotations_waits_for_the_first_note(monkeypatch):
    replies = [[], [], [{"note": "hi"}]]
    monkeypatch.setattr(helpers, "_send", lambda req: {"notes": replies.pop(0)})
    monkeypatch.setattr(helpers.time, "sleep", lambda _: None)
    assert helpers.annotations(wait=30) == [{"note": "hi"}]
    replies.append([])
    assert helpers.annotations() == []
