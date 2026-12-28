"""`paddock watch`: see what every agent is doing in your browser, and step in.

A small page on 127.0.0.1 with a random token in its URL. It shows each agent tab live (a screencast that runs
only while the page is open, and sends a frame only when the tab repaints), the
questions agents are waiting on, and recent actions; you can answer, take over, pause or close.
Nothing leaves the machine: it talks to the local daemon over its socket."""
import base64, json, os, secrets, socket, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import _ipc as ipc
from . import paths

NAME = os.environ.get("PD_NAME", "default")


def daemon(req, timeout=10.0):
    """One request to the daemon, as the person (pauses and gates do not apply)."""
    c, token = ipc.connect(NAME, timeout=2.0)
    try:
        c.settimeout(timeout)
        return ipc.request(c, token, {"owner": "person", "person": True, **req})
    finally:
        c.close()


def url_file(name=NAME):
    return ipc._RUNTIME / f"pd-{name}.watch"


def watch_url(name=NAME):
    """The running dashboard's URL, for messages that send the person there; None if it is not running."""
    try:
        url = url_file(name).read_text().strip()
        socket.create_connection(("127.0.0.1", urlparse(url).port or 0), timeout=0.5).close()  # killed: its file stays
        return url
    except (OSError, ValueError):
        return None


def state(activity=0):
    """Tabs with each one's last action; with `activity`, also the newest that many actions, newest first."""
    me = f"http://127.0.0.1:{Handler.port}/"
    every = daemon({"meta": "tabs"}).get("tabs", [])
    tabs = [t for t in every if not t["url"].startswith(me)]  # not this dashboard
    hidden = {t["tab"] for t in every} - {t["tab"] for t in tabs}
    limit = max(60, activity + 1)  # one past the page: there is more when it comes back
    while True:  # this dashboard's own tab is left out, so widen the window until a page is full or history ends
        raw = daemon({"meta": "journal", "tab": None, "limit": limit}).get("journal", [])
        journal = [e for e in raw if e["tab"] not in hidden]
        if len(journal) > activity or len(raw) < limit or limit >= 1000:
            break
        limit = min(limit * 2, 1000)
    last = {}
    for e in journal:
        last[e["tab"]] = e
    for t in tabs:
        if t["tab"] in last:
            t["last"] = last[t["tab"]]
    newest = journal[::-1]
    return {"tabs": tabs, "journal": newest[:activity], "latest": newest[:1], "more": len(newest) > activity,
            "now": time.time(), "name": NAME}


ACTIONS = {
    "answer": lambda b: daemon({"meta": "answer", "tab": b["tab"], "answer": b.get("answer", "done"), "note": b.get("note", ""),
                                "ask": b.get("ask"), "via": "dashboard"}),
    "here": lambda b: daemon({"meta": "dashboard", "url": f"http://127.0.0.1:{Handler.port}/"}),
    "pause": lambda b: daemon({"meta": "pause", "tab": b["tab"]}),
    "resume": lambda b: daemon({"meta": "resume", "tab": b["tab"]}),
    "takeover": lambda b: daemon({"meta": "pause", "tab": b["tab"], "activate": True}),
    "show": lambda b: daemon({"meta": "show", "tab": b["tab"]}),
    "close": lambda b: daemon({"meta": "close_tab", "tab": b["tab"], "target": b["tab"]}),
}


class Handler(BaseHTTPRequestHandler):
    token = ""
    port = 0

    def log_message(self, *a):
        pass

    def _allowed(self):
        """Only this machine's browser, only with the token: a web page cannot drive the dashboard."""
        host = (self.headers.get("Host") or "").lower()
        if host not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            return False
        if self.command == "POST":
            origin = self.headers.get("Origin")
            if origin and origin not in (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"):
                return False
        given = self.headers.get("X-Paddock-Token") or (parse_qs(urlparse(self.path).query).get("t") or [""])[0]
        return secrets.compare_digest(given, self.token)

    def _send(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if kind.startswith("text/html"):
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob: data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        try:
            if path == "/":
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            if path == "/api/state":
                return self._send(200, state(int((parse_qs(urlparse(self.path).query).get("activity") or ["0"])[0])))
            if path.startswith("/replay/"):
                from . import replay
                tab = path.rsplit("/", 1)[1]
                if not (tab[:1] == "t" and tab[1:].isdigit()):
                    return self._send(404, {"error": "no such tab"})
                return self._send(200, replay.html(tab).encode(), "text/html; charset=utf-8")
            if path == "/api/live":
                return self._live(parse_qs(urlparse(self.path).query))
        except (OSError, ValueError) as e:
            return self._send(503, {"error": f"daemon unreachable: {e}"})
        self._send(404, {"error": "not found"})

    def _live(self, q):
        """Live view of several tabs in one response, for as long as the page keeps it open: each frame is
        `<tab> <length>\\n` then the JPEG. One stream for the whole grid: a browser opens only 6 connections a host."""
        tabs = [t for t in (q.get("tabs") or [""])[0].split(",") if t][:32]
        width, fps = int((q.get("w") or ["480"])[0]), int((q.get("fps") or ["5"])[0])
        viewer = secrets.token_hex(6)

        def lease(on):  # the daemon screencasts a tab only while a viewer's lease on it runs
            for tab in tabs:
                daemon({"meta": "live", "tab": tab, "watch": viewer, "on": on, "width": width, "fps": fps, "lease": 10})

        lease(True)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        after, renewed, wrote = {t: 0 for t in tabs}, time.monotonic(), time.monotonic()
        try:
            while True:
                if time.monotonic() - renewed > 3:
                    lease(True)
                    renewed = time.monotonic()
                out = b""
                for tab, f in daemon({"meta": "frame", "after": after, "wait": 2}).get("frames", {}).items():
                    if tab in after:
                        after[tab] = f["n"]
                        jpeg = base64.b64decode(f["data"])
                        out += f"{tab} {len(jpeg)}\n".encode() + jpeg
                if not out and time.monotonic() - wrote > 5:
                    out = b"\n"  # nothing changed: a keep-alive, so a closed page shows up as a failed write
                if out:
                    self.wfile.write(out)
                    self.wfile.flush()
                    wrote = time.monotonic()
        except (OSError, ValueError):
            pass  # the page closed the stream, or the daemon went away
        finally:
            try:
                lease(False)
            except (OSError, ValueError):
                pass

    def do_POST(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        action = urlparse(self.path).path.rsplit("/", 1)[-1]
        if action not in ACTIONS:
            return self._send(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 65536)) or b"{}")
            r = ACTIONS[action](body)
        except (OSError, ValueError, KeyError) as e:
            return self._send(400, {"error": str(e)})
        self._send(200 if "error" not in r else 409, r)


def serve(port=None, open_browser=True):
    try:
        daemon({"meta": "ping"})
    except OSError:
        sys.exit("paddock watch: no paddock daemon is running yet. Run any paddock command first.")
    port = int(port if port is not None else os.environ.get("PD_WATCH_PORT", 9339))
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)  # the usual port is taken: any free one
    Handler.port = server.server_address[1]
    Handler.token = secrets.token_urlsafe(18)
    url = f"http://127.0.0.1:{Handler.port}/?t={Handler.token}"
    f = url_file()
    f.write_text(url)
    os.chmod(f, 0o600)
    print(f"paddock watch: {url}", flush=True)
    if open_browser:
        import webbrowser
        threading.Timer(0.3, lambda: webbrowser.open(url, new=2)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if f.read_text().strip() == url:
                f.unlink()
        except OSError:
            pass


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Paddock</title>
<link rel="icon" href="data:image/png;base64,SULKY">
<script>try { const t = localStorage.getItem("pd-theme"); if (t) document.documentElement.dataset.theme = t; } catch {}</script>
<style>
/* Paddock: a racecard for your agents. Each agent wears a cloth: its tab handle on the colour of its Chrome tab
   group (the extension's hash, so the dashboard and the tab strip agree). Everything else is neutral; colour is for
   state. Contrast (WCAG): ink/paper 15.6, muted/panel 5.9, amber 4.8, green 5.1, red 5.5; dark: 16.0, 6.7, 9.4, 8.8,
   6.7; every cloth's text 4.5 or more. */
:root{--paper:oklch(0.982 0.004 80);--panel:oklch(0.995 0.002 80);--ink:oklch(0.24 0.012 70);--muted:oklch(0.5 0.012 70);
  --line:oklch(0.9 0.006 80);--hover:oklch(0.955 0.005 80);--shot:oklch(0.93 0.005 80);--amber:oklch(0.56 0.13 62);
  --amber-soft:oklch(0.96 0.04 85);--green:oklch(0.52 0.13 150);--red:oklch(0.54 0.19 27);--on-ink:oklch(0.99 0.002 80);
  --num:"Bahnschrift","DIN Alternate","DIN Next","Roboto Condensed",ui-sans-serif,system-ui,sans-serif;
  --c-blue:#1a73e8;--c-green:#188038;--c-purple:#a142f4;--c-cyan:#007b83;--c-orange:#fa903e;--c-pink:#d01884;--c-yellow:#f9ab00;--c-red:#d93025;
  --c-ink:#ffffff;--c-ink-light:#241f1a;color-scheme:light}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--paper:oklch(0.17 0.006 80);--panel:oklch(0.205 0.007 80);--ink:oklch(0.94 0.006 80);
  --muted:oklch(0.7 0.01 80);--line:oklch(0.29 0.008 80);--hover:oklch(0.25 0.008 80);--shot:oklch(0.24 0.007 80);
  --amber:oklch(0.8 0.13 75);--amber-soft:oklch(0.25 0.035 75);--green:oklch(0.76 0.15 150);--red:oklch(0.72 0.16 27);
  --on-ink:oklch(0.17 0.006 80);--c-blue:#8ab4f8;--c-green:#81c995;--c-purple:#c58af9;--c-cyan:#78d9ec;--c-orange:#fcad70;
  --c-pink:#ff8bcb;--c-yellow:#fdd663;--c-red:#f28b82;--c-ink:#1c1a17;--c-ink-light:#1c1a17;color-scheme:dark}}
:root[data-theme=dark]{--paper:oklch(0.17 0.006 80);--panel:oklch(0.205 0.007 80);--ink:oklch(0.94 0.006 80);
  --muted:oklch(0.7 0.01 80);--line:oklch(0.29 0.008 80);--hover:oklch(0.25 0.008 80);--shot:oklch(0.24 0.007 80);
  --amber:oklch(0.8 0.13 75);--amber-soft:oklch(0.25 0.035 75);--green:oklch(0.76 0.15 150);--red:oklch(0.72 0.16 27);
  --on-ink:oklch(0.17 0.006 80);--c-blue:#8ab4f8;--c-green:#81c995;--c-purple:#c58af9;--c-cyan:#78d9ec;--c-orange:#fcad70;
  --c-pink:#ff8bcb;--c-yellow:#fdd663;--c-red:#f28b82;--c-ink:#1c1a17;--c-ink-light:#1c1a17;color-scheme:dark}
*{box-sizing:border-box}
html,body{margin:0;background:var(--paper);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI Variable Text","Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:1180px;margin:0 auto;padding:24px 24px 64px}
header{display:flex;align-items:center;gap:14px;padding-bottom:16px;border-bottom:1px solid var(--line)}
h1{font:600 19px/1 var(--num);letter-spacing:.01em;margin:0}
.sub{color:var(--muted);font-size:13px}
h2{font-size:13px;font-weight:600;margin:28px 0 10px;display:flex;gap:8px;align-items:baseline}
h2 .n{color:var(--muted);font:500 13px var(--num);font-variant-numeric:tabular-nums}
.cloth{display:inline-block;text-align:center;min-width:30px;height:20px;padding:0 6px;border-radius:4px;font:600 12.5px/20px var(--num);
  letter-spacing:.02em;font-variant-numeric:tabular-nums;color:var(--c-ink);background:var(--c-blue);flex:none}
.cloth.blue{background:var(--c-blue)}.cloth.green{background:var(--c-green)}.cloth.purple{background:var(--c-purple)}
.cloth.cyan{background:var(--c-cyan)}.cloth.pink{background:var(--c-pink)}.cloth.red{background:var(--c-red)}
.cloth.orange{background:var(--c-orange);color:var(--c-ink-light)}.cloth.yellow{background:var(--c-yellow);color:var(--c-ink-light)}
.state{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;color:var(--muted);white-space:nowrap}
.state i{width:7px;height:7px;border-radius:50%;background:currentColor;flex:none}
.state.live{color:var(--green)}.state.need{color:var(--amber)}.state.paused{color:var(--amber)}.state.err{color:var(--red)}
.state.paused i{border-radius:1px}.state.need i{border-radius:1px;transform:rotate(45deg)}
button{font:inherit;font-size:13px;font-weight:550;border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:7px;
  padding:6px 12px;cursor:pointer;transition:background .15s,border-color .15s,color .15s}
button:hover{border-color:var(--muted)}button:focus-visible,input:focus-visible,.shot:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
button.primary{background:var(--ink);border-color:var(--ink);color:var(--on-ink)}button.primary:hover{opacity:.88}
button.ghost{border-color:transparent;background:transparent;color:var(--muted);padding:5px 8px;font-weight:500}
#theme{margin-left:auto;padding:6px;display:grid;place-items:center}#theme svg{width:16px;height:16px;display:block}
button.ghost:hover{color:var(--ink);background:var(--hover)}button.danger:hover{color:var(--red)}
.ask{background:var(--amber-soft);border:1px solid color-mix(in oklch,var(--amber) 35%,transparent);border-radius:10px;padding:12px 14px;
  display:flex;gap:12px;align-items:center;margin-bottom:8px}
.ask .msg{flex:1;min-width:0}.ask .q{font-size:15px;font-weight:600}.ask .who{color:var(--muted);font-size:12.5px;margin-top:2px;display:flex;gap:8px;align-items:center}
.ask input{border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:7px;padding:6px 10px;font:inherit;font-size:13px;width:170px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden;display:flex;flex-direction:column}
.card.asking{border-color:color-mix(in oklch,var(--amber) 55%,transparent)}
.shot{aspect-ratio:16/10;background:var(--shot);position:relative;overflow:hidden;cursor:zoom-in;border-bottom:1px solid var(--line)}
.shot img{width:100%;height:100%;object-fit:cover;object-position:top left;display:block}.shot img[src=""]{visibility:hidden}
.shot .flag{position:absolute;left:10px;top:10px;background:var(--panel);color:var(--amber);border-radius:5px;padding:2px 8px;font-size:12px;font-weight:600}
.body{padding:10px 12px 8px;display:flex;flex-direction:column;gap:4px;flex:1}
.top{display:flex;align-items:center;gap:8px;min-width:0}.title{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;min-width:0}
.meta,.last{font-size:12.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.last{color:var(--ink)}.last.err{color:var(--red)}.last time{color:var(--muted);font-family:var(--num);font-variant-numeric:tabular-nums}
.actions{display:flex;gap:2px;padding:4px 6px 6px}
.empty{border:1px dashed var(--line);border-radius:10px;padding:36px;text-align:center;color:var(--muted)}
code{font:12.5px ui-monospace,"Cascadia Mono",Consolas,monospace;background:var(--hover);border-radius:5px;padding:1px 6px;color:var(--ink)}
.feed{border-top:1px solid var(--line)}
.row{display:grid;grid-template-columns:64px auto 1fr 56px;gap:12px;padding:7px 2px;border-bottom:1px solid var(--line);font-size:13px;align-items:center}
.row .t,.row .ms{color:var(--muted);font:13px var(--num);font-variant-numeric:tabular-nums}.row .ms{text-align:right}
.row .what{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.row.err .what{color:var(--red);white-space:normal}
details{margin-top:24px}summary{cursor:pointer;color:var(--muted);font-size:13px}
#activity{margin-top:28px}#activity summary{list-style:none;display:flex;align-items:baseline;gap:10px;padding:4px 0;color:var(--ink)}
#activity summary::-webkit-details-marker{display:none}#activity summary h2{margin:0}
#activity summary::before{content:"";width:6px;height:6px;border:solid var(--muted);border-width:0 1.5px 1.5px 0;transform:translate(0,-2px) rotate(-45deg);transition:transform .15s}
#activity[open] summary::before{transform:translate(0,-4px) rotate(45deg)}#activity[open] .peek{display:none}
.peek{color:var(--muted);font-size:12.5px;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;gap:8px;align-items:center}
#activity .feed{margin-top:10px}.more{color:var(--muted);font-size:12.5px;text-align:center;padding:14px 0}
.others{margin-top:8px;display:flex;flex-direction:column;gap:4px}.other{display:flex;gap:10px;align-items:center;font-size:13px}.other span{color:var(--muted)}
.off{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:var(--red);color:#fff;border-radius:8px;padding:8px 14px;font-size:13px;display:none}
.big{position:fixed;inset:0;background:color-mix(in oklch,var(--paper) 55%,black 45%);display:none;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:24px;z-index:10}
.big.open{display:flex}.big img{width:min(1100px,100%);height:auto;max-height:calc(100vh - 100px);object-fit:contain;border-radius:8px;background:var(--panel);border:1px solid var(--line)}
.big img[src=""]{min-width:min(640px,100%);min-height:360px}
.bigbar{display:flex;align-items:center;gap:10px;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:5px 6px 5px 10px;font-size:13px}
@media (max-width:640px){main{padding:16px 16px 48px}.ask{flex-wrap:wrap}.ask .msg{flex-basis:100%}.ask input{flex:1;width:auto}.row{grid-template-columns:56px auto 1fr}.row .ms{display:none}}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body><main>
<header><h1>Paddock</h1><span class="sub" id="status">connecting…</span>
<button class="ghost" id="theme" onclick="toggleTheme()"></button></header>
<section id="asks"></section>
<h2>Agents <span class="n" id="agentsN"></span></h2><div id="agents" class="grid"></div>
<details id="othersBox"><summary id="othersSum"></summary><div id="others" class="others"></div></details>
<details id="activity"><summary><h2>Activity</h2><span class="peek" id="peek"></span></summary>
<div id="feed" class="feed"></div><div class="more" id="more"></div></details>
</main><div class="big" id="big" onclick="if (event.target === this) collapse()">
<div class="bigbar"><span id="bigTitle"></span><span class="state live"><i></i>live</span><button class="ghost" onclick="collapse()">Close (Esc)</button></div>
<img id="bigImg" alt="" src=""></div><div class="off" id="off">Lost contact with the daemon. Retrying…</div>
<script>
const TOKEN = new URLSearchParams(location.search).get("t") || "";
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const host = u => { if (!u || u === "about:blank") return "blank page"; try { const x = new URL(u); return x.protocol.startsWith("http") ? x.host + x.pathname.replace(/\/$/, "") : x.protocol.replace(":", "") + " page"; } catch { return u; } };
const ago = (now, at) => { const s = Math.max(0, Math.round(now - at)); return s < 5 ? "just now" : s < 60 ? s + "s ago" : s < 3600 ? Math.round(s / 60) + "m ago" : Math.round(s / 3600) + "h ago"; };
const clock = at => new Date(at * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
// Each action in plain words: what the agent did, not which protocol call it used.
const describe = e => {
  if (!e) return "";
  const w = e.what || "";
  switch (e.do) {
    case "Page.navigate": return "opened " + host(w);
    case "Input.dispatchMouseEvent": return "clicked";
    case "Input.insertText": return "typed " + w.replace(" chars", " characters");
    case "Input.dispatchKeyEvent": return "pressed " + (w.split(" ")[1] || "a key");
    case "Runtime.evaluate": return w === "snapshot" ? "looked at the page" : w.startsWith("ref ") ? "found " + w.split(" ")[1] : "ran a script";
    case "new_tab": return "opened a tab" + (w ? " (" + w + ")" : "");
    case "use_tab": return "took a tab";
    case "ask": return "asked you: " + (w.split("message=")[1] || "");
    case "answer": return "you answered";
    case "release_tabs": return "finished";
    case "close_tab": return "closed a tab";
    case "mark_tab": return "marked the tab";
    case "name_session": return "named itself " + w.replace("name=", "");
    case "Page.captureScreenshot": return "took a screenshot";
    default: return e.do.replace(/^\w+\./, "") + (w ? " " + w : "");
  }
};
async function api(path, body) {
  const r = await fetch(path, {method: body ? "POST" : "GET", headers: {"X-Paddock-Token": TOKEN, "Content-Type": "application/json"},
                               body: body ? JSON.stringify(body) : undefined});
  if (!r.ok && r.status !== 409) throw new Error(r.status);
  return r.headers.get("Content-Type")?.includes("json") ? r.json() : r.blob();
}
const act = (name, tab, extra) => api("/api/" + name, {tab, ...extra}).then(refresh);
// The question's id goes with the answer: if the agent asked something else meanwhile, the daemon refuses it.
const answer = (tab, kind, ask) => api("/api/answer", {tab, answer: kind, ask, note: $("note-" + tab).value}).then(r => {
  if (r && r.error) alert(r.error.startsWith("question-changed") ? "The question changed before you answered:\n\n" + r.error.split(": ").slice(1).join(": ") : r.error);
  refresh();
});
// Live view: the daemon streams a tab's frames only while this page shows it, and only when the page repaints.
// One stream carries the whole grid (`<tab> <length>\n` + JPEG): a browser opens only 6 connections to a host.
async function pump(tabs, w, fps, onFrame, signal) {
  const r = await fetch(`/api/live?tabs=${tabs.join(",")}&w=${w}&fps=${fps}`, {headers: {"X-Paddock-Token": TOKEN}, signal});
  if (!r.ok) throw new Error(r.status);
  const reader = r.body.getReader(), text = new TextDecoder();
  let buf = new Uint8Array(0);
  for (;;) {
    const {value, done} = await reader.read();
    if (done) return;
    const joined = new Uint8Array(buf.length + value.length);
    joined.set(buf); joined.set(value, buf.length); buf = joined;
    for (;;) {
      const nl = buf.indexOf(10);
      if (nl < 0) break;
      const [tab, len] = text.decode(buf.subarray(0, nl)).split(" ");
      if (!tab) { buf = buf.subarray(nl + 1); continue; }  // keep-alive
      if (buf.length < nl + 1 + +len) break;
      onFrame(tab, buf.slice(nl + 1, nl + 1 + +len));
      buf = buf.subarray(nl + 1 + +len);
    }
  }
}
const frameUrl = (old, bytes) => { if (old) URL.revokeObjectURL(old); return URL.createObjectURL(new Blob([bytes], {type: "image/jpeg"})); };
const thumbs = {};
let grid = {key: "", ctl: null};
function live(tabs) {  // keep one grid stream open for exactly these tabs; none while this page is hidden
  const key = document.hidden ? "" : tabs.join(",");
  if (key === grid.key) return;
  grid.ctl?.abort();
  grid = {key, ctl: key ? new AbortController() : null};
  if (!key) return;
  const ctl = grid.ctl;
  pump(tabs, 480, 5, (tab, bytes) => {
    thumbs[tab] = frameUrl(thumbs[tab], bytes);
    const img = document.querySelector(`img[data-tab="${tab}"]`);
    if (img) img.src = thumbs[tab];
  }, ctl.signal).catch(() => {}).finally(() => { if (grid.ctl === ctl) grid.key = ""; });  // the next refresh reopens it
}
let big = {tab: null, ctl: null, url: null};
function expand(tab) {
  collapse();
  big = {tab, ctl: new AbortController(), url: null};
  $("bigTitle").innerHTML = cloth(tab, keys[tab] || "agent");
  $("big").classList.add("open");
  const mine = big;
  pump([tab], 1024, 12, (_, bytes) => { if (big === mine) $("bigImg").src = big.url = frameUrl(big.url, bytes); }, mine.ctl.signal).catch(() => {});
}
function collapse() {
  big.ctl?.abort();
  if (big.url) URL.revokeObjectURL(big.url);
  big = {tab: null, ctl: null, url: null};
  $("bigImg").src = "";
  $("big").classList.remove("open");
}
document.addEventListener("keydown", e => { if (e.key === "Escape") collapse(); });
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { live([]); if (big.tab) { const tab = big.tab; collapse(); big.resume = tab; } }
  else { here(); refresh(); if (big.resume) expand(big.resume); }
});
// An agent's colour: the extension's hash of the same key, so a card matches its tab group in Chrome.
const COLORS = ["blue", "green", "purple", "cyan", "orange", "pink", "yellow", "red"];
const keyOf = t => t.label || t.task || t.name || "agent";
const colorOf = key => { let h = 0; for (const c of key) h = (h * 31 + c.charCodeAt(0)) >>> 0; return COLORS[h % COLORS.length]; };
const cloth = (tab, key) => `<span class="cloth ${colorOf(key)}" title="${esc(key)}">${esc(tab)}</span>`;
let keys = {};  // tab -> its agent's key, for the activity feed and the enlarged view
function stateOf(t, now) {
  if (t.ask) return ["need", t.ask.kind === "approve" ? "needs approval" : "needs you"];
  if (t.paused) return ["paused", "paused"];
  if (t.last && t.last.error) return ["err", "error"];
  return t.last && now - t.last.at < 30 ? ["live", "working"] : ["", "idle"];
}
function render(s) {
  // In handle order: the daemon lists tabs by recent use, and cards that swap places are hard to follow.
  const byHandle = (x, y) => x.tab.slice(1) - y.tab.slice(1);
  const now = s.now, held = s.tabs.filter(t => t.held).sort(byHandle), others = s.tabs.filter(t => !t.held && t.url.startsWith("http"));
  const asks = s.tabs.filter(t => t.ask);
  keys = Object.fromEntries(s.tabs.map(t => [t.tab, keyOf(t)]));
  const activeN = held.filter(t => t.last && now - t.last.at < 30).length;
  $("status").innerHTML = !held.length ? "no agents" : `<span class="state ${asks.length ? "need" : activeN ? "live" : ""}"><i></i>${
    asks.length ? asks.length + " waiting for you" : activeN ? activeN + " working" : "all idle"}</span>`;
  $("agentsN").textContent = held.length || "";
  $("asks").innerHTML = asks.length ? "<h2>Needs you</h2>" + asks.map(t => `
    <div class="ask"><div class="msg"><div class="q">${esc(t.ask.message)}</div>
      <div class="who">${cloth(t.tab, keyOf(t))}${esc(t.label || "An agent")} · ${esc(host(t.url))}</div></div>
      <input placeholder="Note (optional)" id="note-${t.tab}" aria-label="Note for ${esc(t.tab)}">
      <button class="ghost" onclick="act('show','${t.tab}')">Open tab</button>
      ${t.ask.kind === "approve"
        ? `<button class="danger" onclick="answer('${t.tab}','deny','${esc(t.ask.id)}')">Deny</button>
           <button class="primary" onclick="answer('${t.tab}','approve','${esc(t.ask.id)}')">Approve</button>`
        : `<button class="primary" onclick="answer('${t.tab}','done','${esc(t.ask.id)}')">Done</button>`}
    </div>`).join("") : "";
  const keep = new Set();
  $("agents").innerHTML = held.length ? held.map(t => {
    keep.add(t.tab);
    const [state, label] = stateOf(t, now), err = t.last && t.last.error;
    const meta = [host(t.url), t.label, t.task && "task " + t.task, t.context && "context " + t.context, t.mark].filter(Boolean);
    return `<div class="card ${t.ask ? "asking" : ""}">
      <div class="shot" onclick="expand('${t.tab}')" onkeydown="if(event.key==='Enter')expand('${t.tab}')" tabindex="0" title="Watch live" role="button" aria-label="Watch ${esc(t.tab)} live">
        <img data-tab="${t.tab}" alt="" src="${thumbs[t.tab] || ""}">${t.paused ? `<span class="flag">Paused</span>` : ""}</div>
      <div class="body">
        <div class="top">${cloth(t.tab, keyOf(t))}<span class="title">${esc(t.title || host(t.url) || "New tab")}</span><span class="state ${state}"><i></i>${label}</span></div>
        <div class="meta">${meta.map(esc).join(" · ")}</div>
        <div class="last ${err ? "err" : ""}">${t.last ? esc(err ? err : describe(t.last)) + ` <time>${ago(now, t.last.at)}</time>` : `<span class="meta">no actions yet</span>`}</div></div>
      <div class="actions"><button class="ghost" onclick="act('show','${t.tab}')">Show</button>
        <button class="ghost" onclick="act('takeover','${t.tab}')">Take over</button>
        ${t.paused ? `<button class="ghost" onclick="act('resume','${t.tab}')">Resume</button>` : `<button class="ghost" onclick="act('pause','${t.tab}')">Pause</button>`}
        <button class="ghost" onclick="window.open('/replay/${t.tab}?t=' + encodeURIComponent(TOKEN), '_blank', 'noopener')">Replay</button>
        <span style="flex:1"></span><button class="ghost danger" onclick="if(confirm('Close ${t.tab}?'))act('close','${t.tab}')">Close</button></div></div>`;
  }).join("") : `<div class="empty">No agent is using your browser right now.<br>They appear here as soon as they run <code>paddock</code>.</div>`;
  live(held.map(t => t.tab));
  for (const tab in thumbs) if (!keep.has(tab)) { URL.revokeObjectURL(thumbs[tab]); delete thumbs[tab]; }
  if (big.tab && !keep.has(big.tab)) collapse();  // its tab closed
  $("othersBox").style.display = others.length ? "" : "none";
  $("othersSum").textContent = `Your other tabs (${others.length})`;
  $("others").innerHTML = others.map(t => `<div class="other"><b>${esc(t.tab)}</b> ${esc(t.title || "")} <span>${esc(host(t.url))}</span></div>`).join("");
  const l = s.latest[0];
  $("peek").innerHTML = l ? `${cloth(l.tab, keys[l.tab] || "agent")}<span>${esc(describe(l))}</span><time>${ago(now, l.at)}</time>` : "";
  if (!$("activity").open) return;
  more = s.more;
  $("more").textContent = s.more ? "Scroll for more" : s.journal.length > PAGE ? "That's everything" : "";
  $("feed").innerHTML = s.journal.length ? s.journal.map(e => `
    <div class="row ${e.error ? "err" : ""}"><span class="t">${clock(e.at)}</span>${cloth(e.tab, keys[e.tab] || "agent")}
      <span class="what">${esc(e.error ? describe(e) + ": " + e.error : describe(e))}</span><span class="ms">${e.ms} ms</span></div>`).join("")
    : `<div class="row"><span></span><span></span><span class="what" style="color:var(--muted)">Nothing yet.</span><span></span></div>`;
  setTimeout(nextPage);  // a short list on a tall window: keep filling it
}
// Activity: shut by default (remembered); open, it shows PAGE actions and the next PAGE each time its end scrolls into view.
const PAGE = 40;
let shown = PAGE, more = false;
try { $("activity").open = localStorage.getItem("pd-activity") === "open"; } catch {}
$("activity").addEventListener("toggle", () => {
  try { localStorage.setItem("pd-activity", $("activity").open ? "open" : "shut"); } catch {}
  shown = PAGE; refresh();
});
function nextPage() {  // the end of the list is on screen (or nearly): fetch the next page
  if (more && $("activity").open && $("more").getBoundingClientRect().top < innerHeight + 200) { shown += PAGE; more = false; refresh(); }
}
addEventListener("scroll", nextPage, {passive: true});
// Light or dark: the system's until the person picks one here; the icon is the mode a click switches to.
const SUN = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true">
  <circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M3.4 12.6l1.1-1.1M11.5 4.5l1.1-1.1"/></svg>`;
const MOON = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true">
  <path d="M13.5 9.6A5.5 5.5 0 0 1 6.4 2.5a5.5 5.5 0 1 0 7.1 7.1z"/></svg>`;
const isDark = () => (document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")) === "dark";
function showTheme() {
  const dark = isDark(), b = $("theme");
  b.innerHTML = dark ? SUN : MOON;
  b.title = dark ? "Switch to light mode" : "Switch to dark mode";
  b.setAttribute("aria-label", b.title);
}
function toggleTheme() {
  const next = isDark() ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("pd-theme", next); } catch {}
  showTheme();
}
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", showTheme);
showTheme();
let busy = false;
async function refresh() {
  if (busy || document.activeElement?.tagName === "INPUT") return;
  busy = true;
  try { render(await api("/api/state?activity=" + ($("activity").open ? shown : 0))); $("off").style.display = "none"; }
  catch { $("off").style.display = "block"; }
  finally { busy = false; }
}
refresh(); setInterval(refresh, 1000);
// Apart from refresh(), which rests while you type a note: while this is on screen, questions come here, not in a pop-up.
const here = () => { if (!document.hidden) api("/api/here", {}).catch(() => {}); };
here(); setInterval(here, 1000);
</script></body></html>"""
# Sulky, Paddock's horse, the extension's icon too. Inline: the server answers nothing without the token, and a
# browser asks for an icon without one.
PAGE = PAGE.replace("SULKY", base64.b64encode((Path(__file__).parent / "extension" / "icon32.png").read_bytes()).decode())
