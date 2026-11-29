# Paddock ♞

Let Claude Code, Codex or Cursor drive **your real Chrome**, logged in as you, with **many agents at once**,
**nothing sent anywhere**, and **nothing a page can notice**.

Paddock is a fork of [browser-harness](https://github.com/browser-use/browser-harness) (MIT) by Browser Use,
rebuilt for parallel agents and privacy. It is independent and not affiliated with Browser Use.

```bash
paddock <<'PY'
new_tab("https://news.ycombinator.com")   # prints: tab t3
print(snapshot())                          # [r1] link "Hacker News" ...
PY
paddock t3 <<'PY'                          # the next call continues in the same tab
click("r1"); wait_for_load()
print(snapshot(diff=True))
PY
```

## What's different from browser-harness

| | browser-harness | Paddock |
|---|---|---|
| Parallel agents | Agents are told apart by `BH_OWNER`, else the host's session id. Claude Code sub-agents share their parent's id, so they drive one "current tab" and collide | Every script names its tab (`paddock t3`). Nothing depends on agent identity, so sub-agents need no setup |
| Telemetry | On by default (PostHog), plus feedback/run reports | None. A test fails if any code can reach a non-local host |
| Network calls | PyPI update checks, Browser Use Cloud (auth, remote browsers, captcha solver, cookie sync) | Only the browser's own traffic, plus `http_get` when you call it |
| Page footprint | Rewrites every tab title (🐴), enables `Runtime` on every tab, runs `js()` in the page's own world | No title edits, no `Runtime.enable`, harness JS in an isolated world the page cannot see |
| Reading a page | Filter `Accessibility.getFullAXTree` in code, then compute box centres | `snapshot()` → `[r12] button "Save"`, then `click("r12")` / `fill(...)` / `select(...)` |
| Skill file | 11.2 KB | 3.6 KB |

## Benchmarks

Measured on this repo's `bench/` scripts against headless Chromium on a 2-core Linux box (see `bench/`).
Each call is a separate CLI process, as in real agent use.

**Parallel agents** (`bench/parallel.py`: each agent opens its page, then types, clicks and reads back a value unique
to it; a call fails if it errors or sees another agent's page or value):

| Agents | Identity | browser-harness errors | Paddock errors | browser-harness p50/call | Paddock p50/call |
|---|---|---|---|---|---|
| 8 | Claude Code sub-agents (shared session id) | **87.5%** | **0%** | 1.37 s | 0.51 s |
| 8 | none (plain shell) | **88.9%** | **0%** | 1.62 s | 0.51 s |
| 8 | each sets its own owner (upstream's best case) | 0% | 0% | 1.00 s | 0.51 s |
| 16 | upstream best case vs Paddock with no identity | 0% | 0% | 2.22 s | 0.98 s |
| 1 | | 0% | 0% | 0.21 s | 0.11 s |

**Tokens to read a page and click one element** (`bench/tokens.py`: upstream's documented accessibility-tree workflow
vs `snapshot()` + `click(ref)`, code written plus output read):

| Page | browser-harness | Paddock | Saved |
|---|---|---|---|
| Wikipedia article | ~10,900 tokens | ~2,200 tokens | 80% (snapshot caps at 300 lines; `snapshot(limit=...)` for more) |
| GitHub sign-in | ~200 tokens | ~100 tokens | 51% |

## Install

```bash
uv tool install --python 3.12 --force -e /path/to/paddock
paddock skill > ~/.claude/skills/paddock/SKILL.md     # Claude Code; see install.md for Codex and MCP clients
```

Chrome needs `chrome://inspect/#remote-debugging` ticked once, then asks "Allow remote debugging?" once per run.
Full setup and troubleshooting: [install.md](install.md). MCP server: [docs/MCP.md](docs/MCP.md).

## How it works

- `paddock` reads a Python script on stdin and runs it with the helpers pre-imported ([SKILL.md](SKILL.md)).
- A daemon holds **one** CDP connection to Chrome, found through its `DevToolsActivePort` file, and hands out tabs
  as handles (`t1`, `t2`, ...), each with its own session, events and dialog state. Handles survive daemon restarts.
- Fresh tab sessions enable only `Page`, `Network` and auto-attach. `js()` and `snapshot()` run in an isolated world;
  refs live there, out of the page's reach.
- Read-only calls are retried when a navigation swaps the document under them; a lost isolated world is recreated.
- Agents add task-specific helpers to `~/.config/paddock/agent-workspace/agent_helpers.py`; the core stays untouched.
- Guides for browser mechanics (iframes, shadow DOM, dialogs, downloads, ...): `paddock guide`.

## Privacy

Paddock makes no network requests of its own: no telemetry, update checks, crash reports or cloud services.
`tests/unit/test_privacy.py` enforces this. Pages see your Chrome as it is: Paddock adds no headers, changes no
titles, enables no `Runtime` domain and keeps its JavaScript in an isolated world
(`tests/integration/test_snapshot.py::test_the_page_sees_no_harness` checks this with a page-side detector).
It cannot hide who you are from a site, because it drives your own logged-in profile.

## License

MIT. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
