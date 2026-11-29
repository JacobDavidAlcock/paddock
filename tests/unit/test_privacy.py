"""Paddock sends nothing off this machine: only the browser's own traffic leaves it.

These tests fail if a change (or a cherry-pick from upstream browser-harness) brings
back telemetry, update checks, cloud calls or any other non-loopback connection."""
import io
import re
import socket
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
SOURCES = sorted(p for p in SRC.rglob("*.py") if "egg-info" not in str(p))

# URL literals that may appear in source: loopback, the CDP endpoint template, and
# text that is only printed for the person to read (never fetched by Paddock).
ALLOWED_URL = re.compile(
    r"^(https?|wss?)://("
    r"127\.0\.0\.1|localhost|\{host\}"
    r"|example\.com"  # help text
    r"|github\.com/browser-use/browser-harness/"  # doctor --fix-snap prints this doc link
    r"|dl\.google\.com/linux/direct/"  # doctor --fix-snap prints this install command
    r")"
)
FORBIDDEN = ("posthog", "fetch_use", "browser-use.com", "pypi.org", "telemetry", "BROWSER_USE_API_KEY")


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.relative_to(SRC)))
def test_source_has_only_local_urls(path):
    text = path.read_text(encoding="utf-8")
    bad = [u for u in re.findall(r"(?:https?|wss?)://[^\s\"'`)<>]+", text) if not ALLOWED_URL.match(u)]
    assert not bad, f"{path.name} names non-local URLs: {bad}"


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.relative_to(SRC)))
def test_source_has_no_phone_home_code(path):
    text = path.read_text(encoding="utf-8").lower()
    found = [word for word in FORBIDDEN if word.lower() in text]
    assert not found, f"{path.name} mentions {found}"


@pytest.fixture
def loopback_only(monkeypatch):
    """Any connect() to a non-loopback address fails the test."""
    real_connect = socket.socket.connect
    attempts = []

    def guarded(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0]
            if host not in ("127.0.0.1", "::1", "localhost"):
                attempts.append(address)
                raise AssertionError(f"non-loopback connection attempted: {address}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    yield attempts
    assert not attempts


def test_cli_commands_make_no_outside_connections(loopback_only, monkeypatch, tmp_path):
    monkeypatch.setenv("PD_HOME", str(tmp_path))
    from paddock import run

    for argv in (["paddock", "--help"], ["paddock", "--version"], ["paddock", "skill"]):
        with patch.object(sys, "argv", argv), patch("sys.stdout", io.StringIO()):
            try:
                run.main()
            except SystemExit:
                pass
    with patch.object(sys, "argv", ["paddock", "doctor"]), patch("sys.stdout", io.StringIO()), \
         patch("paddock.admin._chrome_running", return_value=False):
        with pytest.raises(SystemExit):
            run.main()
