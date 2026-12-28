paddock is a thin, private layer that lets many agents drive the user's real Chrome over CDP at once.
A fork of browser-harness (MIT): no telemetry, no cloud, no page footprint, tabs addressed by handle.

# Code priorities
- Clarity
- Precision
- Low verbosity
- Versatility

# Overview
Core code lives in `src/paddock/`:
- `admin.py` — daemon lifecycle, browser discovery and launch, diagnostics
- `daemon.py` — the long-lived middleman process between the browser and the agents: one CDP connection, tabs by handle (t1, t2, ...)
- `helpers.py` — CDP wrapper and core browser primitives auto-imported into the scripts the CLI reads from stdin
- `run.py` — the `paddock` CLI (cold path, subcommands)
- `fast.py` / `zygote.py` — the `paddock` entry point and the warm interpreter it hands scripts to
- `picker.py` — annotate: the person picks an element and leaves a note (`annotations()`)
- `watch.py` — the `paddock watch` dashboard; `setup.py` — `paddock setup`; `checks.py` — `paddock check-throttle`

`SKILL.md` tells agents how to use the harness and CLI.
`install.md` tells agents how to install it, attach a browser, and troubleshoot.

An agent operating the harness only edits inside `agent-workspace/`:
- `agent_helpers.py` — task-specific browser helpers the agent adds
- `domain-skills/` — site notes the agent writes and reads (off unless `PD_DOMAIN_SKILLS=1`)

Package, CLI and skill name = `paddock`. Guides for browser mechanics live in `src/paddock/guides/` (`paddock guide <topic>`).

# Commands

From a **git checkout** (no global install required for local testing):

```bash
# doctor — install/daemon/browser state
./paddock --doctor

# smoke — CDP attach + a tab (Chrome remote debugging must be allowed); prints "tab t1"
./paddock <<'PY'
new_tab('about:blank')
PY

# unit tests (no live browser)
uv run --with pytest python -m pytest tests/unit -q

# after core/src edits: reload daemon so next call picks up code
./paddock --reload
```

On Windows, `./paddock` works in Git Bash (the shell Claude Code uses). In PowerShell, use `.venv\Scripts\paddock.exe`
(created by the first `uv run`), set `$OutputEncoding` to UTF-8 before piping a script, and set env vars with `$env:`:

```powershell
.venv\Scripts\paddock.exe --doctor
$OutputEncoding = [Text.UTF8Encoding]::new()
"new_tab('about:blank')" | .venv\Scripts\paddock.exe
$env:PD_TEST_CHROME = "C:\Program Files\Google\Chrome\Application\chrome.exe"
uv run --with pytest --with mcp python -m pytest tests/integration -q
```

Notes:
- `./paddock` = local tree launcher. Agents/docs outside this repo use the installed `paddock` command.
- Windows is a first-class platform: test changes there too. Use uv's or python.org's Python, not the Microsoft
  Store one (it starts about twice as slowly, on every call). The warm interpreter is a pool of workers there, not fork.
- Requires Python 3.11+: no 3.12-only syntax (a backslash inside an f-string expression, for one).
- The daemon's log is `<PD_HOME>/tmp/pd-<name>.log`; the previous daemon's is `pd-<name>.log.1`.
- Integration tests under `tests/integration/` may need a live browser/CDP — prefer unit + doctor for routine PR gates.
- First-time install / blocked Chrome: follow `install.md` (`chrome://inspect/#remote-debugging`).
- Integration tests: `PD_TEST_CHROME=/path/to/chrome uv run --with pytest python -m pytest tests/integration -q`.

# Invariants
- Nothing leaves the machine except the browser's own traffic (`tests/unit/test_privacy.py`).
- Nothing the page can observe: no title edits, no `Runtime.enable`, harness JS in an isolated world, no extra headers
  (`tests/integration/test_snapshot.py::test_the_page_sees_no_harness`). Three deliberate exceptions: agent tabs report
  themselves visible and focused, as a tab the person is looking at would (focus emulation, so Chrome does not throttle
  them; `PD_KEEP_ACTIVE=0` turns it off), `console_log(start=True)` enables Runtime on its tab until stopped, and while the
  person annotates, the page sees the keys they press (never the click).
- A script drives only the tab it names; `bench/parallel.py --identity subagent` stays at 0 errors.

# Security
- Do not commit secrets or session cookies.
- Prefer the smallest change that fixes the bug; do not expand CDP surface without need.

# Contributing
Consider what is really needed. Prefer the smallest diff that fixes the bug. See CONTRIBUTING.md for the test and benchmark gates.
