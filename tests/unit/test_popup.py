"""Questions reach the person without `paddock watch`: the pop-up, and who may approve."""
import asyncio
import socket
import subprocess
import sys

import pytest

from paddock import daemon, helpers, popup, watch

from .test_daemon import _daemon, _run, meta


class _Dialog:
    """A pop-up process the test ends by setting `code`."""

    def __init__(self):
        self.code, self.killed = None, False

    def poll(self):
        return self.code

    @property
    def returncode(self):
        return self.code

    def kill(self):
        self.code, self.killed = -9, True


@pytest.fixture
def screen(monkeypatch):
    """What the person sees: pop-ups (kind, text, dialog) and notifications. `answers` maps an exit code to an answer."""
    seen = type("Screen", (), {"popups": [], "notes": [], "answers": {0: "approve", 1: "deny", 2: "chat", 3: "done"}})()

    def show(kind, text):
        seen.popups.append((kind, text, _Dialog()))
        return seen.popups[-1][2]

    monkeypatch.setattr(daemon.popup, "command", lambda kind, text: ["dialog"])
    monkeypatch.setattr(daemon.popup, "show", show)
    monkeypatch.setattr(daemon.popup, "answer", lambda proc, kind: seen.answers.get(proc.code))
    monkeypatch.setattr(daemon, "_notify", seen.notes.append)
    monkeypatch.setattr(daemon, "POPUP_MIN", 0)
    return seen


def _ask(kind="approve", message="Place the order?", tab="t1"):
    return {**meta("ask", tab=tab, message=message), "kind": kind}


async def _until(check, seconds=3):
    for _ in range(int(seconds / 0.02)):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("it never happened")


def test_a_pop_up_answers_the_question(screen):
    async def go():
        d = _daemon()
        await d.handle(meta("new_tab"))
        assert (await d.handle(_ask()))["popup"] is True
        await _until(lambda: screen.popups)
        kind, text, dialog = screen.popups[0]
        assert kind == "approve" and "(t1): Place the order?" in text and screen.notes == []
        dialog.code = 0
        await _until(lambda: d.tabs["t1"].ask["answer"])
        assert (await d.handle(meta("ask_status", tab="t1")))["ask"]["answer"] == "approve"
    asyncio.run(go())


def test_the_pop_up_waits_while_the_dashboard_is_on_screen(screen):
    async def go():
        d = _daemon()
        here = {**meta("dashboard", url="http://127.0.0.1:9339/"), "person": True}
        await d.handle(meta("new_tab"))
        await d.handle(here)
        await d.handle(_ask())
        await asyncio.sleep(0.3)
        assert screen.popups == [] and len(screen.notes) == 1
        d.dashboard_seen = 0  # closed without an answer
        await _until(lambda: screen.popups)
        await d.handle(here)  # opened again: the pop-up makes way
        await _until(lambda: screen.popups[0][2].killed)
        assert d.tabs["t1"].ask["answer"] is None
    asyncio.run(go())


def test_the_pop_up_closes_when_answered_elsewhere_or_nobody_waits(screen, monkeypatch):
    async def go():
        d = _daemon()
        await d.handle(meta("new_tab"))
        await d.handle(_ask())
        await _until(lambda: screen.popups)
        await d.handle({**meta("answer", tab="t1", answer="approve", via="dashboard"), "person": True})
        await _until(lambda: screen.popups[0][2].killed)
        assert d.tabs["t1"].ask["answer"] == "approve"
        await d.handle(meta("ask_status", tab="t1"))
        await d.handle(_ask(message="Another?"))
        await _until(lambda: len(screen.popups) == 2)
        monkeypatch.setattr(daemon, "ASK_IDLE", 0)  # the agent stopped checking
        await _until(lambda: screen.popups[1][2].killed)
        monkeypatch.setattr(daemon, "ASK_IDLE", 60)
        await _until(lambda: not d.popups)
        await d.handle(_ask(message="Another?"))  # it asks again, as still-waiting tells it to
        await _until(lambda: len(screen.popups) == 3)
    asyncio.run(go())


def test_two_agents_get_one_pop_up_at_a_time(screen):
    async def go():
        d = _daemon()
        await d.handle(meta("new_tab"))
        await d.handle(meta("new_tab"))
        await d.handle(_ask(tab="t1"))
        await d.handle(_ask(tab="t2"))
        await _until(lambda: screen.popups)
        await asyncio.sleep(0.3)
        assert len(screen.popups) == 1
        screen.popups[0][2].code = 1
        await _until(lambda: len(screen.popups) == 2)
        assert "(t2)" in screen.popups[1][1] and d.tabs["t1"].ask["answer"] == "deny"
    asyncio.run(go())


@pytest.mark.parametrize("code, too_soon", [(9, 0), (0, 60)])
def test_a_pop_up_that_fails_or_ends_at_once_is_no_answer(screen, monkeypatch, code, too_soon):
    monkeypatch.setattr(daemon, "POPUP_MIN", too_soon)
    monkeypatch.setattr(daemon, "log", lambda _: None)

    async def go():
        d = _daemon()
        await d.handle(meta("new_tab"))
        await d.handle(_ask())
        await _until(lambda: screen.popups)
        screen.popups[0][2].code = code
        await _until(lambda: screen.notes)  # a notification instead
        assert d.tabs["t1"].ask["answer"] is None
    asyncio.run(go())


def test_the_command_line_can_deny_but_not_approve():
    """An agent has a shell too: `paddock answer t3 approve` must not let it approve its own payment."""
    d = _daemon()
    _run(d, meta("new_tab"), _ask())
    person = lambda **f: {**meta("answer", tab="t1", **f), "person": True}
    assert _run(d, person(answer="approve"))[0]["error"].startswith("approve-in-person")
    assert _run(d, person(answer="done"))[0]["error"].startswith("bad-answer")
    assert d.tabs["t1"].ask["answer"] is None
    assert _run(d, person(answer="deny"))[0]["answer"] == "deny"


@pytest.mark.parametrize("via", ["dashboard", "extension"])
def test_the_dashboard_and_the_extension_can_approve(via):
    d = _daemon()
    _run(d, meta("new_tab"), _ask())
    assert _run(d, {**meta("answer", tab="t1", answer="approve", via=via), "person": True})[0]["answer"] == "approve"


def test_an_old_approval_does_not_cover_a_later_click():
    d = _daemon()
    _run(d, meta("new_tab"))
    [a] = _run(d, _ask())
    _run(d, {**meta("answer", tab="t1", answer="approve", via="dashboard"), "person": True})
    d.tabs["t1"].ask["answered"] -= daemon.APPROVAL_TTL + 1
    [b] = _run(d, _ask())
    assert b["ask"] != a["ask"] and d.tabs["t1"].ask["answer"] is None


def test_an_agent_cannot_drive_the_dashboard():
    d = _daemon(("dash", "http://127.0.0.1:9339/?t=secret"))
    _run(d, meta("tabs"), {**meta("dashboard", url="http://127.0.0.1:9339/"), "person": True})
    [r] = _run(d, {"owner": "x", "tab": "t1", "method": "Runtime.evaluate", "params": {"expression": "1"}})
    assert r["error"].startswith("person-only") and d.cdp.sent("Runtime.evaluate") == []


def test_ask_human_says_how_to_go_on(monkeypatch):
    monkeypatch.setattr(helpers.time, "sleep", lambda _: None)
    reply = {"answer": "chat"}
    monkeypatch.setattr(helpers, "_send", lambda req: {"tab": "t1", "ask": "a", "popup": True} if req["meta"] == "ask"
                        else {"ask": {"id": "a", **reply}})
    with pytest.raises(RuntimeError, match="answer-in-chat: .*Which plan"):
        helpers.ask_human("Which plan?")
    reply["answer"] = None
    with pytest.raises(RuntimeError, match="still-waiting: .*Nothing was clicked.*not in chat"):
        helpers.ask_human("Pay?", timeout=0.01, kind="approve")


def test_a_dashboard_that_was_killed_is_not_offered():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        url = f"http://127.0.0.1:{s.getsockname()[1]}/?t=x"
        watch.url_file().write_text(url)
        assert watch.watch_url() == url
    assert watch.watch_url() is None  # its file is still there


# --- the pop-up command of each system ---

NASTY = 'click "<b>Pay</b>" & quit'


@pytest.fixture
def system(monkeypatch):
    def use(platform, *tools, **env):
        for name in ("PD_NOTIFY", "PD_POPUP", "DISPLAY", "WAYLAND_DISPLAY"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(popup.sys, "platform", platform)
        monkeypatch.setattr(popup.shutil, "which", lambda t: t if t in tools else None)
    return use


def test_page_text_is_never_part_of_a_script(system):
    system("darwin")
    argv = popup.command("approve", NASTY)
    assert NASTY in argv and NASTY not in argv[2]
    system("win32")
    argv = popup.command("approve", NASTY)
    assert NASTY not in argv[3] and argv[4].startswith(NASTY)


def test_linux_uses_what_it_finds(system):
    system("linux", "zenity", "kdialog", DISPLAY=":0")
    argv = popup.command("ask", NASTY)
    assert argv[0] == "zenity" and "--default-cancel" in argv and not any("<b>" in a for a in argv)
    system("linux", "kdialog", WAYLAND_DISPLAY="wayland-0")
    assert popup.command("ask", NASTY)[0] == "kdialog"
    system("linux", DISPLAY=":0")
    assert popup.command("ask", "x") is None
    system("linux", "zenity")  # over SSH: no screen
    assert popup.command("ask", "x") is None


@pytest.mark.parametrize("off", ["PD_NOTIFY", "PD_POPUP"])
def test_pop_ups_can_be_turned_off(system, off):
    system("darwin", **{off: "0"})
    assert popup.command("ask", "x") is None


@pytest.mark.parametrize("platform, code, out, answer", [
    ("darwin", 0, "Approve", "approve"), ("darwin", 0, "Deny", "deny"), ("darwin", -9, "", None),
    ("win32", 6, "", "approve"), ("win32", 7, "", "deny"), ("win32", 0, "", None),
    ("linux", 0, "", "approve"), ("linux", 1, "", "deny"), ("linux", 255, "", None)])
def test_reading_the_answer(monkeypatch, platform, code, out, answer):
    proc = subprocess.Popen([sys.executable, "-c", f"print({out!r})"], stdout=subprocess.PIPE)
    proc.wait()
    proc.returncode = code
    monkeypatch.setattr(popup.sys, "platform", platform)
    assert popup.answer(proc, "approve") == answer
