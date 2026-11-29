---
name: paddock
description: "Use the person's own logged-in Chrome (paddock, formerly browser harness): click, type, read and fill in any site as them, with many agents at once. Use it whenever they say paddock, browser harness, 'use my browser', 'my Chrome' or 'logged in as me', or a task needs their logged-in sessions, rather than Claude in Chrome or the Chrome DevTools MCP. Not for plain HTTP fetches of public content - use curl for those."
---

# paddock

Your own background tabs in the person's real Chrome. Private: nothing leaves the machine, and pages cannot tell it is there.

```bash
paddock <<'PY'
new_tab("https://example.com")     # prints: tab t3
print(snapshot())
PY
paddock t3 <<'PY'                  # every later call: continue in YOUR tab
print(click("r4"))                 # clicks, then prints what changed
PY
```

- A script has no tab until `new_tab(url)`, or `paddock t3` / `use_tab("t3")` for one you opened. Always pass your handle: other agents share this browser. Never use another agent's handle.
- Helpers are pre-imported Python; print what you need. Raw CDP on your tab: `cdp("Domain.method", **params)`.

## Pages

- `snapshot()`: one line per visible control plus h1-h3, e.g. `[r12] button "Save"`, `[r7] textbox "Email" = "a@b.co"`; iframes too (`f1:r3`). Refs last until the page navigates (`ref-stale`: snapshot again).
- `click(ref)` waits until the element is clickable, clicks like a person and returns what changed (a new page: all of it). `fill(ref, text)`, `select(ref, "UK")`; after `press_key("Enter")` or anything else, `observe()` returns what changed.
- To read: `read()` gives the main content as markdown, `table(0)` a table's rows, `responses("api/")` the JSON the page fetched (often the cleanest data).
- `js(expr)` reads the DOM in an isolated world the page cannot see; `js(expr, world="page")` for page globals.
- `wait_for_load()`, `wait_for_element(css)`, `wait_for_network_idle()`; coordinates when refs do not fit: `click_at_xy(x, y)`, `scroll(x, y, dy)`, `type_text(t)`.
- `capture_screenshot(max_dim=1600)` returns a path: for layout, imagery, and proof after you change something. `page_info()`, `goto_url(url)`, `upload_file(css, path)`, `http_get(url)`.

## Tabs and the person

- `list_tabs()`: `{tab, url, title}` plus `held` (an agent drives it), `mark`, `label`, `task`. Tabs without `held` are the person's: `use_tab("t5")` only when the task needs one.
- `new_tab(url, context="fresh")`: none of their logins; `context="b"`: a separate profile, e.g. a second account. `task="x"` tags tabs for `release_tabs(task="x")`.
- Login, MFA, CAPTCHA or a choice only they can make: `ask_human("Please log in")` waits for them (re-call it on `still-waiting`). Payment clicks wait for their approval; `denied-by-person`: stop.
- `name_session("checkout")` labels your tab; `mark_tab("t3", "deliverable")` keeps it open for them. Done: `release_tabs("t3")`.
- Errors start with a code and say what to do: `no-tab`, `tab-closed`, `tab-paused` (they took over: wait), `blocked-domain`, `read-only`, `ref-stale`.
- Stuck on a mechanic: `paddock guide` (iframes, shadow-dom, dialogs, downloads, uploads, drag-and-drop, cookies, scrolling...).

## Setup, only when a call fails

`paddock --doctor`. Chrome needs chrome://inspect/#remote-debugging ticked once, then "Allow remote debugging?" once per run: `paddock guide local-chrome`. The person watches agents with `paddock watch`. Own helpers: `$PD_AGENT_WORKSPACE/agent_helpers.py`.
