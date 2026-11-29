"""Parallel-agent benchmark: N agents share one headless Chrome through the CLI.

Every agent opens its own page, then loops: type a value unique to (agent, round),
click a button, read the result back. A call fails when the CLI errors, times out,
or the result shows another agent's page or value (a collision).

    uv run python bench/parallel.py --module paddock --agents 8 --rounds 10 --identity subagent
    uv run --project ../browser-harness python bench/parallel.py --module browser_harness ...

--identity:
  owner     each agent sets its own BH_OWNER (what the upstream docs ask for)
  subagent  all agents share one CLAUDE_CODE_SESSION_ID, as Claude Code sub-agents do
  none      no identity at all (a plain shell, or a host that sets nothing)
"""
import argparse, json, os, shutil, statistics, subprocess, sys, tempfile, threading, time, uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = b"""<!doctype html><html><head><title>bench</title></head><body>
<input id="name" style="position:absolute;left:20px;top:20px;width:300px;height:30px">
<button id="go" style="position:absolute;left:20px;top:70px;width:120px;height:40px"
  onclick="document.getElementById('out').textContent=document.getElementById('name').value">Go</button>
<div id="out" style="position:absolute;left:20px;top:130px"></div>
</body></html>"""

OPEN = """
import json
h = new_tab("{base}/form?agent={aid}")
wait_for_load()
print(json.dumps({{"tab": h}}))
"""

ROUND = """
import json
info = page_info()
fill_input("#name", "{aid}-{rnd}")
r = js("(()=>{{const b=document.getElementById('go').getBoundingClientRect();return [b.x+b.width/2,b.y+b.height/2]}})()")
click_at_xy(r[0], r[1])
print(json.dumps({{"url": info["url"], "out": js("document.getElementById('out').textContent")}}))
"""


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # a client that went away mid-response is not a benchmark result


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE)


def chrome_binary():
    path = os.environ.get("PD_TEST_CHROME") or shutil.which("chromium") or shutil.which("google-chrome")
    if not path:
        sys.exit("set PD_TEST_CHROME to a Chrome/Chromium binary")
    return path


def start_chrome(home):
    profile = Path(home) / "profile"
    proc = subprocess.Popen([chrome_binary(), "--headless=new", f"--user-data-dir={profile}", "--remote-debugging-port=0",
                             "--no-first-run", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    active = profile / "DevToolsActivePort"
    deadline = time.time() + 30
    while not active.exists() and time.time() < deadline:
        time.sleep(0.05)
    port, path = active.read_text().split()[:2]
    return proc, f"ws://127.0.0.1:{port}{path}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--module", default="paddock")
    ap.add_argument("--agents", type=int, default=8)
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--identity", choices=("owner", "subagent", "none"), default="subagent")
    ap.add_argument("--timeout", type=float, default=60)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--max-errors", type=int, default=None, help="exit 1 when more calls than this fail (for CI)")
    a = ap.parse_args()

    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    home = tempfile.mkdtemp(prefix="pd-bench-")
    chrome, ws = start_chrome(home)
    name = f"bench{uuid.uuid4().hex[:6]}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BH_", "BU_", "PD_", "CLAUDE_CODE", "CODEX_"))}
    for prefix in ("BH_", "PD_"):
        env.update({f"{prefix}HOME": home, f"{prefix}TELEMETRY": "0", f"{prefix}TAB_MARKER": "0"})
    for prefix in ("BU_", "PD_"):
        env.update({f"{prefix}NAME": name, f"{prefix}CDP_WS": ws})
    env.update({"ANONYMIZED_TELEMETRY": "false", "BROWSER_USE_OFFLINE": "1"})
    session = str(uuid.uuid4())

    def agent_env(i):
        e = dict(env)
        if a.identity == "owner":
            e["BH_OWNER"] = e["PD_OWNER"] = f"agent{i}"
        elif a.identity == "subagent":
            e.update({"CLAUDE_CODE_SESSION_ID": session, "CLAUDE_CODE_CHILD_SESSION": "1"})
        return e

    def call(i, code, tab=None):
        t = time.monotonic()
        # Paddock: the script continues in its own tab (`paddock t3`). Upstream has no such argument.
        entry = "fast" if a.module == "paddock" else "run"  # paddock: the installed `paddock` entry point (warm zygote)
        argv = [sys.executable, "-m", f"{a.module}.{entry}"] + ([tab] if tab and a.module == "paddock" else [])
        try:
            out = subprocess.run(argv, input=code, env=agent_env(i),
                                 capture_output=True, text=True, timeout=a.timeout)
        except subprocess.TimeoutExpired:
            return time.monotonic() - t, None, "timeout"
        dt = time.monotonic() - t
        if out.returncode != 0:
            return dt, None, (out.stderr.strip().splitlines() or ["exit %d" % out.returncode])[-1][:200]
        try:
            return dt, json.loads(out.stdout.strip().splitlines()[-1]), None
        except (ValueError, IndexError):
            return dt, None, "bad output: " + out.stdout[-200:]

    # Warm the daemon (and Chrome) once so the first agent does not pay for startup alone.
    call(0, "print('{}')")
    time.sleep(1.5)  # let the zygote the first call started come up

    results = []  # (agent, kind, seconds, error or None)
    lock = threading.Lock()

    def agent(i):
        aid = f"a{i}"
        dt, out, err = call(i, OPEN.format(base=base, aid=aid))
        tab = (out or {}).get("tab")
        with lock:
            results.append((i, "open", dt, err))
        for rnd in range(a.rounds):
            dt, out, err = call(i, ROUND.format(aid=aid, rnd=rnd), tab)
            if not err:
                if f"agent={aid}" not in out["url"]:
                    err = f"collision: on {out['url'].split('?')[-1]}"
                elif out["out"] != f"{aid}-{rnd}":
                    err = f"collision: read {out['out']!r}"
            with lock:
                results.append((i, "round", dt, err))

    t0 = time.monotonic()
    with ThreadPoolExecutor(a.agents) as pool:
        list(pool.map(agent, range(a.agents)))
    wall = time.monotonic() - t0

    stop = "from paddock import zygote; zygote.stop()\n" if a.module == "paddock" else ""
    subprocess.run([sys.executable, "-c", f"{stop}from {a.module}.admin import restart_daemon; restart_daemon()"],
                   env=env, capture_output=True, timeout=30)
    chrome.kill()
    server.shutdown()
    shutil.rmtree(home, ignore_errors=True)

    calls = len(results)
    errors = [r for r in results if r[3]]
    lat = sorted(r[2] for r in results if not r[3]) or [0]
    kinds = {}
    for r in errors:
        k = r[3].split(":")[0][:60]
        kinds[k] = kinds.get(k, 0) + 1
    summary = {
        "module": a.module, "identity": a.identity, "agents": a.agents, "rounds": a.rounds,
        "calls": calls, "errors": len(errors), "error_rate": round(len(errors) / calls, 3),
        "p50_s": round(statistics.median(lat), 3), "p95_s": round(lat[int(0.95 * (len(lat) - 1))], 3),
        "wall_s": round(wall, 1), "error_kinds": kinds,
        "examples": sorted({r[3] for r in errors})[:5],
    }
    print(json.dumps(summary) if a.json else json.dumps(summary, indent=2))
    if a.max_errors is not None and len(errors) > a.max_errors:
        sys.exit(f"{len(errors)} failed calls, more than --max-errors {a.max_errors}")


if __name__ == "__main__":
    main()
