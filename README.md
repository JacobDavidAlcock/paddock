# Paddock ♞

Let Claude Code, Codex or Cursor drive **your real Chrome**, logged in as you, with **many agents at once**,
**nothing sent anywhere**, **nothing a page can notice**, and **you in control**.

Paddock is a fork of [browser-harness](https://github.com/browser-use/browser-harness) (MIT) by Browser Use,
rebuilt for parallel agents, speed and privacy. It is independent and not affiliated with Browser Use.

```bash
paddock <<'PY'
new_tab("https://news.ycombinator.com")   # prints: tab t3
print(snapshot())                          # [r1] link "Hacker News" ...
PY
paddock t3 <<'PY'                          # the next call continues in the same tab
print(click("r1"))                         # waits until clickable, clicks, prints what changed
PY
```

## Set up in one command

```bash
uv tool install --python 3.12 --force -e /path/to/paddock
paddock setup claude      # or: codex, cursor
```

`setup` installs the skill, adds a short routing rule to your agent's global instructions ("paddock", "browser
harness", "use my browser" → Paddock, not Claude in Chrome or the DevTools MCP), and for Claude Code a SessionEnd
hook that tidies the session's tabs. Re-run it any time; `--dry-run` shows what it would change, `--mcp` also
registers the MCP server. Chrome needs `chrome://inspect/#remote-debugging` ticked once, then asks "Allow remote
debugging?" once per run. Details: [install.md](install.md).

## Watch and step in

```bash
paddock watch
```

A local page with every agent tab live, the questions agents are waiting on (approve, deny or "done" with a note),
and what each agent did. Take over, pause, close, or **replay** any tab: agent tabs are recorded locally (rrweb,
invisible to pages, passwords masked), so you can scrub through exactly what happened (`paddock replay t3`).
Only on 127.0.0.1, behind a random token. From a terminal: `paddock log -f`, `paddock answer t3 done`,
`paddock pause t3`, `paddock release --task checkout`.

**In Chrome itself:** `paddock setup extension` adds a small extension that puts each agent's tabs in a named,
coloured tab group and shows waiting questions on its toolbar button, where you can answer them.

## Do it once, replay it forever

```bash
paddock save t3 expenses                    # what the agent just did in tab t3 → .paddock/workflows/expenses.py
paddock run expenses amount=42              # replays in seconds, no model, no tokens
paddock record expenses https://app.example # or: you do it once in Chrome while paddock watches
```

The saved file is plain Python: each step finds its element again by role and name, typed values become
parameters, logins stay references. If the site changed and a step fails, the run stops there and the agent
finishes by hand and saves again. `paddock guide workflows`.

## Logins without showing the agent

```bash
paddock secrets init        # .paddock/.env in this repository, private and gitignored
```

```
GITHUB_USERNAME=me@example.com
GITHUB_PASSWORD=...
GITHUB_TOTP=JBSWY3DP...     # optional: paddock makes the 6-digit code
GITHUB_URL=github.com       # optional: never filled anywhere else
```

Agents call `login("github")` (multi-step forms and one-time codes included) or `fill_secret(ref, "github.password")`.
Values go straight into the page: never returned, journaled, saved in workflows or shown in replays, and printed as
`•••` if they reach a script's output. `paddock guide logins`.

## What agents get

| | |
|---|---|
| **Act and observe** | `click(ref)` waits until the element is clickable, clicks like a person and returns what changed: one call instead of click, wait, snapshot. `observe()` after anything else. |
| **Read, not scrape** | `read()` gives the main content as markdown, `table()` a table's rows, `responses("api/")` the JSON the page itself fetched. |
| **Iframes** | Same-site and cross-site iframes are in `snapshot()` (`f1:r3`) and their refs click and fill. |
| **The person** | `ask_human("Please log in")` hands the tab over and waits; payment clicks wait for approval (`PD_CONFIRM`). |
| **Separate profiles** | `new_tab(url, context="fresh")` has none of your logins; `context="b"` is a second account, reused by name. |
| **Tasks** | `new_tab(..., task="x")` and `release_tabs(task="x")` tidy a whole task; the SessionEnd hook tidies a whole session. |
| **Guardrails** | `PD_DENY` / `PD_ALLOW` sites, `PD_READONLY=1` (look, don't act), and a local journal of every action. |
| **Named tabs** | `new_tab(url, name="checkout")`, then `paddock @checkout`: survives an agent forgetting its handle. |
| **Smaller looks** | `snapshot(within="#results")`, `snapshot(viewport=True)`; `capture_screenshot(annotate=True)` draws refs on the image. |
| **Debugging** | `network_log()`, `perf()`, `perf_trace()`, `console_log()`: all local. `paddock guide debugging`. |

## What's different from browser-harness

| | browser-harness | Paddock |
|---|---|---|
| Parallel agents | Told apart by `BH_OWNER`, else the host's session id. Claude Code sub-agents share their parent's id, so they drive one "current tab" and collide | Every script names its tab (`paddock t3`). Nothing depends on agent identity |
| Per-call overhead | 172 ms | 33 ms (a warm, pre-imported interpreter forks per script) |
| Telemetry and network | PostHog telemetry on by default, PyPI checks, Browser Use Cloud | None. A test fails if any code can reach a non-local host |
| Page footprint | Rewrites every tab title (🐴), enables `Runtime` on every tab, runs `js()` in the page's world | No title edits, no `Runtime.enable`, harness JS in an isolated world |
| Seeing a page | Filter `Accessibility.getFullAXTree` in code | `snapshot()` → `[r12] button "Save"`, `click("r12")` returns the diff |
| Visibility | None | `paddock watch`, `paddock log`, a daily action journal |
| Finding the tool | Agents often picked another browser tool | `paddock setup` + a skill and MCP server that name the trigger phrases |

## Benchmarks

Measured with this repo's `bench/` scripts against headless Chromium on a 2-core Linux box. Each call is a separate
CLI process, as in real agent use.

**Parallel agents** (`bench/parallel.py`: each agent types, clicks and reads back a value unique to it; a call fails
if it errors or sees another agent's page or value):

| Agents | Identity | browser-harness errors | Paddock errors | browser-harness p50/call | Paddock p50/call |
|---|---|---|---|---|---|
| 8 | Claude Code sub-agents (shared session id) | **87.5%** | **0%** | 1.37 s | 0.38 s |
| 8 | none (plain shell) | **88.9%** | **0%** | 1.62 s | 0.38 s |
| 8 | each sets its own owner (upstream's best case) | 0% | 0% | 1.00 s | 0.38 s |
| 16 | upstream best case vs Paddock with no identity | 0% | 0% | 2.22 s | 0.75 s |
| 1 | | 0% | 0% | 0.21 s | 0.085 s |

**Per call**: an empty script takes 172 ms with browser-harness, 60 ms with Paddock cold and 33 ms warm.

**Tokens to read a page and click one element** (`bench/tokens.py`): Wikipedia article ~10,900 → ~2,200 tokens
(80% less; snapshot caps at 300 lines), GitHub sign-in ~200 → ~100. Skill file 11.2 KB → 3.5 KB.

**Real tasks** (`bench/eval.py`): five local sites (a shop order, an inbox, a signup form, a report loaded by fetch,
three forms filled by parallel sub-agents) given to Claude Code with one browser tool; the sites check the result.
`--check` proves every task is solvable through Paddock; run `--tool paddock` and `--tool browser-harness` with the
`claude` CLI to compare success rate, tokens and time on your machine.

## How it works

- `paddock` hands the script to a warm interpreter that forks a fresh child per script, or runs it cold when none is
  up; helpers are pre-imported ([SKILL.md](SKILL.md)).
- A daemon holds **one** CDP connection to Chrome and hands out tabs as handles (`t1`, `t2`, ...), each with its own
  session, events, dialogs, journal and recent responses. Handles survive daemon restarts.
- Tab sessions enable only `Page`, `Network` and auto-attach. `js()`, `snapshot()` and refs live in an isolated world.
- Read-only calls are retried when a navigation swaps the document; a lost isolated world is recreated.
- Background tabs: agent tabs use focus emulation, so Chrome does not slow them (`PD_KEEP_ACTIVE=0` turns it off).
  `paddock check-throttle` measures your Chrome with and without it.
- Guides for browser mechanics: `paddock guide`. Safety settings: `paddock guide safety`.

## Privacy

Paddock makes no network requests of its own: no telemetry, update checks, crash reports or cloud services
(`tests/unit/test_privacy.py`). Pages see your Chrome as it is: no added headers, no title changes, no `Runtime`
domain, JavaScript in an isolated world (`tests/integration/test_snapshot.py::test_the_page_sees_no_harness`
checks this with a page-side detector). The journal and dashboard stay on this machine; typed text is never
recorded, only its length. Paddock cannot hide who you are from a site: it drives your own logged-in profile.

## Development

`uv run --with pytest --with mcp==2.1.1 python -m pytest tests/unit` (no browser), `PD_TEST_CHROME=/path/to/chrome`
for `tests/integration` and the benchmarks. CI runs all three, and the 8-agent benchmark must stay at 0 errors.
See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
