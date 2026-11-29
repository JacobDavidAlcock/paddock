import os
import sys
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest

from paddock import run


def test_stdin_executes_code():
    stdout = StringIO()
    fake_stdin = StringIO("print('hello from stdin')")

    with patch.object(sys, "argv", ["paddock"]), \
         patch("paddock.run.ensure_daemon"), \
         patch("sys.stdin", fake_stdin), \
         patch("sys.stdout", stdout):
        run.main()

    assert stdout.getvalue().strip() == "hello from stdin"


def test_require_existing_daemon_never_auto_starts(monkeypatch):
    monkeypatch.setenv("PD_REQUIRE_EXISTING_DAEMON", "1")
    with patch.object(sys, "argv", ["paddock"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("paddock.run.require_existing_daemon") as mock_require, \
         patch("paddock.run.ensure_daemon") as mock_ensure:
        run.main()

    mock_require.assert_called_once_with()
    mock_ensure.assert_not_called()


def test_c_flag_is_rejected():
    with patch.object(sys, "argv", ["paddock", "-c", "print('old path')"]), \
         patch("sys.stdin", StringIO("print('ignored')")):
        try:
            run.main()
        except SystemExit as e:
            assert "paddock <<'PY'" in str(e)
        else:
            raise AssertionError("-c should be rejected")


def test_no_args_interactive_stdin_prints_usage():
    fake_stdin = StringIO("")
    fake_stdin.isatty = lambda: True

    with patch.object(sys, "argv", ["paddock"]), \
         patch("sys.stdin", fake_stdin):
        try:
            run.main()
        except SystemExit as e:
            assert "paddock <<'PY'" in str(e)
        else:
            raise AssertionError("interactive no-args invocation should exit with usage")


def test_no_args_empty_stdin_prints_usage():
    with patch.object(sys, "argv", ["paddock"]), \
         patch("sys.stdin", StringIO("")):
        try:
            run.main()
        except SystemExit as e:
            assert "paddock <<'PY'" in str(e)
        else:
            raise AssertionError("empty stdin should exit with usage")



def test_cli_doctor_fix_snap_invokes_guide():
    with patch.object(sys, "argv", ["paddock", "doctor", "--fix-snap"]), \
         patch("paddock.run.run_doctor_fix_snap", return_value=0) as m:
        with pytest.raises(SystemExit) as ei:
            run.main()
    assert ei.value.code == 0
    m.assert_called_once()


def test_cli_doctor_rejects_unknown_flags():
    err = StringIO()
    with patch.object(sys, "argv", ["paddock", "doctor", "--bogus"]), patch("sys.stderr", err):
        with pytest.raises(SystemExit) as ei:
            run.main()
    assert ei.value.code == 2
    assert "usage" in err.getvalue().lower()



def test_prog_names_the_wrapping_cli(monkeypatch):
    monkeypatch.setenv("PD_CLI_NAME", "")  # restored after the test: main(prog=...) sets it
    stdout, stderr = StringIO(), StringIO()
    with patch.object(sys, "argv", ["browser-use", "--help"]), patch("sys.stdout", stdout):
        run.main(prog="browser-use")
    assert "browser-use --doctor" in stdout.getvalue() and "paddock" not in stdout.getvalue()
    with patch.object(sys, "argv", ["browser-use", "skill", "x"]), patch("sys.stderr", stderr), \
         pytest.raises(SystemExit):
        run.main(prog="browser-use")
    assert stderr.getvalue() == "usage: browser-use skill\n"
    with patch.object(sys, "argv", ["browser-use", "doctor", "--fix-snap"]), patch("sys.stdout", stdout), \
         pytest.raises(SystemExit):
        run.main(prog="browser-use")
    assert "browser-use doctor --fix-snap" in stdout.getvalue()


def test_without_prog_the_name_is_paddock(monkeypatch):
    monkeypatch.setenv("PD_CLI_NAME", "")  # restored after the test: main(prog=...) sets it
    stdout = StringIO()
    with patch.object(sys, "argv", ["paddock", "--help"]), patch("sys.stdout", stdout):
        run.main()
    assert stdout.getvalue() == run.HELP + "\n"



def test_named_local_daemon_becomes_an_owner_when_no_such_daemon_exists(monkeypatch, capsys):
    from paddock import run as run_mod
    monkeypatch.setenv("PD_NAME", "gmail1375")
    for k in ("PD_OWNER", "PD_CDP_URL", "PD_CDP_WS", "PD_REQUIRE_EXISTING_DAEMON", "PD_NAMED_LOCAL_DAEMON"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(run_mod._ipc, "ping", lambda name, timeout=1.0: False)

    assert run_mod._alias_named_local_daemon_to_owner() is True
    assert os.environ["PD_NAME"] == "default"
    assert os.environ["PD_OWNER"] == "gmail1375"
    assert capsys.readouterr().err == ""  # said when a script runs, not on import


def test_owner_notice_only_when_a_script_runs_and_under_the_cli_name(monkeypatch, capsys):
    """A host CLI (browser-use) imports run.py for help and doctor too: those print nothing extra, and the
    notice names the command the user typed."""
    monkeypatch.setattr(run, "_owner_alias", "gmail1375")
    monkeypatch.setenv("PD_OWNER", "gmail1375")
    monkeypatch.setenv("PD_CLI_NAME", "")
    with patch.object(sys, "argv", ["x", "--help"]), patch("sys.stdout", StringIO()):
        run.main(prog="browser-use")
    with patch.object(sys, "argv", ["x", "doctor", "--bogus"]), pytest.raises(SystemExit):
        run.main(prog="browser-use")
    assert capsys.readouterr().err == "usage: browser-use doctor [--fix-snap|--json [--require-existing-daemon]]\n"
    with patch.object(sys, "argv", ["x"]), patch("sys.stdin", StringIO("x = 1")), \
         patch("paddock.run.ensure_daemon"):
        run.main(prog="browser-use")
    assert capsys.readouterr().err.startswith("browser-use: PD_NAME=gmail1375 has no browser of its own")


def test_a_name_whose_remote_browser_ended_still_fails_closed(monkeypatch, tmp_path):
    """PD_NAME of a cloud daemon that timed out must keep raising remote-browser-ended, never drive local Chrome."""
    from paddock import run as run_mod
    monkeypatch.setenv("PD_NAME", "r7k2")
    for k in ("PD_OWNER", "PD_CDP_URL", "PD_CDP_WS", "PD_REQUIRE_EXISTING_DAEMON", "PD_NAMED_LOCAL_DAEMON"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(run_mod._ipc, "ping", lambda name, timeout=1.0: False)
    monkeypatch.setattr(run_mod._ipc, "read_remote_marker", lambda name: {"kind": "cloud"} if name == "r7k2" else None)

    assert run_mod._alias_named_local_daemon_to_owner() is False
    assert os.environ["PD_NAME"] == "r7k2" and "PD_OWNER" not in os.environ


def test_named_daemon_keeps_its_name_when_it_is_alive_or_remote(monkeypatch):
    from paddock import run as run_mod
    monkeypatch.setenv("PD_NAME", "r7k2")
    monkeypatch.delenv("PD_OWNER", raising=False)
    monkeypatch.setattr(run_mod._ipc, "ping", lambda name, timeout=1.0: True)
    assert run_mod._alias_named_local_daemon_to_owner() is False
    assert os.environ["PD_NAME"] == "r7k2" and "PD_OWNER" not in os.environ

    monkeypatch.setattr(run_mod._ipc, "ping", lambda name, timeout=1.0: False)
    monkeypatch.setenv("PD_CDP_URL", "http://127.0.0.1:9333")
    assert run_mod._alias_named_local_daemon_to_owner() is False
    monkeypatch.delenv("PD_CDP_URL")
    monkeypatch.setenv("PD_NAMED_LOCAL_DAEMON", "1")
    assert run_mod._alias_named_local_daemon_to_owner() is False
    assert os.environ["PD_NAME"] == "r7k2"


def test_every_module_compiles():
    """Some modules are only imported by one subcommand (checks.py by check-throttle): a syntax error there
    would pass every other unit test."""
    import pathlib
    for f in pathlib.Path(run.__file__).parent.glob("*.py"):
        compile(f.read_text(encoding="utf-8"), str(f), "exec")
