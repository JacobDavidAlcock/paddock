"""Replays of agent tabs: what the page looked like and did, step by step (rrweb, recorded locally).

The daemon records each active agent tab in the harness's isolated world (pages cannot see it; every
input's value is masked) into ~/.config/paddock/tmp/replays/<date>/<tab>-<target>.jsonl, kept PD_REPLAY_DAYS (default 3).
`paddock replay t3` builds a self-contained HTML player from those files."""
import json, sys, time
from importlib import resources

from . import paths


def files(tab, days=None):
    """The replay files for tab handle `tab`, oldest first."""
    root = paths.tmp_dir() / "replays"
    found = sorted(root.glob(f"*/{tab}-*.jsonl"), key=lambda p: p.stat().st_mtime) if root.is_dir() else []
    if found:  # one tab: the browser tab behind the newest file (a handle names one tab, but stay safe)
        target = found[-1].stem.split("-", 1)[1]
        found = sorted((p for p in found if p.stem.endswith("-" + target)), key=lambda p: (p.parent.name, p.name))
    return found[-days:] if days else found


def events(tab):
    out = []
    for f in files(tab):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    # A replay starts at rrweb's Meta event (type 4), which comes right before each document's full snapshot.
    first = next((i for i, e in enumerate(out) if e.get("type") == 4), 0)
    out = out[first:]
    return out


def html(tab, evts=None):
    """A self-contained page that plays the tab's replay (no network: player and events inline)."""
    evts = events(tab) if evts is None else evts
    vendor = resources.files("paddock").joinpath("vendor/rrweb")
    player = vendor.joinpath("player.min.js").read_text(encoding="utf-8")
    css = vendor.joinpath("player.css").read_text(encoding="utf-8")
    data = json.dumps(evts, separators=(",", ":")).replace("<", "\\u003c")  # nothing in the data can end the script
    if len(evts) < 2:
        body = f"<p class=empty>No replay for {tab} yet: agent tabs are recorded while they are in use.</p>"
        script = ""
    else:
        body = "<div id=player></div>"
        script = (f"<script>{player}</script><script>const events = {data};\n"
                  "new rrwebPlayer({target: document.getElementById('player'), props: {events, autoPlay: false, "
                  "width: Math.min(1100, innerWidth - 48), height: Math.min(680, innerHeight - 160), showWarning: false}});</script>")
    return (f"<!doctype html><html><head><meta charset=utf-8><title>Replay {tab} · Paddock</title><style>{css}"
            "body{margin:0;padding:24px;background:#fbfbfa;font:14px -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;color:#1d1d1f}"
            "h1{font-size:18px;font-weight:650;margin:0 0 16px}.empty{color:#6e6e73}"
            "@media (prefers-color-scheme:dark){body{background:#111113;color:#f2f2f3}}</style></head>"
            f"<body><h1>Replay · {tab}</h1>{body}{script}</body></html>")


def run_cli(args):
    tab = next((a for a in args if a[:1] == "t" and a[1:].isdigit()), None)
    if not tab:
        print("usage: paddock replay t3 [-o FILE] [--open]", file=sys.stderr)
        return 2
    out = args[args.index("-o") + 1] if "-o" in args else str(paths.tmp_dir() / f"replay-{tab}-{int(time.time())}.html")
    page = html(tab)
    with open(out, "w", encoding="utf-8") as f:
        f.write(page)
    print(out)
    if "--open" in args:
        import webbrowser
        webbrowser.open("file://" + out)
    return 0
