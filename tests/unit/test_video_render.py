import json

from paddock import video_render


def test_start_export_downloads_into_webm_directory(tmp_path, monkeypatch):
    recording = tmp_path / "recording"
    recording.mkdir()
    webm = tmp_path / "exports" / "video.webm"
    captured = {}

    def fake_run_harness(code, timeout=30):
        captured["code"] = code
        return {"preflight": {}, "clicks": [], "started": True}

    monkeypatch.setattr(video_render, "run_harness", fake_run_harness)

    video_render._start_export(recording, "http://127.0.0.1:9/video.html", webm)

    assert webm.parent.is_dir()
    line = next(l for l in captured["code"].splitlines() if l.startswith("cfg = "))
    cfg = eval(line[len("cfg = "):], {"json": json})  # the path is escaped twice in the code: compare values
    assert (cfg["downloadPath"], cfg["filename"]) == (str(webm.parent.resolve()), webm.name)
