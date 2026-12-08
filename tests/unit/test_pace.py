"""Human pace: the timing and geometry (pace.py), and what the helpers send at that pace."""
import math

import pytest

from paddock import helpers, pace


@pytest.fixture(autouse=True)
def _seeded():
    pace.RNG.seed(7)


# --- pace.py ---


def test_a_move_ends_exactly_on_its_target_and_stays_on_the_page():
    for _ in range(50):
        points = pace.path((900, 700), (20, 15), size=30, bounds=(1000, 800))
        assert points[-1][:2] == (20, 15)
        assert all(0 <= x < 1000 and 0 <= y < 800 for x, y, _ in points)
        assert len(points) >= 5 and all(s > 0 for _, _, s in points)


def test_a_longer_move_or_a_smaller_target_takes_longer():
    """Fitts's law, on average over many moves."""
    def seconds(d, size):
        return sum(sum(s for *_, s in pace.path((0, 0), (d, 0), size)) for _ in range(200)) / 200
    assert seconds(800, 40) > seconds(100, 40)
    assert seconds(400, 8) > seconds(400, 120)


def test_no_move_when_the_pointer_is_already_there():
    assert pace.path((50, 50), (50.5, 50)) == []


def test_a_hand_lands_near_the_middle_inside_the_element():
    for _ in range(200):
        x, y = pace.target(140, 415, [100, 400, 80, 30])
        assert 100 < x < 180 and 400 < y < 430
    assert len({pace.target(140, 415, [100, 400, 80, 30]) for _ in range(20)}) > 1  # not the same point every time


def test_the_wheel_turns_in_notches_that_add_up():
    for dy in (1234, -350, 99, 0):
        steps = pace.wheel(dy)
        assert math.isclose(sum(d for d, _ in steps), dy)
        assert all(abs(d) <= 100 for d, _ in steps)


def test_keys_are_held_and_spaced_like_a_typist():
    gaps = [pace.key_gap("a") for _ in range(2000)]
    assert 0.07 < sorted(gaps)[1000] < 0.2  # a median near 70 words a minute
    assert all(0.03 <= pace.key_hold() <= 0.18 for _ in range(200))
    assert sum(pace.key_gap(" ") for _ in range(500)) > sum(pace.key_gap("a") for _ in range(500))


# --- the helpers at human pace ---


@pytest.fixture
def browser(monkeypatch):
    """A fake tab at human pace: every CDP call it got, and an element 1600 px down a 800 px viewport."""
    calls, page = [], {"scrolled": 0}

    def cdp(method, session_id=None, **params):
        calls.append((method, params))
        if method == "Input.dispatchMouseEvent" and params["type"] == "mouseWheel":
            page["scrolled"] += params["deltaY"]
        return {}

    def ref(ref, action, text=None):
        top = 1600 - page["scrolled"]
        if action == "where":
            return {"box": [100, top, 80, 30], "vw": 1000, "vh": 800, "frame": False}, None
        if action == "value":
            return {"value": page.get("value", "")}, None
        page["point"] = text
        return {"x": 140, "y": top + 15, "box": [100, top, 80, 30], "covered": None, "risk": None, "name": "Save",
                "disabled": False, "vw": 1000, "vh": 800}, None

    slept = []
    monkeypatch.setattr(helpers, "cdp", cdp)
    monkeypatch.setattr(helpers, "_ref", ref)
    monkeypatch.setattr(helpers, "_human", lambda: (True, (500, 300)))
    monkeypatch.setattr(helpers.time, "sleep", slept.append)
    monkeypatch.setattr(helpers, "_SELECT_ALL_MODIFIER", None)
    page.update(calls=calls, slept=slept)
    return page


def _mouse(calls, kind):
    return [p for m, p in calls if m == "Input.dispatchMouseEvent" and p["type"] == kind]


def _key_downs(calls):
    return [p["key"] for m, p in calls if m == "Input.dispatchKeyEvent" and p["type"] in ("keyDown", "rawKeyDown")]


def test_a_click_wheels_to_the_element_travels_to_it_and_presses_like_a_hand(browser):
    helpers._click("r4", "left", 1, False, 5.0)
    calls = browser["calls"]
    wheels, moves = _mouse(calls, "mouseWheel"), _mouse(calls, "mouseMoved")
    [down], [up] = _mouse(calls, "mousePressed"), _mouse(calls, "mouseReleased")
    assert wheels and 80 <= 1600 - browser["scrolled"] + 15 <= 720  # wheeled into view, notch by notch
    assert browser["point"] == "stay"  # and the page is not then jumped to center it
    assert len(moves) >= 5 and math.dist((moves[0]["x"], moves[0]["y"]), (500, 300)) < 200  # from where it was
    assert (moves[-1]["x"], moves[-1]["y"]) == (down["x"], down["y"]) == (up["x"], up["y"])
    top = 1600 - browser["scrolled"]
    assert 100 < down["x"] < 180 and top < down["y"] < top + 30
    assert (down["buttons"], up["buttons"]) == (1, 0)  # a real press holds the button down
    assert sum(browser["slept"]) > 0.4


def test_a_double_click_is_two_clicks_counted_up(browser):
    helpers._click("r4", "left", 2, False, 5.0)
    assert [p["clickCount"] for p in _mouse(browser["calls"], "mousePressed")] == [1, 2]


def test_typing_presses_every_key_with_shift_for_capitals(browser):
    helpers._type_keys("Hi!\n")
    calls = browser["calls"]
    assert _key_downs(calls) == ["Shift", "H", "i", "Shift", "!", "Enter"]
    assert [p["key"] for m, p in calls if p.get("type") == "keyUp"] == ["H", "Shift", "i", "!", "Shift", "Enter"]
    assert not any(m == "Input.insertText" for m, _ in calls)


def test_fill_clicks_in_clears_with_select_all_and_types(browser, monkeypatch):
    clicked = []
    monkeypatch.setattr(helpers, "_click", lambda ref, *a: clicked.append(ref))
    monkeypatch.setattr(helpers, "_describe", lambda ref: None)
    browser["value"] = "old"
    helpers.fill("r7", "new")
    calls = browser["calls"]
    assert clicked == ["r7"]
    assert _key_downs(calls) == ["Control", "a", "Backspace", "n", "e", "w"]
    assert any(p.get("commands") == ["SelectAll"] for _, p in calls)
    assert not any(m == "Input.insertText" for m, _ in calls)


def test_a_shortcut_presses_its_modifier_as_a_key_of_its_own(browser):
    helpers.press_key("c", modifiers=2)
    assert _key_downs(browser["calls"]) == ["Control", "c"]


def test_the_tabs_own_pace_wins_over_pd_pace(monkeypatch):
    monkeypatch.setenv("PD_PACE", "human")
    monkeypatch.setattr(helpers, "_send", lambda req: {"pace": None, "cursor": [1, 2]})
    assert helpers._human() == (True, [1, 2])
    monkeypatch.setattr(helpers, "_send", lambda req: {"pace": "fast"})
    assert helpers._human()[0] is False
    monkeypatch.delenv("PD_PACE")
    monkeypatch.setattr(helpers, "_send", lambda req: {"pace": None})
    assert helpers._human()[0] is False  # the default is fast


def test_pd_pace_becomes_a_new_tabs_own_pace(monkeypatch):
    sent = []
    monkeypatch.setenv("PD_PACE", "human")
    monkeypatch.setattr(helpers, "_send", lambda req: sent.append(req) or {"tab": "t3"})
    helpers.new_tab()
    assert sent[0]["pace"] == "human"
