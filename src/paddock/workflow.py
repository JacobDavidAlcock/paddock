"""Saved workflows: what an agent (or the person) did once, replayed with no model.

Paddock keeps each tab's steps as stable descriptions (a button named "Submit", not ref r12). `paddock save t3
expenses` writes them to .paddock/workflows/expenses.py in the repository: plain Python, typed values turned into
parameters, logins as references to .paddock/.env. `paddock run expenses amount=42` replays it step by step,
finding each element again by role and name. When a step cannot be done (the site changed), the run stops there
and leaves the tab to the agent, who finishes the task and saves the workflow again."""
import ast, json, keyword, os, re, sys, time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from . import helpers as h

LINE = re.compile(r'^\[(?P<ref>[\w:]+)\] (?P<role>[\w-]+) "(?P<name>.*?)"(?= = |\s\(|$)')


class StepFailed(RuntimeError):
    pass


def parse(snapshot_text):
    """[(ref, role, name)] from snapshot() lines; frame headers and headings are skipped."""
    out = []
    for line in snapshot_text.splitlines():
        m = LINE.match(line)
        if m:
            out.append((m["ref"], m["role"], m["name"]))
    return out


def nth_of(lines, ref):
    """(role, name, nth) of `ref` among snapshot lines: nth counts earlier elements with the same role and name."""
    for i, (r, role, name) in enumerate(lines):
        if r == ref:
            return role, name, sum(1 for _, ro, na in lines[:i] if (ro, na) == (role, name))
    return None


def locate(role, name, nth=0, frame=None, timeout=8.0):
    """The ref of the nth element with this role and name, waiting up to `timeout` s for it to appear.
    Exact name first, then a case-insensitive match, then one whose name starts the same way."""
    deadline = time.monotonic() + timeout
    while True:
        lines = parse(h.snapshot(limit=3000))
        if frame:
            lines = [(r, ro, na) for r, ro, na in lines if r.startswith(_frame_prefix(frame))]
        else:
            lines = [(r, ro, na) for r, ro, na in lines if ":" not in r]
        same_role = [(r, na) for r, ro, na in lines if ro == role]
        for match in (lambda n: n == name, lambda n: n.lower() == name.lower()):  # never a near match: "Delete draft" is not "Delete account"
            hits = [r for r, na in same_role if match(na)]
            if len(hits) > nth:
                return hits[nth]
        if time.monotonic() >= deadline:
            raise StepFailed(f"no {role} named {name!r} on the page" + (f" in the {frame} frame" if frame else ""))
        time.sleep(0.25)


def _frame_prefix(host):
    for f in h._frames():
        if host in f["url"]:
            return f["frame"] + ":"
    return "\0"  # no such frame: matches nothing


class _Steps:
    """Each step finds its element again, acts, and says what it did. A step that cannot run raises StepFailed."""

    def __init__(self):
        self.n = 0
        self.name = os.environ.get("PD_WORKFLOW_NAME", "workflow")

    def _do(self, what, fn):
        self.n += 1
        try:
            result = fn()
        except StepFailed as e:
            self._fail(what, str(e))
        except RuntimeError as e:
            self._fail(what, str(e).split("\n")[0])
        print(f"  ✓ {self.n:>2}  {what}", flush=True)
        return result

    def _fail(self, what, why):
        tab = h._TAB.get()
        raise StepFailed(
            f"workflow-step-failed: {self.name} step {self.n} ({what}): {why}. The run stopped there and tab {tab} is "
            f"left as it is: finish the task from this step yourself (snapshot() to see the page), then "
            f"`paddock save {tab} {self.name}` to update the workflow.") from None

    def _tab(self):
        if not h._TAB.get():
            h.new_tab("about:blank", task=f"workflow:{self.name}")

    def goto(self, url):
        self._tab()
        self._do(f"go to {url}", lambda: (h.goto_url(url), h.wait_for_load()))

    def click(self, role, name, nth=0, frame=None):
        self._do(f'click {role} "{name}"', lambda: h.click(_ref(locate(role, name, nth, frame), frame), observe=False))
        _settle()

    def fill(self, role, name, text, nth=0, frame=None):
        self._do(f'fill {role} "{name}"', lambda: h.fill(_ref(locate(role, name, nth, frame), frame), str(text)))

    def select(self, role, name, option, nth=0, frame=None):
        self._do(f'choose "{option}" in {role} "{name}"', lambda: h.select(_ref(locate(role, name, nth, frame), frame), str(option)))

    def fill_secret(self, role, name, secret, nth=0, frame=None):
        self._do(f'fill {role} "{name}" with {secret}', lambda: h.fill_secret(_ref(locate(role, name, nth, frame), frame), secret))

    def login(self, name):
        self._do(f"log in as {name}", lambda: h.login(name))

    def press(self, key, modifiers=0):
        self._do(f"press {key}", lambda: h.press_key(key, modifiers=modifiers))
        _settle()

    def type(self, text):
        self._do("type text", lambda: h.type_text(str(text)))

    def wait(self, seconds):
        self._do(f"wait {seconds}s", lambda: h.wait(seconds))


def _ref(ref, frame):
    return ref


def _settle():
    try:
        h.observe(timeout=2.5)
    except RuntimeError:
        pass


step = _Steps()


def params(**defaults):
    """The workflow's parameters: its saved values, overridden by `paddock run NAME key=value`."""
    given = json.loads(os.environ.get("PD_WORKFLOW_PARAMS") or "{}")
    unknown = sorted(set(given) - set(defaults))
    if unknown:
        raise StepFailed(f"unknown parameter(s) {', '.join(unknown)}; this workflow takes: {', '.join(defaults) or 'none'}")
    return SimpleNamespace(**{**defaults, **given})


# --- saving ---

def _slug(text, taken):
    base = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:24] or "value"
    if base[0].isdigit() or base in ("p", "step", "params") or keyword.iskeyword(base) or keyword.issoftkeyword(base):
        base = "v_" + base
    name, i = base, 2
    while name in taken:
        name, i = f"{base}_{i}", i + 1
    taken.add(name)
    return name


def _target(t):
    args = [repr(t["role"]), repr(t["name"])]
    return args, ([f"nth={t['nth']}"] if t.get("nth") else []) + ([f"frame={t['frame']!r}"] if t.get("frame") else [])


def render(name, trail, tab=None, url=""):
    """The workflow file for a tab's trail: readable Python, typed values as parameters."""
    params_, lines, taken = {}, [], set()
    for s in trail:
        do = s.get("do")
        if do == "goto":
            lines.append(f"step.goto({s['url']!r})")
        elif do in ("click", "fill", "select", "fill_secret"):
            args, kw = _target(s["target"])
            if do == "fill":
                key = _slug(s["target"]["name"] or "text", taken)
                params_[key] = s.get("text", "")
                args.append(f"p.{key}")
            elif do == "select":
                args.append(repr(s.get("option", "")))
            elif do == "fill_secret":
                args.append(repr(s["secret"]))
            lines.append(f"step.{do}({', '.join(args + kw)})")
        elif do == "login":
            lines.append(f"step.login({s['name']!r})")
        elif do == "press":
            lines.append(f"step.press({s['key']!r}" + (f", modifiers={s['modifiers']}" if s.get("modifiers") else "") + ")")
        elif do == "type":
            key = _slug("text", taken)
            params_[key] = s.get("text", "")
            lines.append(f"step.type(p.{key})")
        elif do == "note":
            lines.append(f"# not replayed: {s.get('what', '')}")
    if not lines:
        raise StepFailed("nothing to save: this tab has no recorded steps yet")
    example = " ".join(f"{k}={json.dumps(v) if ' ' in str(v) or not v else v}" for k, v in params_.items())
    one_line = lambda text: re.sub(r"[\r\n]+", " ", str(text))
    # Only fixed text in the docstring; anything taken from the page goes in comments, where no value can break the file.
    head = (f'"""{name}: saved by paddock on {date.today().isoformat()}.\n\nEdit freely: each step finds its element '
            'again by role and name.\n"""\n'
            + f"# from tab {one_line(tab or '?')}" + (f" at {one_line(url)}" if url else "") + "\n"
            + f"# replay with no model:  paddock run {name}" + (f" {one_line(example)}" if example else "") + "\n")
    body = "from paddock.workflow import params, step\n\n"
    body += "p = params(" + ", ".join(f"{k}={json.dumps(v)}" for k, v in params_.items()) + ")\n\n"
    return head + body + "\n".join(lines) + "\n"


def workflows_dir(start=None, create=False):
    """.paddock/workflows of the repository the agent works in (found like .paddock/.env), else this directory's."""
    here = Path(start or os.getcwd()).resolve()
    home = Path.home().resolve()
    for d in [here, *here.parents]:
        if (d / ".paddock").is_dir() or (d / ".git").exists():
            target = d / ".paddock" / "workflows"
            break
        if d == home:
            target = here / ".paddock" / "workflows"
            break
    else:
        target = here / ".paddock" / "workflows"
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def find(name):
    from . import paths
    for d in (workflows_dir(), paths.home_dir() / "workflows"):
        p = d / f"{name}.py"
        if p.is_file():
            return p
    raise StepFailed(f"no-workflow: no workflow {name!r} in {workflows_dir()} or ~/.config/paddock/workflows. "
                     "`paddock workflows` lists them.")


def save(name, tab=None):
    """Write the tab's trail to .paddock/workflows/<name>.py. Returns the path."""
    if not re.fullmatch(r"[A-Za-z][\w-]{0,63}", name):
        raise StepFailed(f"bad-name: {name!r}: letters, digits, - and _, starting with a letter")
    req = {"meta": "trail"}
    if tab:
        req["tab"] = h._tab_handle(tab)
    r = h._send(req)
    path = workflows_dir(create=True) / f"{name}.py"
    path.write_text(render(name, r["trail"], tab=req.get("tab") or h._TAB.get(), url=_bare(r.get("url", ""))), encoding="utf-8")
    return path


def _bare(url):
    return url.split("#")[0].split("?")[0]


def describe(path):
    """{name, doc, params} of a workflow file, read without running it."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    doc = (ast.get_docstring(tree) or "").split("\n")[0]
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "params":
            found = {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords}
    return {"name": path.stem, "doc": doc, "params": found, "path": str(path)}


def list_all():
    from . import paths
    seen, out = set(), []
    for d in (workflows_dir(), paths.home_dir() / "workflows"):
        for p in sorted(d.glob("*.py")) if d.is_dir() else []:
            if p.stem not in seen:
                seen.add(p.stem)
                try:
                    out.append(describe(p))
                except (SyntaxError, ValueError) as e:
                    out.append({"name": p.stem, "doc": f"(unreadable: {e})", "params": {}, "path": str(p)})
    return out


def run(name, tab=None, **values):
    """Replay a saved workflow in this process (an agent script: run_workflow). Returns the tab it ran in."""
    import runpy
    global step
    path = find(name)
    if tab:
        h.use_tab(tab)
    old = {k: os.environ.get(k) for k in ("PD_WORKFLOW_PARAMS", "PD_WORKFLOW_NAME")}
    os.environ["PD_WORKFLOW_PARAMS"] = json.dumps({k: str(v) for k, v in values.items()})
    os.environ["PD_WORKFLOW_NAME"] = name
    step = _Steps()
    try:
        print(f"workflow {name} ({path})", flush=True)
        runpy.run_path(str(path), run_name="__paddock_workflow__")
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return h._TAB.get()


# --- recording the person ---

# Listens in the harness's isolated world (the page never sees it) for the person's clicks, edits, choices and
# Enter presses, describing each target the way snapshot() names it.
_RECORDER_JS = r"""(() => {
if (window.__pdrec) return "already";
const snap = SNAPSHOT;
const rec = window.__pdrec = {events: []};
const describe = el => {
  for (let e = el; e && e.nodeType === 1; e = e.parentElement || (e.getRootNode && e.getRootNode().host)) {
    snap(5000, false, "", null, false);
    const S = window.__pd, id = S.ids.get(e);
    if (!id) continue;
    const line = S.last.find(l => l.startsWith("[" + id + "]"));
    if (line) {
      const key = line.replace(/^\[[^\]]+\] /, "").replace(/ = .*$| \(.*\)$/, "");
      const nth = S.last.slice(0, S.last.indexOf(line)).filter(l => l.replace(/^\[[^\]]+\] /, "").replace(/ = .*$| \(.*\)$/, "") === key).length;
      return {line, nth};
    }
  }
  return null;
};
const push = (kind, el, extra) => { const d = describe(el); if (d) rec.events.push({kind, line: d.line, nth: d.nth, at: Date.now(), ...extra}); };
document.addEventListener("click", e => {
  const t = e.target;
  if (t.tagName === "SELECT" || t.tagName === "OPTION" || (t.tagName === "INPUT" && !["checkbox","radio","submit","button","image","reset"].includes(t.type)) || t.tagName === "TEXTAREA") return;
  push("click", t);
}, true);
document.addEventListener("change", e => {
  const t = e.target;
  if (t.tagName === "SELECT") return push("select", t, {option: t.selectedOptions[0] ? t.selectedOptions[0].text.trim() : t.value});
  if (t.tagName === "INPUT" && ["checkbox","radio"].includes(t.type)) return;
  if (t.tagName === "INPUT" || t.tagName === "TEXTAREA") push("fill", t, {secret: t.type === "password" || /one-time-code/.test(t.autocomplete || ""),
                                                                          value: t.type === "password" ? "" : t.value});
}, true);
document.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.tagName === "INPUT") push("enter", e.target); }, true);
return "installed";
})()"""


def _record_steps(events, host):
    steps = []
    for e in events:
        m = LINE.match(e["line"])
        if not m:
            continue
        target = {"role": m["role"], "name": m["name"], "nth": e.get("nth", 0)}
        if e["kind"] == "click":
            steps.append({"do": "click", "target": target})
        elif e["kind"] == "select":
            steps.append({"do": "select", "target": target, "option": e.get("option", "")})
        elif e["kind"] == "fill":
            if e.get("secret"):
                guess = re.sub(r"[^a-z0-9]+", "", host.split(".")[-2] if host.count(".") else host) or "site"
                field = "totp" if "code" in m["name"].lower() or "one-time" in m["name"].lower() else "password"
                steps.append({"do": "fill_secret", "target": target, "secret": f"{guess}.{field}"})
            else:
                if steps and steps[-1].get("do") == "fill" and steps[-1]["target"] == target:
                    steps.pop()  # edited again: keep the final value
                steps.append({"do": "fill", "target": target, "text": e.get("value", "")})
        elif e["kind"] == "enter":
            steps.append({"do": "press", "key": "Enter"})
    return steps


def record_cli(args):
    """`paddock record NAME [URL]`: open a tab, record what the person does there, save it as workflow NAME."""
    import threading
    from urllib.parse import urlparse
    from . import admin
    if not args or not re.fullmatch(r"[A-Za-z][\w-]{0,63}", args[0]):
        print("usage: paddock record NAME [URL]   (then do the task in the tab that opens; press Enter here when done)",
              file=sys.stderr)
        return 2
    name, url = args[0], (args[1] if len(args) > 1 else "about:blank")
    admin.ensure_daemon()
    js = _RECORDER_JS.replace("SNAPSHOT", h._SNAPSHOT_JS)
    tab = h.new_tab(url, task=f"record:{name}")
    if url != "about:blank":
        h.wait_for_load()
    h._send({"meta": "trail", "clear": True})
    h._send({"meta": "show", "tab": tab, "person": True})  # the person needs to see it
    print(f"recording in tab {tab}: do the task in Chrome, then press Enter here (Ctrl-C to cancel)", flush=True)
    done = threading.Event()  # a thread, not select(): Windows cannot select() on stdin
    threading.Thread(target=lambda: (sys.stdin.readline(), done.set()), daemon=True).start()
    steps = [{"do": "goto", "url": url}] if url != "about:blank" else []
    last_url, last_action = url, time.monotonic()
    try:
        while True:
            try:
                state = h._runtime_evaluate("window.__pdrec ? window.__pdrec.events.splice(0) : null")
            except RuntimeError:
                state = None  # navigating
            if state is None:
                try:
                    h._runtime_evaluate(js)
                    info = h.page_info()
                except RuntimeError:
                    info = {}
                now_url = info.get("url", last_url)
                if now_url != last_url and time.monotonic() - last_action > 3 and not now_url.startswith("about:"):
                    steps.append({"do": "goto", "url": now_url})  # the person went there directly
                last_url = now_url
            else:
                new = _record_steps(state, urlparse(last_url).hostname or "")
                if new:
                    last_action = time.monotonic()
                    for s in new:
                        if s.get("do") == "fill" and steps and steps[-1].get("do") == "fill" and steps[-1]["target"] == s["target"]:
                            steps.pop()
                        steps.append(s)
                        print(f"  + {s['do']} {s.get('target', {}).get('name') or s.get('key', '')}", flush=True)
            if done.wait(0.4):
                break
    except KeyboardInterrupt:
        print("cancelled: nothing saved", file=sys.stderr)
        return 1
    path = workflows_dir(create=True) / f"{name}.py"
    path.write_text(render(name, steps, tab=tab, url=_bare(url)), encoding="utf-8")
    try:
        h.close_tab(tab)  # it was brought to the front for the person; the steps are saved
    except RuntimeError:
        pass
    print(f"saved {len(steps)} steps to {path}\nreplay: paddock run {name}")
    return 0


def run_cli(cmd, args):
    from . import admin
    try:
        if cmd == "workflows":
            found = list_all()
            if not found:
                print(f"no workflows in {workflows_dir()} yet. After a task: paddock save t3 NAME")
                return 0
            for w in found:
                ps = " ".join(f"{k}={v!r}" for k, v in w["params"].items())
                print(f"{w['name']:<22} {ps}\n{'':<22} {w['doc']}")
            return 0
        if cmd == "save":
            if len(args) != 2:
                print("usage: paddock save t3 NAME   (writes .paddock/workflows/NAME.py from what was done in tab t3)",
                      file=sys.stderr)
                return 2
            admin.ensure_daemon()
            path = save(args[1], tab=args[0].lstrip("@"))
            print(f"saved {path}\nreplay: paddock run {args[1]}" + "".join(
                f" {k}=..." for k in describe(path)["params"]))
            return 0
        if cmd == "run":
            if not args:
                print("usage: paddock run NAME [key=value ...] [--tab t3]", file=sys.stderr)
                return 2
            tab = args[args.index("--tab") + 1] if "--tab" in args else None
            values = dict(a.split("=", 1) for a in args[1:] if "=" in a and not a.startswith("--"))
            admin.ensure_daemon()
            t0 = time.monotonic()
            used = run(args[0], tab=tab, **values)
            print(f"workflow {args[0]} done in {time.monotonic() - t0:.1f}s on tab {used}")
            print(h.snapshot(viewport=True))
            return 0
    except StepFailed as e:
        print(str(e), file=sys.stderr)
        return 1
    except RuntimeError as e:
        print(f"paddock: {e}", file=sys.stderr)
        return 1
