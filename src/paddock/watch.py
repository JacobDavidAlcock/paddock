"""`paddock watch`: see what every agent is doing in your browser, and step in.

A small page on 127.0.0.1 with a random token in its URL. It shows each agent tab live (a screencast that runs
only while the page is open, and sends a frame only when the tab repaints), the
questions agents are waiting on, and recent actions; you can answer, take over, pause or close.
Nothing leaves the machine: it talks to the local daemon over its socket."""
import base64, json, os, secrets, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        return url_file(name).read_text().strip() or None
    except OSError:
        return None


def state():
    me = f"http://127.0.0.1:{Handler.port}/"
    every = daemon({"meta": "tabs"}).get("tabs", [])
    tabs = [t for t in every if not t["url"].startswith(me)]  # not this dashboard
    hidden = {t["tab"] for t in every} - {t["tab"] for t in tabs}
    journal = [e for e in daemon({"meta": "journal", "tab": None, "limit": 60}).get("journal", []) if e["tab"] not in hidden]
    last = {}
    for e in journal:
        last[e["tab"]] = e
    for t in tabs:
        if t["tab"] in last:
            t["last"] = last[t["tab"]]
    return {"tabs": tabs, "journal": journal[::-1], "now": time.time(), "name": NAME}


ACTIONS = {
    "answer": lambda b: daemon({"meta": "answer", "tab": b["tab"], "answer": b.get("answer", "done"), "note": b.get("note", ""),
                                "ask": b.get("ask")}),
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
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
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
                return self._send(200, state())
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
<style>
:root{--bg:#fbfbfa;--panel:#fff;--ink:#1d1d1f;--muted:#6e6e73;--line:#e8e8ea;--accent:#2f6df6;--ok:#1f9d55;--warn:#c27c0e;--bad:#d1352b;--shadow:0 1px 2px rgba(0,0,0,.04),0 4px 16px rgba(0,0,0,.04)}
@media (prefers-color-scheme:dark){:root{--bg:#111113;--panel:#1a1a1d;--ink:#f2f2f3;--muted:#9a9aa1;--line:#2a2a2f;--accent:#5b8cff;--shadow:none}}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,system-ui,sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:1180px;margin:0 auto;padding:28px 24px 64px}
header{display:flex;align-items:baseline;gap:12px;margin-bottom:28px}
h1{font-size:20px;font-weight:650;letter-spacing:-.01em;margin:0}
.sub{color:var(--muted);font-size:13px}.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--muted);margin-right:6px;vertical-align:1px}
.live .dot,.dot.live{background:var(--ok)}.dot.paused{background:var(--warn)}.dot.err{background:var(--bad)}
h2{font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:32px 0 12px}
.ask{background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--accent);border-radius:12px;padding:16px 18px;display:flex;gap:16px;align-items:center;box-shadow:var(--shadow);margin-bottom:10px}
.ask.approve{border-left-color:var(--warn)}.ask .msg{flex:1;min-width:0}.ask .q{font-size:15px;font-weight:550}.ask .who{color:var(--muted);font-size:12.5px;margin-top:2px}
.ask input{border:1px solid var(--line);background:transparent;color:var(--ink);border-radius:8px;padding:7px 10px;font:inherit;width:180px}
button{font:inherit;font-weight:550;border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:8px;padding:7px 13px;cursor:pointer;transition:background .12s,border-color .12s}
button:hover{border-color:var(--muted)}button.primary{background:var(--accent);border-color:var(--accent);color:#fff}button.primary:hover{filter:brightness(1.07)}
button.danger:hover{border-color:var(--bad);color:var(--bad)}button.ghost{border-color:transparent;background:transparent;color:var(--muted);padding:5px 8px}button.ghost:hover{color:var(--ink);background:var(--line)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden;box-shadow:var(--shadow);display:flex;flex-direction:column}
.shot{aspect-ratio:16/10;background:var(--line);position:relative;overflow:hidden}.shot img{width:100%;height:100%;object-fit:cover;object-position:top left;display:block;transition:opacity .25s}.shot img[src=""]{visibility:hidden}
.badge{position:absolute;top:10px;right:10px;background:rgba(0,0,0,.62);color:#fff;font-size:11.5px;font-weight:600;border-radius:6px;padding:2px 7px;backdrop-filter:blur(6px)}
.badge.paused{background:var(--warn)}
.body{padding:12px 14px 10px;display:flex;flex-direction:column;gap:3px;flex:1}
.title{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.host{color:var(--muted);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.last{font-size:12.5px;color:var(--muted);margin-top:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums}.last.err{color:var(--bad)}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:4px}.chip{font-size:11.5px;border:1px solid var(--line);border-radius:999px;padding:1px 8px;color:var(--muted)}
.actions{display:flex;gap:4px;padding:6px 8px 10px;border-top:1px solid var(--line)}
.empty{border:1px dashed var(--line);border-radius:14px;padding:40px;text-align:center;color:var(--muted)}.empty code{background:var(--line);border-radius:6px;padding:2px 6px;color:var(--ink)}
.feed{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.row{display:grid;grid-template-columns:72px 44px 1fr 64px;gap:10px;padding:8px 14px;border-top:1px solid var(--line);font-size:13px;align-items:baseline}.row:first-child{border-top:0}
.row .t{color:var(--muted);font-variant-numeric:tabular-nums}.row .h{font-weight:600}.row .ms{color:var(--muted);text-align:right;font-variant-numeric:tabular-nums}
.row .what{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.row.err .what{color:var(--bad);white-space:normal}
details{margin-top:28px}summary{cursor:pointer;color:var(--muted);font-size:13px}
.others{margin-top:10px;display:flex;flex-direction:column;gap:6px}.other{display:flex;gap:10px;align-items:center;font-size:13px}.other span{color:var(--muted)}
.shot{cursor:zoom-in}
.big{position:fixed;inset:0;background:rgba(10,10,12,.78);backdrop-filter:blur(4px);display:none;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:24px;z-index:10}
.big.open{display:flex}.big img{width:min(1100px,100%);height:auto;max-height:calc(100vh - 100px);object-fit:contain;border-radius:10px;background:var(--panel);box-shadow:0 12px 48px rgba(0,0,0,.45)}.big img[src=""]{min-width:min(640px,100%);min-height:360px}
.bigbar{display:flex;align-items:center;gap:10px;color:#fff;font-size:13px}.bigbar .dot{background:var(--ok)}.bigbar button{background:rgba(255,255,255,.12);border-color:transparent;color:#fff}
.off{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:var(--bad);color:#fff;border-radius:10px;padding:8px 14px;font-size:13px;display:none}
</style></head><body><main>
<header><h1>Paddock</h1><span class="sub" id="status"><span class="dot"></span>connecting…</span></header>
<section id="asks"></section>
<h2>Agents</h2><div id="agents" class="grid"></div>
<details id="othersBox"><summary id="othersSum"></summary><div id="others" class="others"></div></details>
<h2>Activity</h2><div id="feed" class="feed"></div>
</main><div class="big" id="big" onclick="if (event.target === this) collapse()">
<div class="bigbar"><span class="dot"></span><span>live · <b id="bigTitle"></b></span><button onclick="collapse()">Close (Esc)</button></div>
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
  $("bigTitle").textContent = tab;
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
  else { refresh(); if (big.resume) expand(big.resume); }
});
function render(s) {
  const now = s.now, held = s.tabs.filter(t => t.held), others = s.tabs.filter(t => !t.held && t.url.startsWith("http"));
  const asks = s.tabs.filter(t => t.ask);
  const activeN = held.filter(t => t.last && now - t.last.at < 30).length;
  $("status").className = "sub" + (activeN ? " live" : "");
  $("status").innerHTML = `<span class="dot"></span>${held.length ? held.length + " agent tab" + (held.length > 1 ? "s" : "") + (activeN ? ` · ${activeN} working` : " · idle") : "no agents"}`;
  $("asks").innerHTML = asks.length ? "<h2>Needs you</h2>" + asks.map(t => `
    <div class="ask ${t.ask.kind}"><div class="msg"><div class="q">${esc(t.ask.message)}</div>
      <div class="who">${esc(t.label || "An agent")} · ${esc(t.tab)} · ${esc(host(t.url))}</div></div>
      <input placeholder="Note (optional)" id="note-${t.tab}">
      <button class="ghost" onclick="act('show','${t.tab}')">Open tab</button>
      ${t.ask.kind === "approve"
        ? `<button class="danger" onclick="answer('${t.tab}','deny','${esc(t.ask.id)}')">Deny</button>
           <button class="primary" onclick="answer('${t.tab}','approve','${esc(t.ask.id)}')">Approve</button>`
        : `<button class="primary" onclick="answer('${t.tab}','done','${esc(t.ask.id)}')">Done</button>`}
    </div>`).join("") : "";
  const keep = new Set();
  $("agents").innerHTML = held.length ? held.map(t => {
    keep.add(t.tab);
    const err = t.last && t.last.error, live = t.last && now - t.last.at < 30;
    const state = t.paused ? "paused" : err ? "err" : live ? "live" : "";
    return `<div class="card"><div class="shot" onclick="expand('${t.tab}')" title="Watch live"><img data-tab="${t.tab}" alt="" src="${thumbs[t.tab] || ""}">
        <span class="badge ${t.paused ? "paused" : ""}">${esc(t.tab)}${t.paused ? " · paused" : ""}</span></div>
      <div class="body"><div class="title"><span class="dot ${state}"></span>${esc(t.title || host(t.url) || "New tab")}</div>
        <div class="host">${esc(host(t.url))}</div>
        ${(t.label || t.task || t.context || t.mark) ? `<div class="chips">${[t.label, t.task && "task: " + t.task, t.context && "context: " + t.context, t.mark].filter(Boolean).map(c => `<span class="chip">${esc(c)}</span>`).join("")}</div>` : ""}
        <div class="last ${err ? "err" : ""}">${t.last ? esc(err ? err : describe(t.last)) + " · " + ago(now, t.last.at) : "no actions yet"}</div></div>
      <div class="actions"><button class="ghost" onclick="act('show','${t.tab}')">Show</button>
        <button class="ghost" onclick="window.open('/replay/${t.tab}?t=' + encodeURIComponent(TOKEN), '_blank', 'noopener')">Replay</button>
        <button class="ghost" onclick="act('takeover','${t.tab}')">Take over</button>
        ${t.paused ? `<button class="ghost" onclick="act('resume','${t.tab}')">Resume</button>` : `<button class="ghost" onclick="act('pause','${t.tab}')">Pause</button>`}
        <span style="flex:1"></span><button class="ghost danger" onclick="if(confirm('Close ${t.tab}?'))act('close','${t.tab}')">Close</button></div></div>`;
  }).join("") : `<div class="empty">No agent is using your browser right now.<br><br>Agents appear here as soon as they run <code>paddock</code>.</div>`;
  live(held.map(t => t.tab));
  for (const tab in thumbs) if (!keep.has(tab)) { URL.revokeObjectURL(thumbs[tab]); delete thumbs[tab]; }
  if (big.tab && !keep.has(big.tab)) collapse();  // its tab closed
  $("othersBox").style.display = others.length ? "" : "none";
  $("othersSum").textContent = `Your other tabs (${others.length})`;
  $("others").innerHTML = others.map(t => `<div class="other"><b>${esc(t.tab)}</b> ${esc(t.title || "")} <span>${esc(host(t.url))}</span></div>`).join("");
  $("feed").innerHTML = s.journal.length ? s.journal.slice(0, 40).map(e => `
    <div class="row ${e.error ? "err" : ""}"><span class="t">${clock(e.at)}</span><span class="h">${esc(e.tab)}</span>
      <span class="what">${esc(e.error ? describe(e) + " — " + e.error : describe(e))}</span><span class="ms">${e.ms} ms</span></div>`).join("")
    : `<div class="row"><span></span><span></span><span class="what" style="color:var(--muted)">Nothing yet.</span><span></span></div>`;
}
let busy = false;
async function refresh() {
  if (busy || document.activeElement?.tagName === "INPUT") return;
  busy = true;
  try { render(await api("/api/state")); $("off").style.display = "none"; }
  catch { $("off").style.display = "block"; }
  finally { busy = false; }
}
refresh(); setInterval(refresh, 1000);
</script></body></html>"""
