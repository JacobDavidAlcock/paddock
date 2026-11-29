"""Token cost of reading a page and clicking one element: upstream's documented workflow vs snapshot() + refs.

Counts what the agent writes (code) and reads (output) per page, in characters and ~tokens (chars/4).

    PD_TEST_CHROME=... uv run python bench/tokens.py https://news.ycombinator.com/ https://github.com/login
"""
import json, os, shutil, subprocess, sys, tempfile, time, uuid
from pathlib import Path

# browser-harness SKILL.md: "Prefer to find elements with the accessibility tree ... filter in Python before
# printing", then "q = cdp('DOM.getBoxModel', backendNodeId=n)['model']['content']; x, y = ...; click_at_xy(x, y)".
UPSTREAM_FIND = '''nodes = cdp("Accessibility.getFullAXTree")["nodes"]
keep = {"button","link","textbox","checkbox","radio","combobox","searchbox","menuitem","tab","switch"}
for n in nodes:
    role = n.get("role", {}).get("value"); name = n.get("name", {}).get("value", "")
    if role in keep and not n.get("ignored"):
        print(role, repr(name[:80]), n.get("backendDOMNodeId"))
'''
UPSTREAM_CLICK = '''q = cdp("DOM.getBoxModel", backendNodeId={node})["model"]["content"]
x, y = sum(q[0::2]) / 4, sum(q[1::2]) / 4
click_at_xy(x, y)
'''
PADDOCK_FIND = "print(snapshot())\n"
PADDOCK_CLICK = 'click("{ref}")\n'


def main(urls):
    chrome = os.environ.get("PD_TEST_CHROME") or shutil.which("chromium") or sys.exit("set PD_TEST_CHROME")
    home = tempfile.mkdtemp(prefix="pd-tokens-")
    proc = subprocess.Popen([chrome, "--headless=new", f"--user-data-dir={home}/p", "--remote-debugging-port=0",
                             "--no-first-run", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    active = Path(home) / "p" / "DevToolsActivePort"
    while not active.exists():
        time.sleep(0.05)
    port, path = active.read_text().split()[:2]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PD_", "CLAUDE_CODE"))}
    env.update({"PD_NAME": f"tok{uuid.uuid4().hex[:6]}", "PD_HOME": home, "PD_CDP_WS": f"ws://127.0.0.1:{port}{path}"})

    def run(code, tab=None):
        out = subprocess.run([sys.executable, "-m", "paddock.run"] + ([tab] if tab else []), input=code, env=env,
                             capture_output=True, text=True, timeout=90)
        assert out.returncode == 0, out.stderr
        return out.stdout

    rows = []
    for url in urls:
        tab = run(f"new_tab({url!r}); wait_for_load(); wait(1)").split()[-1]
        up_out, pd_out = run(UPSTREAM_FIND, tab), run(PADDOCK_FIND, tab)
        up = len(UPSTREAM_FIND) + len(up_out) + len(UPSTREAM_CLICK.format(node=12345))
        pd = len(PADDOCK_FIND) + len(pd_out) + len(PADDOCK_CLICK.format(ref="r12"))
        rows.append({"url": url, "upstream_chars": up, "paddock_chars": pd, "upstream_tokens": up // 4,
                     "paddock_tokens": pd // 4, "saved": f"{1 - pd / up:.0%}",
                     "upstream_lines": up_out.count("\n"), "paddock_lines": pd_out.count("\n")})
    subprocess.run([sys.executable, "-c", "from paddock.admin import restart_daemon; restart_daemon()"], env=env, capture_output=True)
    proc.kill()
    shutil.rmtree(home, ignore_errors=True)
    for r in rows:
        print(json.dumps(r))


if __name__ == "__main__":
    main(sys.argv[1:] or ["https://news.ycombinator.com/"])
