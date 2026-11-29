import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from paddock import fast, setup, zygote


@pytest.mark.parametrize(("args", "tab"), [([], ""), (["t3"], "t3"), (["--tab", "t12"], "t12"), (["doctor"], None),
                                           (["t3", "x"], None), (["--debug-clicks"], None), (["tx"], None),
                                           (["@checkout"], "checkout"), (["--tab", "checkout"], "checkout"), (["@"], None)])
def test_only_plain_script_calls_take_the_fast_path(args, tab):
    assert fast._tab_arg(args) == tab


def test_client_and_zygote_agree_on_the_socket(monkeypatch, tmp_path):
    for k in ("PD_RUNTIME_DIR", "PD_TMP_DIR", "BH_RUNTIME_DIR", "BH_TMP_DIR", "PD_NAME", "BU_NAME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PD_HOME", str(tmp_path / "home"))
    from paddock import paths
    assert Path(fast.sock_path()) == paths.runtime_dir() / "pd-default.zygote.sock" == zygote.sock_path()
    monkeypatch.setenv("PD_RUNTIME_DIR", str(tmp_path / "rt"))
    monkeypatch.setenv("PD_NAME", "work")
    assert fast.sock_path() == str((tmp_path / "rt" / "pd-work.zygote.sock").resolve())


def test_a_named_local_daemon_takes_the_normal_path(monkeypatch):
    monkeypatch.setenv("PD_NAME", "gmail1375")
    monkeypatch.delenv("PD_CDP_URL", raising=False)
    monkeypatch.delenv("PD_CDP_WS", raising=False)
    assert fast._via_zygote("print(1)", "", []) is None


def _opts(**kw):
    return SimpleNamespace(**{"memory": True, "hook": True, "mcp": False, "alias": False, "dry_run": False, **kw})


def test_setup_claude_is_idempotent_and_keeps_the_persons_own_text(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "CLAUDE.md").write_text("# Mine\n\nKeep me.\n")
    (tmp_path / "settings.json").write_text(json.dumps({"theme": "dark", "hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "other"}]}]}}))
    setup.claude(_opts())
    setup.claude(_opts())
    memory = (tmp_path / "CLAUDE.md").read_text()
    assert memory.startswith("# Mine\n\nKeep me.") and memory.count(setup.START) == 1 and "browser harness" in memory
    settings = json.loads((tmp_path / "settings.json").read_text())
    commands = [h["command"] for g in settings["hooks"]["SessionEnd"] for h in g["hooks"]]
    assert settings["theme"] == "dark" and commands == ["other", setup.HOOK]
    assert (tmp_path / "skills" / "paddock" / "SKILL.md").read_text().startswith("---\nname: paddock")


def test_setup_dry_run_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    lines = setup.codex(_opts(dry_run=True))
    assert lines and not (tmp_path / "codex").exists()


def test_setup_leaves_invalid_settings_alone(tmp_path):
    bad = tmp_path / "settings.json"
    bad.write_text("{not json")
    assert setup._hook(bad, False).startswith("skipped") and bad.read_text() == "{not json"


def test_setup_leaves_stray_markers_and_odd_hooks_alone(tmp_path):
    f = tmp_path / "CLAUDE.md"
    f.write_text(f"mine\n{setup.END}\nkeep\n{setup.START}\nunterminated\n")
    setup._block(f, "rule", False)
    text = f.read_text()
    assert "mine" in text and "keep" in text and "unterminated" in text and text.endswith(f"{setup.START}\nrule\n{setup.END}\n")
    s = tmp_path / "settings.json"
    s.write_text(json.dumps({"hooks": None}))
    assert setup._hook(s, False).startswith("skipped") and json.loads(s.read_text()) == {"hooks": None}
