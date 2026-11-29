"""The person's tools: the dashboard, log, answer, release and setup, against a real browser."""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

PAGES = {"/page": "<!doctype html><title>Page</title><button onclick=\"document.title='clicked'\">Go</button>"}


def _cli(run, *args, stdin="", env=None):
    return subprocess.run([sys.executable, "-m", "paddock.run", *args], input=stdin, env={**run.env, **(env or {})},
                          capture_output=True, encoding="utf-8", timeout=60)


def test_dashboard_shows_agents_and_lets_the_person_step_in(browser):
    run, _ = browser
    tab = run("print(new_tab('BASE/page')); wait_for_load(); name_session('shopper')").split()[-1]
    run("print(snapshot())", tab)
    server = subprocess.Popen([sys.executable, "-m", "paddock.run", "watch", "--no-open", "--port", "0"], env=run.env,
                              stdout=subprocess.PIPE, encoding="utf-8")
    try:
        url = server.stdout.readline().split(": ", 1)[1].strip()
        base, token = url.split("/?t=")
        get = lambda path, tok=token: urllib.request.urlopen(urllib.request.Request(base + path, headers={"X-Paddock-Token": tok}), timeout=10)
        assert "<title>Paddock</title>" in get("/").read().decode()
        try:
            get("/api/state", tok="wrong")
            raise AssertionError("a wrong token must be refused")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        state = json.loads(get("/api/state").read())
        card = next(t for t in state["tabs"] if t["tab"] == tab)
        assert card["held"] and card["label"] == "shopper" and card["last"]["what"] == "snapshot"
        live = get(f"/api/live?tabs={tab}&w=320&fps=5")  # its live view: `<tab> <length>\n`, then a JPEG
        head = live.readline().decode().split()
        assert head[0] == tab and live.read(int(head[1]))[:2] == b"\xff\xd8"
        live.close()
        post = urllib.request.Request(base + "/api/pause", data=json.dumps({"tab": tab}).encode(), method="POST",
                                      headers={"X-Paddock-Token": token, "Content-Type": "application/json"})
        assert json.loads(urllib.request.urlopen(post, timeout=10).read())["paused"] is True
        paused = run("print(page_info())", tab, check=False)
        assert paused.returncode == 1 and "tab-paused" in paused.stderr
        assert _cli(run, "resume", tab).stdout.strip() == f"{tab}: resumed"
        assert run("print(page_info()['title'])", tab).strip() == "Page"
    finally:
        server.terminate()


def test_answer_unblocks_ask_human(browser):
    run, _ = browser
    tab = run("print(new_tab('BASE/page')); wait_for_load()").split()[-1]
    res = {}
    t = threading.Thread(target=lambda: res.update(out=run("print(ask_human('Log in please', activate=False))", tab)))
    t.start()
    time.sleep(1.5)
    assert _cli(run, "answer", tab, "done", "logged", "in").stdout.strip() == f"{tab}: done — Log in please"
    t.join(20)
    assert "'answer': 'done'" in res["out"] and "logged in" in res["out"]


def test_log_lists_actions_and_the_session_hook_tidies_tabs(browser):
    run, _ = browser
    env = {"CLAUDE_CODE_SESSION_ID": "session-for-hook"}
    out = subprocess.run([sys.executable, "-m", "paddock.run"], input="print(new_tab('about:blank'))",
                         env={**run.env, **env}, capture_output=True, encoding="utf-8", timeout=60).stdout
    tab = out.split()[-1]
    log = _cli(run, "log", tab).stdout
    assert f"{tab}" in log and "new_tab" in log
    hook = _cli(run, "release", "--hook", stdin=json.dumps({"session_id": "session-for-hook"}))
    assert hook.returncode == 0
    gone = run("print(page_info())", tab, check=False)
    assert "tab-closed" in gone.stderr
    assert _cli(run, "release", "--hook", stdin="not json").returncode == 0  # a hook never fails the session


def test_setup_claude_installs_skill_rule_and_hook_once(browser, tmp_path):
    run, _ = browser
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}
    (tmp_path / "claude").mkdir()
    (tmp_path / "claude" / "CLAUDE.md").write_text("# Mine\n\nKeep this.\n")
    for _ in range(2):  # re-running updates in place
        out = _cli(run, "setup", "claude", env=env)
        assert out.returncode == 0, out.stderr
    home = tmp_path / "claude"
    skill = (home / "skills" / "paddock" / "SKILL.md").read_text()
    assert "browser harness" in skill.split("---")[1].lower()  # the trigger phrase is in the description
    memory = (home / "CLAUDE.md").read_text()
    assert memory.startswith("# Mine\n\nKeep this.") and memory.count("paddock:start") == 1 and "Claude in Chrome" in memory
    hooks = json.loads((home / "settings.json").read_text())["hooks"]["SessionEnd"]
    assert [h["command"] for g in hooks for h in g["hooks"]] == ["paddock release --hook"]
    dry = _cli(run, "setup", "codex", "--dry-run", env={"CODEX_HOME": str(tmp_path / "codex")})
    assert "would set up" in dry.stdout and not (tmp_path / "codex").exists()


def test_check_throttle_reports(browser):
    run, _ = browser
    out = _cli(run, "check-throttle", "--quick")
    assert out.returncode == 0, out.stderr
    assert "timers/s" in out.stdout and "with focus emulation" in out.stdout
