"""Real tasks, real agents: does the tool get the job done, and at what cost?

Five small local sites, each with a task and a check the site itself verifies (an order placed, a form
submitted, an answer in the agent's final reply). The runner gives each task to a coding agent
(Claude Code headless, `claude -p`) told to use one browser tool, then records whether the task was
done, the tokens and cost the agent reported, and the time. Run the same tasks with Paddock and with
upstream browser-harness to compare.

    uv run python bench/eval.py --tool paddock --runs 3          # needs `claude` and a logged-in Claude Code
    uv run python bench/eval.py --tool browser-harness --runs 3  # needs `browser-harness` installed
    uv run python bench/eval.py --check                           # no agent: run the sites' own checks

Each run uses a fresh headless Chrome; nothing on these sites leaves this machine (the agent's model
calls are the agent's own). Results go to bench/results/eval-<tool>-<time>.json.
"""
import argparse, json, os, shutil, statistics, subprocess, sys, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE = {}  # what the sites saw: orders, submissions

PAGE = "<!doctype html><html><head><meta charset=utf-8><title>{title}</title><style>body{{font:16px system-ui;margin:32px;max-width:760px}}" \
       "button,input,select{{font:inherit;margin:4px 0;padding:6px}}.item{{border:1px solid #ddd;padding:12px;margin:8px 0}}</style></head><body>{body}</body></html>"

SITES = {
    "/shop": ("Mug shop", """<h1>Mugs</h1><input id=q placeholder="Search mugs" aria-label="Search">
<div id=list></div><h2>Basket</h2><div id=basket>Empty</div><button id=order disabled>Place order</button>
<script>
const MUGS=[{id:"m1",name:"Blue mug",colour:"blue",price:12},{id:"m2",name:"Red mug",colour:"red",price:15},
 {id:"m3",name:"Red enamel mug",colour:"red",price:9},{id:"m4",name:"Green mug",colour:"green",price:7},{id:"m5",name:"Red travel mug",colour:"red",price:22}];
let basket=[];const list=document.getElementById("list");
function show(f){list.innerHTML="";MUGS.filter(m=>!f||m.name.toLowerCase().includes(f)).forEach(m=>{const d=document.createElement("div");d.className="item";
 d.innerHTML=`<b>${m.name}</b> · £${m.price} <button>Add ${m.name} to basket</button>`;d.querySelector("button").onclick=()=>{basket.push(m.id);
 document.getElementById("basket").textContent=basket.map(id=>MUGS.find(x=>x.id===id).name).join(", ");document.getElementById("order").disabled=false};list.append(d)})}
document.getElementById("q").oninput=e=>show(e.target.value.toLowerCase());show("");
document.getElementById("order").onclick=()=>fetch("/api/order",{method:"POST",body:JSON.stringify(basket)}).then(()=>document.body.innerHTML="<h1>Order placed</h1>");
</script>"""),
    "/inbox": ("Inbox", """<h1>Inbox</h1><div id=mail></div><div id=open></div><script>
const M=[{from:"Sam",subject:"Lunch?",body:"Pizza on Friday?"},{from:"Dana",subject:"Conference badge",body:"Your badge code is 482913. Bring ID."},
 {from:"Billing",subject:"Invoice",body:"Your invoice code is 111111."}];
M.forEach((m,i)=>{const b=document.createElement("button");b.textContent=m.from+": "+m.subject;b.onclick=()=>document.getElementById("open").innerHTML="<p>"+m.body+"</p>";document.getElementById("mail").append(b,document.createElement("br"))});
</script>"""),
    "/signup": ("Sign up", """<h1>Create your account</h1><form id=f>
<label>Full name <input name=name required></label><br><label>Work email <input name=email type=email required></label><br>
<label>Plan <select name=plan><option>Starter</option><option>Team</option><option>Enterprise</option></select></label><br>
<label><input type=checkbox name=terms required> I accept the terms</label><br><button>Create account</button><p id=err></p></form>
<script>document.getElementById("f").onsubmit=e=>{e.preventDefault();const d=Object.fromEntries(new FormData(e.target));
if(!/@/.test(d.email||"")){document.getElementById("err").textContent="Enter a valid email";return}
fetch("/api/signup",{method:"POST",body:JSON.stringify(d)}).then(()=>document.body.innerHTML="<h1>Welcome!</h1>")}</script>"""),
    "/report": ("Revenue report", """<h1>Quarterly revenue</h1><div id=t>Loading…</div><script>
fetch("/api/report").then(r=>r.json()).then(d=>{document.getElementById("t").innerHTML="<table border=1><tr><th>Region</th>"+d.quarters.map(q=>"<th>"+q+"</th>").join("")+"</tr>"+
 Object.entries(d.revenue).map(([r,v])=>"<tr><td>"+r+"</td>"+v.map(x=>"<td>"+x.toLocaleString()+"</td>").join("")+"</tr>").join("")+"</table>"})</script>"""),
    "/form": ("Request", """<h1>Request form</h1><label>Reference <input id=ref></label><br><button id=send>Send</button><script>
document.getElementById("send").onclick=()=>fetch("/api/form",{method:"POST",body:JSON.stringify({page:location.search,ref:document.getElementById("ref").value})})
 .then(()=>document.body.innerHTML="<h1>Sent</h1>")</script>"""),
}
REPORT = {"quarters": ["Q1", "Q2", "Q3", "Q4"], "revenue": {"Americas": [410000, 455000, 498000, 520000],
                                                            "EMEA": [300000, 318500, 342750, 360000], "APAC": [150000, 170000, 181000, 199000]}}

TASKS = {
    "shop": ("Go to {base}/shop, add the cheapest red mug to the basket and place the order.",
             lambda out: STATE.get("order") == ["m3"]),
    "inbox": ("Open {base}/inbox and find the badge code Dana sent me. Reply with just the code.",
              lambda out: "482913" in out and "111111" not in out),
    "signup": ("Sign me up at {base}/signup: name Ada Lovelace, email ada@example.com, the Team plan, accept the terms.",
               lambda out: STATE.get("signup", {}).get("plan") == "Team" and STATE["signup"].get("email") == "ada@example.com"
               and STATE["signup"].get("terms") == "on"),
    "report": ("What was EMEA revenue in Q3 on {base}/report? Reply with just the number.",
               lambda out: "342750" in out.replace(",", "")),
    "parallel": ("Use three sub-agents in parallel. Each one opens its own page and submits it: {base}/form?a with reference "
                 "ALPHA, {base}/form?b with BRAVO, {base}/form?c with CHARLIE.",
                 lambda out: sorted((s["page"], s["ref"]) for s in STATE.get("forms", [])) == [("?a", "ALPHA"), ("?b", "BRAVO"), ("?c", "CHARLIE")]),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, kind="text/html; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/report":
            return self._send(200, json.dumps(REPORT), "application/json")
        if path in SITES:
            title, body = SITES[path]
            return self._send(200, PAGE.format(title=title, body=body))
        self._send(404, "not found")

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
        kind = self.path.rsplit("/", 1)[-1]
        if kind == "order":
            STATE["order"] = data
        elif kind == "signup":
            STATE["signup"] = data
        elif kind == "form":
            STATE.setdefault("forms", []).append(data)
        self._send(200, "{}", "application/json")


class Server(ThreadingHTTPServer):
    def handle_error(self, *a):
        pass


def chrome():
    path = os.environ.get("PD_TEST_CHROME") or shutil.which("google-chrome") or shutil.which("chromium")
    if not path:
        sys.exit("set PD_TEST_CHROME to a Chrome binary")
    home = tempfile.mkdtemp(prefix="pd-eval-")
    proc = subprocess.Popen([path, "--headless=new", f"--user-data-dir={home}/p", "--remote-debugging-port=0", "--no-first-run",
                             "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    active = Path(home) / "p" / "DevToolsActivePort"
    while not active.exists():
        time.sleep(0.05)
    port, ws = active.read_text().split()[:2]
    return proc, home, f"ws://127.0.0.1:{port}{ws}"


PROMPT = {
    "paddock": "Use the paddock CLI (the paddock skill: `paddock skill` prints it) for all browser work.",
    "browser-harness": "Use the browser-harness CLI (`browser-harness skill` prints its skill) for all browser work.",
}


def run_task(tool, name, base, env, timeout):
    STATE.clear()
    goal, check = TASKS[name]
    prompt = f"{PROMPT[tool]} {goal.format(base=base)}"
    t0 = time.monotonic()
    try:
        out = subprocess.run(["claude", "-p", prompt, "--output-format", "json", "--allowedTools", "Bash,Task,Read"],
                             env=env, capture_output=True, text=True, timeout=timeout)
        reply = json.loads(out.stdout or "{}")
    except (subprocess.TimeoutExpired, ValueError) as e:
        reply = {"result": "", "error": type(e).__name__}
    usage = reply.get("usage") or {}
    return {"task": name, "ok": bool(check(reply.get("result") or "")), "seconds": round(time.monotonic() - t0, 1),
            "cost_usd": reply.get("total_cost_usd"), "turns": reply.get("num_turns"),
            "input_tokens": (usage.get("input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
            + (usage.get("cache_creation_input_tokens") or 0), "output_tokens": usage.get("output_tokens"),
            "error": reply.get("error") or (reply.get("is_error") and reply.get("result"))}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tool", choices=sorted(PROMPT), default="paddock")
    ap.add_argument("--tasks", default=",".join(TASKS))
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--check", action="store_true", help="no agent: drive each site directly to prove its check works")
    a = ap.parse_args()
    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    if a.check:
        return self_check(base)
    if not shutil.which("claude"):
        sys.exit("needs the `claude` CLI (Claude Code), logged in")
    results = []
    for run in range(a.runs):
        for name in a.tasks.split(","):
            proc, home, ws = chrome()
            prefix = "PD" if a.tool == "paddock" else "BU"
            env = {**os.environ, f"{prefix}_CDP_WS": ws, f"{prefix}_NAME": f"eval{uuid.uuid4().hex[:6]}",
                   "PD_HOME" if a.tool == "paddock" else "BH_HOME": home, "PD_CONFIRM": "off", "PD_NOTIFY": "0"}
            r = run_task(a.tool, name, base, env, a.timeout)
            results.append({**r, "run": run})
            print(json.dumps(results[-1]), flush=True)
            proc.kill()
            shutil.rmtree(home, ignore_errors=True)
    done = [r for r in results if r["ok"]]
    summary = {"tool": a.tool, "tasks": len(results), "solved": len(done), "success_rate": round(len(done) / len(results), 2),
               "median_input_tokens": statistics.median(r["input_tokens"] for r in results),
               "median_seconds": statistics.median(r["seconds"] for r in results),
               "total_cost_usd": round(sum(r["cost_usd"] or 0 for r in results), 2)}
    print(json.dumps(summary, indent=2))
    out = Path(__file__).parent / "results"
    out.mkdir(exist_ok=True)
    (out / f"eval-{a.tool}-{time.strftime('%Y%m%d-%H%M%S')}.json").write_text(json.dumps({"summary": summary, "runs": results}, indent=2))


def self_check(base):
    """Drive each site the way a correct agent would, through paddock, and confirm every check passes."""
    proc, home, ws = chrome()
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("PD_", "CLAUDE_CODE"))}, "PD_CDP_WS": ws,
           "PD_HOME": home, "PD_CONFIRM": "off", "PD_NOTIFY": "0", "PD_NAME": f"evalcheck{uuid.uuid4().hex[:4]}"}
    run = lambda code: subprocess.run([sys.executable, "-m", "paddock.fast"], input=code.replace("BASE", base), env=env,
                                      capture_output=True, text=True, timeout=120)
    scripts = {
        "shop": "new_tab('BASE/shop'); wait_for_load(); s = snapshot(); click(next(l.split(']')[0][1:] for l in s.splitlines() if 'Red enamel' in l)); "
                "s = snapshot(); click(next(l.split(']')[0][1:] for l in s.splitlines() if 'Place order' in l))",
        "inbox": "new_tab('BASE/inbox'); wait_for_load(); s = snapshot(); click(next(l.split(']')[0][1:] for l in s.splitlines() if 'Dana' in l)); "
                 "import re; print(re.search(r'code is (\\d+)', read()).group(1))",
        "signup": "new_tab('BASE/signup'); wait_for_load(); s = snapshot(); r = lambda w: next(l.split(']')[0][1:] for l in s.splitlines() if w in l)\n"
                  "fill(r('Full name'), 'Ada Lovelace'); fill(r('Work email'), 'ada@example.com'); select(r('combobox'), 'Team'); click(r('checkbox'), observe=False); click(r('Create account'))",
        "report": "new_tab('BASE/report'); wait_for_load(); wait_for_network_idle(); d = responses('/api/report')[0]['body']; print(d['revenue']['EMEA'][2])",
        "parallel": "",
    }
    ok = True
    for name, code in scripts.items():
        STATE.clear()
        if name == "parallel":
            from concurrent.futures import ThreadPoolExecutor
            jobs = [("a", "ALPHA"), ("b", "BRAVO"), ("c", "CHARLIE")]
            with ThreadPoolExecutor(3) as pool:
                outs = list(pool.map(lambda j: run(f"new_tab('BASE/form?{j[0]}'); wait_for_load(); s = snapshot(); "
                                                   f"fill(next(l.split(']')[0][1:] for l in s.splitlines() if 'Reference' in l), '{j[1]}'); "
                                                   "click(next(l.split(']')[0][1:] for l in s.splitlines() if 'Send' in l))"), jobs))
            out = "".join(o.stdout for o in outs)
        else:
            res = run(code)
            out = res.stdout
            if res.returncode:
                print(res.stderr[-500:], file=sys.stderr)
        passed = TASKS[name][1](out)
        ok &= passed
        print(f"{name:10} {'ok' if passed else 'FAILED'}")
    subprocess.run([sys.executable, "-c", "from paddock import zygote; zygote.stop()\nfrom paddock.admin import restart_daemon; restart_daemon()"],
                   env=env, capture_output=True)
    proc.kill()
    shutil.rmtree(home, ignore_errors=True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
