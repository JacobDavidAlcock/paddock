import ast
import asyncio
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from paddock import daemon, logins, setup, workflow

ENV = """# mine
export GITHUB_USERNAME=me@example.com
GITHUB_PASSWORD='p#ss word'
GITHUB_TOTP=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ   # authenticator secret
GITHUB_URL=github.com
BANK_PIN="1234"
not a line
"""


@pytest.fixture
def envfile(tmp_path, monkeypatch):
    monkeypatch.delenv("PD_SECRETS_FILE", raising=False)
    monkeypatch.setenv("PD_HOME", str(tmp_path / "pdhome"))
    (tmp_path / "repo" / ".paddock").mkdir(parents=True)
    f = tmp_path / "repo" / ".paddock" / ".env"
    f.write_text(ENV)
    (tmp_path / "repo" / "src" / "deep").mkdir(parents=True)
    return f


def test_the_logins_file_is_found_from_any_subdirectory(envfile):
    assert logins.find_file(envfile.parents[1] / "src" / "deep") == envfile


def test_parsing_fields_aliases_and_codes(envfile):
    all_ = logins.logins(envfile)
    assert all_["github"] == {"username": "me@example.com", "password": "p#ss word",
                              "totp": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "url": "github.com"}
    assert all_["bank"] == {"pin": "1234"}
    assert logins.value("github.password", envfile) == "p#ss word" == logins.value("GITHUB_PASSWORD", envfile)
    assert logins.totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", at=1111111109, digits=8) == "07081804"  # RFC 6238
    assert len(logins.value("github.totp", envfile)) == 6
    with pytest.raises(logins.SecretError, match="no-login: no login 'gitlab'.*logins there: bank, github"):
        logins.value("gitlab.password", envfile)
    described = json.dumps(logins.describe(envfile))
    assert "p#ss" not in described and "1234" not in described and '"site": "github.com"' in described


def test_a_login_is_only_filled_on_its_site(envfile):
    assert logins.check_site("github", "https://gist.github.com/x", envfile)
    with pytest.raises(logins.SecretError, match="wrong-site: login 'github' is for github.com, and this page is github.evil.com"):
        logins.check_site("github", "https://github.evil.com/login", envfile)
    assert logins.check_site("bank", "https://anywhere.example/", envfile)  # no URL given: any site


def test_output_redaction(envfile):
    out = io.StringIO()
    r = logins.Redacting(out, logins.values(envfile))
    r.write("password is p#ss word and pin 1234, user me@example.com")
    assert out.getvalue() == "password is ••• and pin •••, user me@example.com"


def test_secrets_init_creates_a_private_file_and_ignores_it(tmp_path):
    (tmp_path / ".gitignore").write_text("node_modules/\n")
    f, made, added = logins.init(tmp_path)
    assert made and f == tmp_path / ".paddock" / ".env"
    if sys.platform == "win32":  # mode bits mean nothing there: only this user is on the ACL, nothing inherited
        acl = subprocess.run(["icacls", str(f)], capture_output=True, text=True).stdout
        # one entry a line ("NT AUTHORITY\SYSTEM:(F)": names can hold spaces)
        aces = dict(l.strip().rsplit(":", 1) for l in acl.split(str(f), 1)[1].split("Successfully")[0].splitlines() if l.strip())
        mine = [who for who in aces if who.endswith("\\" + os.environ["USERNAME"])]
        assert mine and aces[mine[0]] == "(F)", acl  # full control for its owner
        # nobody else: OWNER RIGHTS is the file's owner; SYSTEM and Administrators can read any file anyway
        assert set(aces) - set(mine) <= {"NT AUTHORITY\\SYSTEM", "BUILTIN\\Administrators", "OWNER RIGHTS"}, acl
        assert "(I)" not in acl, acl  # nothing inherited from the folder
    else:
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert ".paddock/.env" in (tmp_path / ".gitignore").read_text() and "node_modules/" in (tmp_path / ".gitignore").read_text()
    assert logins.init(tmp_path)[1:] == (False, [])


TRAIL = [
    {"do": "goto", "url": "https://x.example/new"},
    {"do": "fill", "target": {"role": "textbox", "name": "Amount", "nth": 0}, "text": "12.50"},
    {"do": "fill", "target": {"role": "textbox", "name": "Amount", "nth": 1}, "text": "3"},
    {"do": "select", "target": {"role": "combobox", "name": "Category", "nth": 0}, "option": "Travel"},
    {"do": "fill_secret", "target": {"role": "textbox", "name": "Password", "nth": 0}, "secret": "x.password"},
    {"do": "press", "key": "Enter"},
    {"do": "click", "target": {"role": "button", "name": "Pay", "nth": 0, "frame": "pay.example"}},
    {"do": "login", "name": "x"},
]


def test_a_trail_renders_as_readable_python_with_parameters():
    src = workflow.render("expenses", TRAIL, tab="t3", url="https://x.example/new")
    ast.parse(src)
    assert 'p = params(amount="12.50", amount_2="3")' in src
    assert "step.fill('textbox', 'Amount', nth=1, p.amount_2)" not in src  # keyword after positional would not parse
    assert "step.fill('textbox', 'Amount', p.amount_2, nth=1)" in src
    assert "step.fill_secret('textbox', 'Password', 'x.password')" in src and "step.press('Enter')" in src
    assert "step.click('button', 'Pay', frame='pay.example')" in src and "step.login('x')" in src
    assert "paddock run expenses amount=12.50 amount_2=3" in src


def test_snapshot_lines_parse_into_roles_names_and_positions():
    text = 'h1 "Title"\n[r1] button "Save"\n[r2] textbox "Name" = "Ada"\n[r3] button "Save" (disabled)\nframe f1 pay\n[f1:r1] link "Help"'
    lines = workflow.parse(text)
    assert lines == [("r1", "button", "Save"), ("r2", "textbox", "Name"), ("r3", "button", "Save"), ("f1:r1", "link", "Help")]
    assert workflow.nth_of(lines, "r3") == ("button", "Save", 1)


def test_the_persons_recorded_events_become_steps():
    events = [{"kind": "fill", "line": '[r1] textbox "Amount"', "value": "7"},
              {"kind": "fill", "line": '[r1] textbox "Amount"', "value": "8"},
              {"kind": "fill", "line": '[r2] textbox "Password"', "secret": True, "value": ""},
              {"kind": "select", "line": '[r3] combobox "Category"', "option": "Travel"},
              {"kind": "click", "line": '[r4] button "Save"'}, {"kind": "enter", "line": '[r1] textbox "Amount"'}]
    steps = workflow._record_steps(events, "app.example.com")
    assert [s["do"] for s in steps] == ["fill", "fill_secret", "select", "click", "press"]
    assert steps[0]["text"] == "8" and steps[1]["secret"] == "example.password"


def test_workflows_are_listed_without_running_them(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PD_HOME", str(tmp_path / "pdhome"))
    (tmp_path / ".git").mkdir()
    d = workflow.workflows_dir(create=True)
    (d / "a.py").write_text(workflow.render("a", TRAIL[:2]) + "\nraise SystemExit('must not run')\n")
    [w] = workflow.list_all()
    assert w["name"] == "a" and w["params"] == {"amount": "12.50"} and w["doc"].startswith("a: saved by paddock")


def test_params_reject_unknown_names(monkeypatch):
    monkeypatch.setenv("PD_WORKFLOW_PARAMS", json.dumps({"amount": "9", "colour": "red"}))
    with pytest.raises(workflow.StepFailed, match="unknown parameter"):
        workflow.params(amount="1")
    monkeypatch.setenv("PD_WORKFLOW_PARAMS", json.dumps({"amount": "9"}))
    assert workflow.params(amount="1", note="x").amount == "9"


# --- daemon: names, trails, requests ---

class _Fake:
    def __init__(self):
        self.n, self.pages = 0, {}

    async def send_raw(self, method, params=None, session_id=None):
        params = params or {}
        if method == "Target.createTarget":
            self.n += 1
            self.pages[f"tab-{self.n}"] = "about:blank"
            return {"targetId": f"tab-{self.n}"}
        if method == "Target.attachToTarget":
            self.n += 1
            return {"sessionId": f"s{self.n}"}
        return {}


def _run(d, *reqs):
    async def go():
        return [await d.handle(r) for r in reqs]
    return asyncio.run(go())


def test_named_tabs_are_found_by_name_and_reused():
    d = daemon.Daemon()
    d.cdp = _Fake()
    a, b = _run(d, {"meta": "new_tab", "name": "checkout"}, {"meta": "new_tab", "name": "checkout"})
    assert a["tab"] == b["tab"] == "t1" and b["existing"]
    assert _run(d, {"meta": "use_tab", "use": "checkout"})[0]["tab"] == "t1"
    assert _run(d, {"meta": "drain_events", "tab": "@checkout"})[0] == {"events": []}
    assert _run(d, {"meta": "new_tab", "name": "t9"})[0]["error"].startswith("bad-name")


def test_the_trail_keeps_the_agents_steps():
    d = daemon.Daemon()
    d.cdp = _Fake()
    _run(d, {"meta": "new_tab"}, {"meta": "trail", "tab": "t1", "add": {"do": "goto", "url": "https://a/"}})
    [r] = _run(d, {"meta": "trail", "tab": "t1"})
    assert [s["do"] for s in r["trail"]] == ["goto"]
    _run(d, {"meta": "trail", "tab": "t1", "clear": True})
    assert _run(d, {"meta": "trail", "tab": "t1"})[0]["trail"] == []


def test_the_request_log_records_status_size_and_failures():
    d = daemon.Daemon()
    t = daemon.Tab("t1", "tab-1")
    d._note_request(t, "Network.requestWillBeSent", {"requestId": "a", "request": {"url": "https://x/a", "method": "GET"},
                                                     "type": "Fetch", "timestamp": 1.0})
    d._note_request(t, "Network.responseReceived", {"requestId": "a", "response": {"status": 500, "mimeType": "text/plain"}})
    d._note_request(t, "Network.loadingFinished", {"requestId": "a", "timestamp": 1.25, "encodedDataLength": 42})
    d._note_request(t, "Network.requestWillBeSent", {"requestId": "b", "request": {"url": "https://x/b"}, "timestamp": 2.0})
    d._note_request(t, "Network.loadingFailed", {"requestId": "b", "timestamp": 2.5, "errorText": "net::ERR_FAILED"})
    assert t.requests["a"]["status"] == 500 and t.requests["a"]["ms"] == 250 and t.requests["a"]["bytes"] == 42
    assert t.requests["b"]["error"] == "net::ERR_FAILED"


def test_setup_extension_installs_a_host_that_ignores_chromes_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PD_NAME_GIVEN", "work")
    monkeypatch.delenv("PD_RUNTIME_DIR", raising=False)
    opts = SimpleNamespace(dry_run=False, browser_dir=str(tmp_path / "profile"))
    lines = setup.extension(opts)
    manifest = json.loads((tmp_path / "profile" / "NativeMessagingHosts" / "com.paddock.host.json").read_text())
    assert manifest["allowed_origins"] == [f"chrome-extension://{setup.EXTENSION_ID}/"]
    launcher = Path(manifest["path"]).read_text()
    if sys.platform == "win32":  # a .bat: Chrome runs it through cmd
        assert manifest["path"].endswith(".bat") and 'set "PD_NAME=work"' in launcher and 'set "PD_RUNTIME_DIR="' in launcher
    else:
        assert "export PD_NAME=work" in launcher and "unset " in launcher and "PD_RUNTIME_DIR" in launcher.split("\n")[1]
    assert (tmp_path / "home" / "extension" / "manifest.json").exists() and any("Load unpacked" in l for l in lines)


# --- second review ---


def test_quoted_values_with_comments_and_a_bom(tmp_path):
    f = tmp_path / "x.env"
    f.write_bytes("\ufeffSITE_URL=site.example\nSITE_PASSWORD=\"abc\"  # note\nMY_SITE_PIN='12 34'\n".encode())
    all_ = logins.logins(f)
    assert all_["site"] == {"url": "site.example", "password": "abc"} and all_["my_site"] == {"pin": "12 34"}
    assert logins.split("my_site.pin") == ("my_site", "pin") and logins.value("my_site.pin", f) == "12 34"


def test_rendered_workflows_always_parse():
    nasty = [{"do": "fill", "target": {"role": "textbox", "name": "From", "nth": 0}, "text": "C:\\Users\\me"},
             {"do": "fill", "target": {"role": "textbox", "name": "class", "nth": 0}, "text": 'say """hi"""\nthere'},
             {"do": "goto", "url": 'data:text/html,"""<x>\n'}]
    src = workflow.render("odd", nasty, tab='t1"""', url='https://x/"""')
    ast.parse(src)
    assert "p.v_from" in src and "p.v_class" in src


def test_the_logins_search_stops_at_the_repository(tmp_path, monkeypatch):
    monkeypatch.delenv("PD_SECRETS_FILE", raising=False)
    monkeypatch.setenv("PD_HOME", str(tmp_path / "pdhome"))
    (tmp_path / "paddock.env").write_text("X_PASSWORD=planted\n")  # above the repository
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    assert logins.find_file(tmp_path / "repo") is None
