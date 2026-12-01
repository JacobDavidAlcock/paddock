"""Film the README's demos: real paddock calls, real timings.

    uv run python bench/demo.py agent        # docs/agent.gif: you ask Claude Code; it uses paddock to do it
    uv run python bench/demo.py speed        # docs/speed.gif: 8 agents race through a shop in one Chrome
    uv run python bench/demo.py visibility   # docs/visibility.gif: 6 agents work; one asks before it pays

`agent` is a real Claude Code run (`claude -p`, so it uses your Claude account) with only paddock to reach the
browser; the film shortens the model's thinking pauses and says so. `speed` and `visibility` script the agents'
decisions so they can be filmed again; every browser step is still a separate `paddock` process, as an agent runs
it. Needs PD_TEST_CHROME (a Chrome binary) and ffmpeg on PATH. A fresh headless profile: none of your tabs appear.
"""
import argparse, json, os, re, shutil, statistics, subprocess, sys, tempfile, threading, time, uuid
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MUGS = [("Red enamel", 18, "#d8463b"), ("Sage stoneware", 22, "#8fae8b"), ("Midnight", 24, "#2b3a67"),
        ("Butter", 16, "#f1d27a"), ("Terracotta", 20, "#c8643b"), ("Sky", 19, "#7fb3e6"),
        ("Charcoal", 21, "#3b3b3f"), ("Blush", 17, "#e7a7b0"), ("Poppy red", 26, "#e0533f")]

STYLE = """<style>
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,sans-serif;color:#222;background:#faf8f5}
header{display:flex;align-items:center;gap:16px;padding:18px 32px;border-bottom:1px solid #e7e2da;background:#fff}
header b{font-size:19px;letter-spacing:.02em}header .sp{flex:1}main{max-width:980px;margin:0 auto;padding:28px 32px}
input,select,button{font:inherit;border-radius:8px;border:1px solid #d6d0c6;padding:9px 12px;background:#fff}
button{background:#222;color:#fff;border-color:#222;cursor:pointer}button.ghost{background:#fff;color:#222}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-top:20px}
.mug{background:#fff;border:1px solid #e7e2da;border-radius:12px;padding:14px}.mug i{display:block;height:110px;border-radius:8px;margin-bottom:10px}
.mug h3{margin:0;font-size:15px}.mug p{margin:2px 0 10px;color:#777}form{display:grid;gap:12px;max-width:420px}
label{display:grid;gap:4px;font-size:13px;color:#555}.card{background:#fff;border:1px solid #e7e2da;border-radius:12px;padding:22px;max-width:460px}
</style>"""

SHOP = """<!doctype html><html><head><meta charset=utf-8><title>Kettle & Co.</title>""" + STYLE + """</head><body>
<header><b>Kettle &amp; Co.</b><input id=q placeholder="Search mugs" aria-label="Search mugs">
<button class=ghost id=go onclick="find()">Search</button><span class=sp></span><span>Signed in as Ada</span>
<span id=basket>Basket: empty</span>
<button onclick="location='/checkout?item='+encodeURIComponent(window.item||'')">Checkout</button></header>
<main><div id=hint>All mugs</div><div class=grid id=grid></div></main><script>
const MUGS = MUGS_JSON;
function show(list) { grid.innerHTML = list.map(m => `<div class=mug><i style="background:${m[2]}"></i><h3>${m[0]}</h3><p>£${m[1]}.00</p>
  <button onclick="add('${m[0]}')">Add ${m[0]} to basket</button></div>`).join(""); }
function find() { const q = document.getElementById("q").value.toLowerCase(); hint.textContent = "Results for " + q;
  show(MUGS.filter(m => m[0].toLowerCase().includes(q))); }
function add(name) { window.item = name; basket.textContent = "Basket: 1 × " + name; }
show(MUGS);
</script></body></html>"""

CHECKOUT = """<!doctype html><html><head><meta charset=utf-8><title>Checkout · Kettle & Co.</title>""" + STYLE + """</head><body>
<header><b>Kettle &amp; Co.</b><span class=sp></span><span>Signed in as Ada</span></header><main><div class=card id=card>
<h2 style="margin-top:0">Checkout</h2><p id=line></p><p style="color:#777">Delivery to Ada Lovelace, 12 St James's Square, London</p>
<button id=pay onclick="card.innerHTML='<h2>Order KC-1042 placed</h2><p>Thank you, Ada. A receipt is on its way.</p>'">Place order</button>
</div></main><script>const item = new URLSearchParams(location.search).get("item") || "Red enamel";
const m = MUGS_JSON.find(m => m[0] === item) || MUGS_JSON[0]; line.textContent = "1 × " + m[0] + " mug · £" + m[1] + ".00";
pay.textContent = "Place order · £" + m[1] + ".00";</script></body></html>"""

SIGNUP = """<!doctype html><html><head><meta charset=utf-8><title>Sign up · Ledgerly</title>""" + STYLE + """</head><body>
<header><b>Ledgerly</b></header><main><div class=card id=card><h2 style="margin-top:0">Create your account</h2>
<form onsubmit="event.preventDefault(); card.innerHTML='<h2>Welcome, '+n.value+'</h2><p>Your Team plan is ready.</p>'">
<label>Full name<input id=n></label><label>Work email<input id=e type=email></label>
<label>Plan<select id=p><option>Starter</option><option>Team</option><option>Enterprise</option></select></label>
<label style="display:flex;gap:8px;align-items:center"><input type=checkbox id=t style="width:auto"> I accept the terms</label>
<button>Create account</button></form></div></main></body></html>"""

PAGES = {"/": SHOP, "/shop": SHOP, "/checkout": CHECKOUT, "/signup": SIGNUP}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            pass  # a tab closed while its page loaded: nothing to report

    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0])
        if body is None:
            self.send_error(404)
            return
        data = body.replace("MUGS_JSON", json.dumps(MUGS)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(data)


class Browser:
    """A fresh headless Chrome, a paddock daemon of its own, and `run()` to call paddock as an agent does."""

    def __init__(self):
        self.home = Path(tempfile.mkdtemp(prefix="pd-demo-"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{port}"
        chrome = os.environ.get("PD_TEST_CHROME") or sys.exit("set PD_TEST_CHROME to a Chrome binary")
        # www.npmjs.com puts a fresh profile behind a Cloudflare check that never clears on its own; unresolvable, an
        # agent moves straight on to registry.npmjs.org instead of sitting on "Just a moment..." on camera
        self.chrome = subprocess.Popen([chrome, "--headless=new", f"--user-data-dir={self.home / 'profile'}",
                                        "--host-resolver-rules=MAP www.npmjs.com ~NOTFOUND",
                                        "--remote-debugging-port=0", "--no-first-run", "--window-size=1280,800",
                                        "about:blank"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        active, deadline = self.home / "profile" / "DevToolsActivePort", time.time() + 30
        while True:
            try:
                cdp_port, path = active.read_text().split()[:2]
                break
            except (OSError, ValueError):
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("PD_", "BH_", "BU_", "CLAUDE_CODE"))}
        self.env.update({"PD_NAME": f"demo-{uuid.uuid4().hex[:6]}", "PD_HOME": str(self.home), "PD_NOTIFY": "0",
                         "PD_CDP_WS": f"ws://127.0.0.1:{cdp_port}{path}",
                         "CLAUDE_CODE_SESSION_ID": "one-session"})  # as Claude Code sub-agents: one shared id
        self.run("pass")  # the daemon and the warm interpreter are up before any timing starts
        time.sleep(1.5)

    def run(self, code, tab=None):
        out = subprocess.run([sys.executable, "-m", "paddock.fast"] + ([tab] if tab else []), input=code, env=self.env,
                             capture_output=True, encoding="utf-8", timeout=180, cwd=ROOT)
        if out.returncode:
            raise RuntimeError(out.stderr.strip()[-400:])
        return out.stdout

    def close(self):
        subprocess.run([sys.executable, "-c", "from paddock import zygote; zygote.stop(); "
                        "from paddock.admin import restart_daemon; restart_daemon()"], env=self.env, timeout=30)
        self.chrome.kill()
        self.server.shutdown()
        shutil.rmtree(self.home, ignore_errors=True)


class Watch:
    """`paddock watch` for a Browser, with the person's side of it: state, answers, live frames."""

    def __init__(self, b):
        self.proc = subprocess.Popen([sys.executable, "-m", "paddock.run", "watch", "--no-open", "--port", "0"],
                                     env=b.env, stdout=subprocess.PIPE, encoding="utf-8", cwd=ROOT)
        self.url = self.proc.stdout.readline().split(": ", 1)[1].strip()
        self.base, self.token = self.url.split("/?t=")

    def _open(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body else None,
                                     headers={"X-Paddock-Token": self.token, "Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=30)

    def state(self):
        return json.loads(self._open("/api/state").read())

    def answer(self, tab, ask, answer="approve"):
        return json.loads(self._open("/api/answer", {"tab": tab, "answer": answer, "ask": ask}).read())

    def record(self, tab, out_dir, stop, into, width=1280, fps=12):
        """Save the tab's live view as it repaints into `into` as (tab, path, time), until `stop` is set or the
        stream ends; frames already saved stay saved whatever ends it."""
        try:
            r = self._open(f"/api/live?tabs={tab}&w={width}&fps={fps}")
            while not stop.is_set():
                head = r.readline()
                if not head:
                    break
                if head == b"\n":
                    continue
                n = int(head.split()[1])
                p = out_dir / f"live-{tab}-{time.time_ns()}.jpg"  # one folder, many tabs: names never collide
                p.write_bytes(r.read(n))
                into.append((tab, p, time.time()))
            r.close()
        except (OSError, ValueError):
            pass  # the tab closed, or the dashboard stopped

    def close(self):
        self.proc.terminate()


DESKTOP = 'cdp("Emulation.setDeviceMetricsOverride", width={w}, height={h}, deviceScaleFactor={dpr}, mobile=False)'


def gif(frames, out, width, colors=160, fps=12, mp4=False):
    """[(image path, seconds on screen)] -> an optimised GIF with ffmpeg (and an MP4 beside it if asked)."""
    listing = frames[0][0].parent / "frames.txt"
    lines = [f"file '{p.as_posix()}'\nduration {d:.3f}" for p, d in frames] + [f"file '{frames[-1][0].as_posix()}'"]
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    vf = (f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors={colors}:stats_mode=diff[p];"
          "[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
                    "-vf", vf, "-loop", "0", str(out)], check=True)
    print(f"{out} ({out.stat().st_size // 1024} KB)")
    if mp4:
        video = out.with_suffix(".mp4")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
                        "-vf", "fps=30,scale=1920:-2:flags=lanczos,format=yuv420p", "-c:v", "libx264", "-crf", "22",
                        "-preset", "slow", "-movflags", "+faststart", str(video)], check=True)
        print(f"{video} ({video.stat().st_size // 1024} KB)")


# --- drawing ---

INK, MUTED, BG, PANEL, LINE = (236, 233, 228), (150, 146, 140), (22, 21, 20), (30, 29, 27), (52, 50, 47)
GREEN, AMBER, ACCENT = (129, 201, 149), (240, 190, 100), (138, 180, 248)
CLOTH = [(138, 180, 248), (129, 201, 149), (197, 138, 249), (120, 217, 236), (252, 173, 112), (255, 139, 203),
         (253, 214, 99), (242, 139, 130)]


def font(size, kind="mono"):
    from PIL import ImageFont
    names = {"mono": ("CascadiaMono.ttf", "consola.ttf", "Menlo.ttc", "DejaVuSansMono.ttf"),
             "sans": ("segoeui.ttf", "SFNS.ttf", "Helvetica.ttc", "DejaVuSans.ttf"),
             "bold": ("segoeuib.ttf", "SFNS.ttf", "Helvetica.ttc", "DejaVuSans-Bold.ttf"),
             "num": ("bahnschrift.ttf", "DIN Alternate Bold.ttf", "DejaVuSans-Bold.ttf")}[kind]
    for n in names:
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            pass
    return ImageFont.load_default()


# --- speed: 8 agents, one Chrome ---


TOPICS = ["Aurora", "Octopus", "Saturn", "Lighthouse", "Coral reef", "Volcano", "Bonsai", "Thoroughbred"]


def race(b, tabs):
    """Each agent, in its own tab, opens Wikipedia, searches for its own topic and checks it landed on that article.
    Returns timed calls."""
    events, lock, t0 = [], threading.Lock(), time.monotonic()

    def call(a, step, code):
        start = time.monotonic()
        out = b.run(code, tabs[a])
        with lock:
            events.append({"agent": a, "step": step, "start": start - t0, "end": time.monotonic() - t0})
        return out

    def agent(a):
        topic = TOPICS[a]
        call(a, "open", "goto_url('https://en.wikipedia.org/wiki/Main_Page')")
        # Wikipedia swaps in its search box as it starts up; when a ref goes stale, the agent looks again, as told
        call(a, "search", "r = lambda *w: next(l.split(']')[0][1:] for l in snapshot().splitlines() if all(x in l for x in w))\n"
                          "for _ in range(4):\n"
                          "    try:\n"
                          f"        fill(r('textbox', 'Search'), {topic!r}); click(r('button', 'Search'))\n"
                          "        if 'Main_Page' not in page_info()['url']: break\n"
                          "    except RuntimeError as e:\n"
                          "        if 'ref-stale' not in str(e): raise\n")
        title = call(a, "read", "print(js('document.querySelector(\"h1\").textContent')); print(read()[:600])")
        assert topic in title, (a, title)  # its own article: no other agent's page

    threads = [threading.Thread(target=agent, args=(a,)) for a in range(len(tabs))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return sorted(events, key=lambda e: e["end"])


def draw_speed(shots, tabs, start, events, out_dir, fps=12):
    """Eight live tabs in a grid and one clock: every agent at once, each done on its own article."""
    from PIL import Image, ImageDraw
    cols, tw, th, gap, pad, top = 4, 400, 250, 14, 28, 64
    W, H = pad * 2 + cols * tw + (cols - 1) * gap, top + 2 * th + gap + pad
    big, small = font(30, "num"), font(15, "bold")
    end = max(e["end"] for e in events)
    done = {a: max(e["end"] for e in events if e["agent"] == a) for a in range(len(tabs))}
    feed = {t: sorted((at, p) for tab, p, at in shots if tab == t) for t in tabs}
    t_first, t_last = start - 1.0, start + end + 3.5  # a beat of blank tabs; every article, held
    frames, cache = [], {}
    for i in range(int((t_last - t_first) * fps) + 1):
        now = t_first + i / fps
        t = now - start  # seconds since the agents set off
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        d.text((pad, 16), f"{min(max(t, 0), end):.1f} s", font=big, fill=GREEN if t >= end else INK)
        for a, tab in enumerate(tabs):
            x, y = pad + a % cols * (tw + gap), top + a // cols * (th + gap)
            seen = [p for at, p in feed[tab] if start <= at <= now]  # a blank tab streams black: white until it loads
            if seen:
                if seen[-1] not in cache:
                    cache[seen[-1]] = Image.open(seen[-1]).convert("RGB").resize((tw, th), Image.LANCZOS)
                img.paste(cache[seen[-1]], (x, y))
            else:
                d.rectangle((x, y, x + tw - 1, y + th - 1), fill=(255, 255, 255))
            d.rounded_rectangle((x + 8, y + th - 32, x + 46, y + th - 8), 5, fill=CLOTH[a])
            d.text((x + 15, y + th - 30), tab, font=small, fill=BG)
            if t >= done[a]:
                d.rounded_rectangle((x + 52, y + th - 32, x + 78, y + th - 8), 5, fill=GREEN)
                d.text((x + 59, y + th - 30), "✓", font=small, fill=BG)
        path = out_dir / f"s{i:04d}.png"
        img.save(path)
        frames.append((path, 1 / fps))
    return frames


def speed(out, agents=8):
    b = Browser()
    w = Watch(b)
    work = Path(tempfile.mkdtemp(prefix="pd-film-"))
    try:
        tabs = [b.run(f"new_tab('about:blank'); {DESKTOP.format(w=1280, h=800, dpr=1)}").split()[1] for _ in range(agents)]
        shots, stop = [], threading.Event()
        cams = [threading.Thread(target=w.record, args=(t, work, stop, shots, 800)) for t in tabs]
        [c.start() for c in cams]
        time.sleep(1.2)  # blank tabs, waiting
        start = time.time()
        events = race(b, tabs)
        time.sleep(3.5)  # every article, held
        stop.set()
        [c.join(5) for c in cams]
        lat = [e["end"] - e["start"] for e in events]
        print(f"{len(events)} calls in {max(e['end'] for e in events):.1f} s, median {statistics.median(lat):.2f} s")
        gif(draw_speed(shots, tabs, start, events, work), out, 1000, colors=128)
    finally:
        w.close()
        b.close()
        shutil.rmtree(work, ignore_errors=True)


# --- visibility: six agents in your browser, and nothing consequential happens without you ---

# The person's pointer, no scrollbar and no activity strip: the film shows the agents and the question, nothing else.
DRESS = """(() => { if (window.__pointer) return; const s = document.createElement("style");
  s.textContent = "html{scrollbar-width:none}::-webkit-scrollbar{display:none}#activity{display:none}"; document.head.append(s);
  const c = window.__pointer = document.createElement("div");
  c.innerHTML = '<svg width="26" height="26" viewBox="0 0 24 24"><path d="M4 2l15 10-6.5 1.4L9.6 20z" fill="#fff" stroke="#111" stroke-width="1.4" stroke-linejoin="round"/></svg>';
  Object.assign(c.style, {position: "fixed", left: "1420px", top: "700px", zIndex: 99, pointerEvents: "none",
    transition: "left .9s cubic-bezier(.2,.8,.2,1), top .9s cubic-bezier(.2,.8,.2,1)"}); document.body.append(c); })()"""
POINT = """(() => { const c = window.__pointer, e = document.querySelector(SEL); if (!e) return false;
  const r = e.getBoundingClientRect(); c.style.left = (r.left + r.width / 2) + "px"; c.style.top = (r.top + r.height / 2) + "px";
  return true; })()"""
AWAY = """(() => { const c = window.__pointer; c.style.left = "1420px"; c.style.top = "700px"; })()"""


def visibility(out):
    """Six agents work in one Chrome, all in view the whole time. One goes to pay and stops to ask; the person
    approves and the order goes through while the others carry on."""
    b = Browser()
    w = Watch(b)
    work = Path(tempfile.mkdtemp(prefix="pd-film-"))
    try:
        dash = b.run(f"new_tab({w.url!r}, name='dashboard'); {DESKTOP.format(w=1360, h=900, dpr=2)}\n"
                     "js(\"localStorage.setItem('pd-theme','dark')\", world='page'); goto_url(page_info()['url']); wait(0.5)\n"
                     f"js({DRESS!r}, world='page')").split()[-1]
        rect = lambda sel: json.loads(b.run(f"import json; print(json.dumps(js({('(() => { const e = document.querySelector(' + json.dumps(sel) + '); if (!e) return null; const r = e.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]; })()')!r}, world='page')))", dash))
        go = threading.Event()  # the shopper starts shopping once filming has begun

        def agent(name, steps, gate=None):
            tab = b.run(f"new_tab({steps[0]!r}, name={name!r}); {DESKTOP.format(w=1280, h=800, dpr=1)}; name_session({name!r})").split()[-1]
            if gate:
                gate.wait()
            for pause, code in steps[1:]:
                time.sleep(pause)
                b.run(code, tab)

        pick = "s = snapshot(); r = lambda w: next(l.split(']')[0][1:] for l in s.splitlines() if w in l)\n"
        loop = lambda code, pause, n=40: [(pause, code)] * n  # the others keep working for the whole film
        crew = [  # the shopper first: its card is the top-left one
            ("shopper", [b.base + "/shop", (0.6, pick + "fill(r('textbox'), 'red')"), (1.0, pick + "click(r('button \"Search'))"),
                         (1.3, pick + "click(r('Add Red enamel'))"), (1.3, pick + "click(r('Checkout'))"),
                         (1.6, pick + "click(r('Place order'))")]),  # a payment: it waits for the person
            ("researcher", ["https://en.wikipedia.org/wiki/Thoroughbred"] + loop("scroll(640, 400, dy=380)", 1.1)),
            ("docs", ["https://developer.mozilla.org/en-US/docs/Web/API/Fetch_API/Using_Fetch"] + loop("scroll(640, 400, dy=440)", 1.3)),
            ("news", ["https://news.ycombinator.com"] + loop("scroll(640, 400, dy=300)", 1.5)),
            ("trending", ["https://github.com/trending"] + loop("scroll(640, 400, dy=400)", 1.4)),
            ("signup", [b.base + "/signup", (2.0, pick + "fill(r('Full name'), 'Ada Lovelace')"),
                        (1.6, pick + "fill(r('Work email'), 'ada@ledgerly.example')"), (1.6, pick + "select(r('combobox'), 'Team')"),
                        (1.4, pick + "click(r('accept the terms'))"), (1.4, pick + "click(r('Create account'))")]),
        ]
        threads = []
        for name, steps in crew:
            threads.append(threading.Thread(target=agent, args=(name, steps, go if name in ("shopper", "signup") else None), daemon=True))
            threads[-1].start()
            time.sleep(0.3)
        deadline = time.time() + 30
        live = "print(js('document.querySelectorAll(\".card img[src^=blob]\").length', world='page'))"
        while b.run(live, dash).strip() != "6":
            time.sleep(0.2)  # until all six cards are live
            if time.time() > deadline:
                break
        time.sleep(1.0)

        shots = []

        def film():  # the dashboard as the person sees it
            code = ("import base64, time, json, sys\nout = []\nwhile True:\n"
                    "    d = cdp('Page.captureScreenshot', format='jpeg', quality=90)['data']\n"
                    f"    p = r'{work}' + '/v%04d.jpg' % len(out)\n"
                    "    open(p, 'wb').write(base64.b64decode(d)); out.append((p, time.time()))\n"
                    f"    if __import__('os').path.exists(r'{work / 'stop'}'): break\n"
                    "print(json.dumps(out))")
            shots.extend(json.loads(b.run(code, dash).strip().splitlines()[-1]))

        camera = threading.Thread(target=film)
        camera.start()
        time.sleep(2.2)  # six agents at work
        go.set()
        while not rect(".ask"):
            time.sleep(0.15)
            if time.time() > deadline + 60:
                break
        time.sleep(1.9)  # the person reads the question
        b.run(f"js({POINT.replace('SEL', json.dumps('.ask button.primary'))!r}, world='page')", dash)
        time.sleep(1.0)
        b.run("js(\"document.querySelector('.ask button.primary').click()\", world='page')", dash)
        time.sleep(0.8)
        b.run(f"js({AWAY!r}, world='page')", dash)
        while rect(".ask"):
            time.sleep(0.1)
        time.sleep(4.0)  # the order goes through on its card; the others carry on
        (work / "stop").write_text("")
        camera.join()

        frames = [(Path(p), max(0.04, shots[i + 1][1] - at) if i + 1 < len(shots) else 0.1)
                  for i, (p, at) in enumerate(shots)]
        gif(frames, out, 1200, colors=128, mp4=True)
    finally:
        w.close()
        b.close()
        shutil.rmtree(work, ignore_errors=True)


# --- agent: you ask Claude Code; it does the research in your Chrome, three sub-agents at once ---

PROMPT = ("Using my browser, check what breaks if I upgrade this project to the latest Vite, Vitest and Playwright. "
          "One sub-agent per tool, in parallel, reading the migration guides and release notes. Give me one checklist.")


# The project the agent upgrades: what it reads to know where it starts from.
# The project the agent upgrades: a small, ordinary Vite app with unit and end-to-end tests, written as a team
# on these versions would have written it, so the checklist is about real config, not guesses.
PROJECT = {
    "package.json": json.dumps({
        "name": "acme-dashboard", "version": "2.3.0", "private": True, "type": "module",
        "engines": {"node": ">=18.18"},
        "scripts": {"dev": "vite", "build": "tsc && vite build", "preview": "vite preview", "test": "vitest",
                    "coverage": "vitest run --coverage", "e2e": "playwright test"},
        "dependencies": {"chart.js": "^4.4.1", "date-fns": "^3.6.0"},
        "devDependencies": {"vite": "^5.4.0", "vitest": "^1.6.0", "@vitest/coverage-v8": "^1.6.0",
                            "@playwright/test": "^1.40.0", "jsdom": "^24.0.0", "typescript": "^5.4.5"}}, indent=2) + "\n",
    "vite.config.ts": """/// <reference types="vitest" />
import { defineConfig } from 'vite'

export default defineConfig({
  server: { port: 5173 },
  build: {
    target: 'es2020',
    rollupOptions: {
      output: { manualChunks: { charts: ['chart.js'] } },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./tests/setup.ts'],
    include: ['tests/**/*.test.ts'],
    poolOptions: { threads: { singleThread: true } },
    coverage: { provider: 'v8', all: true, reporter: ['text', 'html'] },
  },
})
""",
    "playwright.config.ts": """import { defineConfig, devices } from '@playwright/test'

export default defineConfig({
  testDir: './e2e',
  retries: process.env.CI ? 2 : 0,
  use: { baseURL: 'http://localhost:5173', trace: 'on-first-retry' },
  webServer: { command: 'npm run dev', url: 'http://localhost:5173', reuseExistingServer: !process.env.CI },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ],
})
""",
    "tsconfig.json": json.dumps({"compilerOptions": {"target": "ES2020", "module": "ESNext", "moduleResolution": "bundler",
                                                     "strict": True, "types": ["vitest/globals"]},
                                 "include": ["src", "tests", "e2e"]}, indent=2) + "\n",
    "src/api.ts": """export interface Sale { region: string; total: number; at: string }

export async function fetchSales(from: Date): Promise<Sale[]> {
  const res = await fetch(`/api/sales?from=${from.toISOString()}`)
  if (!res.ok) throw new Error(`sales: ${res.status}`)
  return res.json()
}
""",
    "src/main.ts": """import Chart from 'chart.js/auto'
import { format, subDays } from 'date-fns'
import { fetchSales } from './api'

const sales = await fetchSales(subDays(new Date(), 30))
new Chart(document.querySelector<HTMLCanvasElement>('#sales')!, {
  type: 'bar',
  data: { labels: sales.map(s => format(new Date(s.at), 'd MMM')), datasets: [{ label: 'Sales', data: sales.map(s => s.total) }] },
})
""",
    "tests/setup.ts": """import { afterEach, vi } from 'vitest'

afterEach(() => {
  vi.restoreAllMocks()
})
""",
    "tests/api.test.ts": """import { fetchSales } from '../src/api'

describe('fetchSales', () => {
  it('asks for sales since a date', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('[]'))
    await fetchSales(new Date('2024-05-01'))
    expect(fetchMock).toHaveBeenCalledWith('/api/sales?from=2024-05-01T00:00:00.000Z')
  })

  it('fails loudly on a server error', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('', { status: 500 }))
    await expect(fetchSales(new Date())).rejects.toThrowErrorMatchingInlineSnapshot(`[Error: sales: 500]`)
  })
})
""",
    "e2e/dashboard.spec.ts": """import { test, expect } from '@playwright/test'

test('the sales chart renders', async ({ page }) => {
  await page.route('**/api/sales**', route => route.fulfill({ json: [{ region: 'EMEA', total: 1200, at: '2024-05-02' }] }))
  await page.goto('/')
  await expect(page.locator('#sales')).toBeVisible()
  await expect(page).toHaveScreenshot('dashboard.png')
})
""",
    "index.html": """<!doctype html>
<html><head><meta charset="utf-8"><title>Acme dashboard</title></head>
<body><canvas id="sales"></canvas><script type="module" src="/src/main.ts"></script></body></html>
""",
}


def wrap(text, width):
    out = []
    for para in text.splitlines() or [""]:
        while len(para) > width:
            cut = para.rfind(" ", 0, width)
            cut = cut if cut > 0 else width
            out.append(para[:cut])
            para = para[cut:].lstrip()
        out.append(para)
    return out


def run_claude(b, w, work, model):
    """Claude Code, headless, with paddock as its only way to the browser. Records what it said and did (with
    times), and every agent tab's live view. Returns (start, events, frames, pages)."""
    env = {**b.env, "PATH": str(Path(sys.executable).parent) + os.pathsep + b.env.get("PATH", "")}  # this checkout's paddock
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"  # headless, a session ends with its turn: sub-agents must report back
    cwd = Path(tempfile.mkdtemp(prefix="pd-agent-"))
    for name, text in PROJECT.items():
        (cwd / name).parent.mkdir(parents=True, exist_ok=True)
        (cwd / name).write_text(text, encoding="utf-8")
    cmd = ["claude", "-p", PROMPT, "--output-format", "stream-json", "--verbose", "--strict-mcp-config", "--model", model,
           "--allowedTools", "Bash(paddock:*)", "Skill", "Task", "Agent", "Read", "Glob", "Grep",
           # the browser is its only way to the web: no shell besides paddock, no fetching on the side
           "--disallowedTools", "PowerShell", "WebFetch", "WebSearch", "Write", "Edit", "--no-session-persistence"]
    events, frames, pages, stop = [], [], [], threading.Event()
    t0 = time.time()
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            encoding="utf-8", errors="replace")

    def person():  # films every agent tab as it appears; approves anything it asks (nothing should here)
        recording, last = set(), {}
        while not stop.is_set():
            for t in w.state()["tabs"]:
                if not t.get("held") or t["url"].startswith(w.base):
                    continue
                tab = t["tab"]
                if tab not in recording:
                    recording.add(tab)
                    threading.Thread(target=w.record, args=(tab, work, stop, frames), daemon=True).start()
                if last.get(tab) != (t["url"], t.get("title")):
                    last[tab] = (t["url"], t.get("title"))
                    pages.append({"at": time.time(), "tab": tab, "url": t["url"], "title": t.get("title", ""),
                                  "name": t.get("name")})
                if t.get("ask"):
                    w.answer(tab, t["ask"]["id"])
            time.sleep(0.25)

    threading.Thread(target=person, daemon=True).start()
    for line in proc.stdout:
        try:
            events.append({"at": time.time(), "msg": json.loads(line)})
        except ValueError:
            pass
    proc.wait()
    time.sleep(0.5)
    stop.set()
    shutil.rmtree(cwd, ignore_errors=True)
    return t0, events, sorted(frames, key=lambda f: f[2]), pages


HELPERS = ("new_tab", "goto_url", "snapshot", "read", "click", "fill", "select", "table", "responses", "js", "scroll",
           "release_tabs", "page_info", "wait_for_load")


def gist(command):
    """A paddock call in one short line, as the terminal shows it: its first line that calls a helper."""
    body = [l.strip() for l in command.splitlines()[1:] if l.strip() and l.strip() != "PY"]
    hit = next((l for l in body if re.search(r"\b(" + "|".join(HELPERS) + r")\(", l)), None)
    return (hit or (body[0] if body else ""))[:56]


def transcript(events):
    """[(time, depth, kind, text)]: what Claude Code shows, sub-agents' steps indented under their task."""
    rows = []
    for e in events:
        m, depth = e["msg"], 1 if e["msg"].get("parent_tool_use_id") else 0
        if m.get("type") == "assistant":
            for c in m["message"].get("content", []):
                if c.get("type") == "text" and c["text"].strip() and not depth:
                    rows.append((e["at"], depth, "say", c["text"].strip()))
                elif c.get("type") == "tool_use":
                    i = c.get("input", {})
                    if c["name"] == "Bash" and i.get("command", "").lstrip().startswith("paddock"):  # the rest were denied
                        rows.append((e["at"], depth, "paddock", gist(i["command"])))
                    elif c["name"] in ("Task", "Agent"):
                        rows.append((e["at"], depth, "agent", i.get("description") or i.get("prompt", "")[:50]))
                    elif c["name"] == "Skill" and not depth:
                        rows.append((e["at"], depth, "skill", i.get("skill", "")))
        elif m.get("type") == "result":
            rows.append((e["at"], 0, "done", m))
    return rows


def ease(x):
    return 4 * x ** 3 if x < 0.5 else 1 - (-2 * x + 2) ** 3 / 2


def draw_research(t0, events, frames, pages, work, target=48.0):
    """The film. A stage twice the output's size holds the terminal and three browser windows; a camera moves over
    it. Waits shrink to a beat; if the agents' work still runs long, it plays faster with a "2x"-style mark."""
    from PIL import Image, ImageDraw
    OW, OH, FPS, SW, SH = 1280, 720, 12, 2560, 1440
    rows = transcript(events)
    done_at = next((r[0] for r in rows if r[2] == "done"), events[-1]["at"])
    result = next((r[3] for r in rows if r[2] == "done"), {})
    answer = (result.get("result") or "").strip()
    first_agent = next((r[0] for r in rows if r[2] == "agent"), t0 + 2)
    # Real time -> film time: gaps with nothing new shrink to 0.6 s, then the middle is fitted to `target`.
    moments = sorted({r[0] for r in rows} | {f[2] for f in frames} | {p["at"] for p in pages} | {t0, done_at})
    film, prev, mapping = 0.0, t0, []
    for m in moments:
        film += min(m - prev, 0.6)
        mapping.append((m, film))
        prev = m
    def to_film(rt):
        for (ra, fa), (rb, fb) in zip(mapping, mapping[1:]):
            if ra <= rt <= rb:
                return fa + (fb - fa) * (rt - ra) / max(rb - ra, 1e-6)
        return mapping[-1][1] if rt > mapping[-1][0] else 0.0
    mid_a, mid_b = to_film(first_agent), to_film(done_at)
    speed = max(1.0, (mid_b - mid_a) / target)
    def film_t(rt):  # film seconds after the intro
        f = to_film(rt)
        return f if f <= mid_a else mid_a + (min(f, mid_b) - mid_a) / speed + max(0.0, f - mid_b)
    INTRO, typing = 3.2, 2.4  # the request types itself in before the run's clock starts
    answer_t = film_t(done_at)
    reading = 7.5  # the checklist streams in, then stays up to be read; then the film loops
    total = INTRO + answer_t + reading

    def real_at(ft):  # film time after the intro -> real time, by search (film_t is monotonic)
        lo, hi = t0, done_at + 1
        for _ in range(40):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if film_t(mid) < ft else (lo, mid)
        return lo

    # One window per sub-agent, following it across its tabs: a tab is the agent's that named it or used its name.
    slots, owner_of_name = [], {}
    for e in events:
        m = e["msg"]
        for c in m.get("message", {}).get("content", []) if m.get("type") == "assistant" else []:
            if c.get("type") != "tool_use":
                continue
            if c["name"] in ("Task", "Agent") and not m.get("parent_tool_use_id"):
                slots.append(c["id"])
            elif c["name"] == "Bash" and m.get("parent_tool_use_id"):
                for a, b in re.findall(r"""name=["'](\w+)["']|paddock @(\w+)""", c["input"].get("command", "")):
                    owner_of_name.setdefault(a or b, m["parent_tool_use_id"])
    slots = slots[:3]
    owner = {p["tab"]: owner_of_name.get(p.get("name")) for p in pages}
    tabs_of = {a: {t for t, o in owner.items() if o == a} for a in slots}

    def current(a, rt):  # the agent's tab that changed last, by rt
        seen = [(p["at"], p["tab"]) for p in pages if p["tab"] in tabs_of[a] and p["at"] <= rt]
        seen += [(at, t) for t, _, at in frames if t in tabs_of[a] and at <= rt]
        return max(seen)[1] if seen else None
    term_box = (50, 50, 1255, 705)
    win_boxes = [(1305, 50, 2510, 705), (50, 735, 1255, 1390), (1305, 735, 2510, 1390)]

    # Camera keyframes in film time: (t, center x, center y, zoom), zoom 1 = the whole stage.
    tcx, tcy = (term_box[0] + term_box[2]) / 2, (term_box[1] + term_box[3]) / 2
    zt = SW / (term_box[2] - term_box[0] + 60)  # a cell, edge to edge with a margin
    # One move per beat: on the message; across to the first agent's browser as its page arrives (no pull-back);
    # out to every window while they work; back to the message when the answer comes.
    arrivals = [(p["at"], n) for n, a in enumerate(slots) for p in pages if p["tab"] in tabs_of[a] and p["url"].startswith("http")]
    first_at, first_n = min(arrivals) if arrivals else (first_agent, 0)
    box = win_boxes[first_n]
    bcx, bcy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    pan = INTRO + film_t(first_at) + 0.3
    keys = [(0, tcx, tcy, zt), (pan, tcx, tcy, zt), (pan + 1.1, bcx, bcy, zt), (pan + 3.5, bcx, bcy, zt),
            (pan + 4.9, SW / 2, SH / 2, 1.0), (INTRO + answer_t - 0.2, SW / 2, SH / 2, 1.0),
            (INTRO + answer_t + 1.0, tcx, tcy, zt), (total, tcx, tcy, zt)]

    def camera(ft):
        for (ta, xa, ya, za), (tb, xb, yb, zb) in zip(keys, keys[1:]):
            if ta <= ft <= tb:
                k = ease((ft - ta) / max(tb - ta, 1e-6))
                return xa + (xb - xa) * k, ya + (yb - ya) * k, za + (zb - za) * k
        return keys[-1][1:]

    mono, mono_s, sans, title = font(30), font(24), font(26, "sans"), font(22, "sans")
    cache, out = {}, []
    for i in range(int(total * FPS)):
        ft = i / FPS
        rt = real_at(ft - INTRO) if ft > INTRO else t0
        stage = Image.new("RGB", (SW, SH), (16, 15, 14))
        d = ImageDraw.Draw(stage)
        # the terminal: Claude Code
        x0, y0, x1, y1 = term_box
        d.rounded_rectangle(term_box, 22, fill=PANEL, outline=LINE, width=2)
        for k, c in enumerate(((236, 106, 94), (244, 191, 79), (98, 197, 84))):
            d.ellipse((x0 + 28 + k * 30, y0 + 26, x0 + 46 + k * 30, y0 + 44), fill=c)
        d.text((x0 + 140, y0 + 20), "claude", font=sans, fill=MUTED)
        typed = PROMPT[:int(len(PROMPT) * min(1.0, ft / typing))] if ft < INTRO else PROMPT
        lines = [("you", l) for l in wrap("> " + typed, 64)]
        if ft >= INTRO:
            for at, depth, kind, text in rows:
                if at > rt:
                    break
                if kind == "skill":
                    lines.append(("tool", f"● Skill({text})"))
                elif kind == "agent":
                    lines.append(("agent", f"● Agent  {text}"))
                elif kind == "paddock":
                    lines.append(("sub" if depth else "tool", ("   └ " if depth else "● ") + "paddock  " + text))
                elif kind == "say" and at < done_at - 0.5:
                    lines += [("say", l) for l in wrap(text, 64)[:3]]
            if rt >= done_at:
                shown = answer[:int(len(answer) * min(1.0, (ft - INTRO - answer_t) / max(reading - 2.0, 0.5)))]
                lines = [("head", l[3:]) if l.startswith("## ") else ("answer", l)
                         for l in wrap(shown.replace("**", "").replace("`", ""), 64)]
        fit = int((y1 - y0 - 100) / 38)
        tail = lines[:fit] if ft >= INTRO and rt >= done_at else lines[-fit:]
        y = y0 + 84
        colors = {"you": INK, "tool": GREEN, "agent": ACCENT, "sub": MUTED, "say": (200, 196, 190), "answer": INK,
                  "head": AMBER}
        for kind, l in tail:
            d.text((x0 + 40, y), l, font=mono_s if kind == "sub" else mono, fill=colors[kind])
            y += 38
        # the browser: one window per agent tab
        for n, (a, box) in enumerate(zip(slots, win_boxes)):
            bx0, by0, bx1, by1 = box
            s = current(a, rt)
            seen = [p for p in pages if p["tab"] == s and p["at"] <= rt]
            if not seen or ft < INTRO:
                continue
            d.rounded_rectangle(box, 18, fill=(43, 42, 40), outline=LINE, width=2)
            d.rounded_rectangle((bx0 + 20, by0 + 14, bx0 + 70, by0 + 44), 6, fill=CLOTH[n])
            d.text((bx0 + 28, by0 + 15), s, font=title, fill=BG)
            d.text((bx0 + 86, by0 + 15), (seen[-1]["title"] or "New tab")[:60], font=title, fill=INK)
            d.rounded_rectangle((bx0 + 20, by0 + 54, bx1 - 20, by0 + 92), 19, fill=(24, 23, 22))
            d.text((bx0 + 44, by0 + 59), seen[-1]["url"].split("://")[-1][:80], font=title, fill=(200, 196, 190))
            shots = [f for f in frames if f[0] == s and f[2] <= rt]
            if shots:
                key = (s, shots[-1][1])
                if key not in cache:
                    img = Image.open(shots[-1][1]).convert("RGB")
                    wpx = bx1 - bx0 - 40
                    cache[key] = img.resize((wpx, int(img.height * wpx / img.width)))
                page = cache[key].crop((0, 0, bx1 - bx0 - 40, by1 - by0 - 112))
                stage.paste(page, (bx0 + 20, by0 + 104))
        cx, cy, z = camera(ft)
        vw, vh = SW / z, SH / z
        left = min(max(cx - vw / 2, 0), SW - vw)
        top = min(max(cy - vh / 2, 0), SH - vh)
        frame = stage.crop((int(left), int(top), int(left + vw), int(top + vh))).resize((OW, OH), Image.LANCZOS)
        if speed > 1.05 and INTRO + mid_a < ft < INTRO + answer_t - 0.3:
            fd = ImageDraw.Draw(frame)
            fd.rounded_rectangle((OW - 96, 20, OW - 24, 54), 8, fill=(14, 13, 12))
            fd.text((OW - 60, 37), f"{speed:.0f}×", font=font(20, "bold"), fill=INK, anchor="mm")
        path = work / f"a{i:05d}.png"
        frame.save(path)
        out.append((path, 1 / FPS))
    return out


RUN = Path(tempfile.gettempdir()) / "pd-agent-run"  # the last real run: --rerender cuts the film again from it


def agent(out, model="sonnet", rerender=False):
    if not rerender:
        shutil.rmtree(RUN, ignore_errors=True)
        RUN.mkdir()
        b = Browser()
        w = Watch(b)
        try:
            t0, events, frames, pages = run_claude(b, w, RUN, model)
        finally:
            w.close()
            b.close()
        (RUN / "run.json").write_text(json.dumps({"t0": t0, "events": events, "pages": pages,
                                                  "frames": [(t, str(p), at) for t, p, at in frames]}), encoding="utf-8")
    run = json.loads((RUN / "run.json").read_text(encoding="utf-8"))
    t0, events, pages = run["t0"], run["events"], run["pages"]
    frames = [(t, Path(p), at) for t, p, at in run["frames"]]
    result = next((e["msg"] for e in events if e["msg"].get("type") == "result"), {})
    print(f"{result.get('duration_ms', 0) / 1000:.0f} s, ${result.get('total_cost_usd', 0):.2f}, "
          f"{len(frames)} frames, tabs {sorted({p['tab'] for p in pages})}")
    print("answer:", (result.get("result") or "")[:800])
    work = Path(tempfile.mkdtemp(prefix="pd-film-"))
    try:
        gif(draw_research(t0, events, frames, pages, work), out, 960, colors=64, fps=10, mp4=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # agents answer with arrows and pound signs
    ap = argparse.ArgumentParser(description="Film the README's demos.")
    ap.add_argument("film", choices=("agent", "speed", "visibility"))
    ap.add_argument("--out", help="where the GIF goes (default: docs/<film>.gif)")
    ap.add_argument("--model", default="sonnet", help="agent: the Claude model to run")
    ap.add_argument("--rerender", action="store_true", help="agent: cut the film again from the last run")
    a = ap.parse_args()
    out = Path(a.out) if a.out else ROOT / "docs" / f"{a.film}.gif"
    if a.film == "agent":
        agent(out, a.model, a.rerender)
    else:
        (speed if a.film == "speed" else visibility)(out)


if __name__ == "__main__":
    main()
