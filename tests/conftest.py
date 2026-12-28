import base64
import io

import pytest
from PIL import Image


def make_png(width, height):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


@pytest.fixture
def fake_png():
    return make_png


@pytest.fixture(autouse=True)
def _runtime_in_tmp(tmp_path, monkeypatch):
    """Tests must never write or sweep the real runtime dir."""
    from paddock import _ipc, daemon
    monkeypatch.setattr(daemon, "STATE", tmp_path / "owners.json")
    monkeypatch.setattr(daemon, "LOG", str(tmp_path / "daemon.log"))  # not the real daemon's log
    monkeypatch.setattr(_ipc, "_RUNTIME", tmp_path)
    # Daemons the tests spawn (integration tests) read the dir from the env: without it they listen in the real
    # runtime dir while this process pings tmp_path, so ensure_daemon() never sees them come up.
    monkeypatch.setenv("PD_RUNTIME_DIR", str(tmp_path))
    # A cold run starts a warm zygote that outlives the test by an hour; integration tests drop PD_* and get theirs.
    monkeypatch.setenv("PD_ZYGOTE", "0")
    monkeypatch.setenv("PD_NOTIFY", "0")  # no pop-ups or notifications on the screen of whoever runs the tests
    monkeypatch.delenv("CLAUDE_CODE_CHILD_SESSION", raising=False)  # tests may themselves run inside a sub-agent


