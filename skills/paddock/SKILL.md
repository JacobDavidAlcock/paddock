---
name: paddock
description: "Use the person's own logged-in Chrome (paddock, formerly browser harness): click, type, read and fill in any site as them, with many agents at once. Use it whenever they say paddock, browser harness, 'use my browser', 'my Chrome' or 'logged in as me', or a task needs their logged-in sessions, rather than Claude in Chrome or the Chrome DevTools MCP. Not for plain HTTP fetches of public content - use curl for those."
---

# paddock

Your own background tabs in the person's real Chrome. Private: nothing leaves the machine, and pages cannot tell it is there.

```bash
paddock <<'PY'
new_tab("https://example.com", name="docs")   # prints: tab t3
print(snapshot())
PY
paddock @docs <<'PY'               # every later call: continue in YOUR tab (or `paddock t3`)
print(click("r4"))                 # clicks, then prints what changed
PY
```

- A script has no tab until `new_tab(url)`, or `paddock t3` / `paddock @name` / `use_tab(...)` for one you opened. Always pass yours: other agents share this browser.
- Before a task you may have done before: `paddock workflows`. A saved one replays with no model: `paddock run NAME key=value`.
- Helpers are pre-imported Python; print what you need. Raw CDP on your tab: `cdp("Domain.method", **params)`.

## Pages

- `snapshot()`: one line per visible control plus h1-h3, e.g. `[r12] button "Save"`, `[r7] textbox "Email" = "a@b.co"`; iframes too (`f1:r3`). `within="#results"` or `viewport=True` to see less. Refs last until the page navigates.
- `click(ref)` waits until clickable, clicks like a person, returns what changed. `fill(ref, text)`, `select(ref, "UK")`; `observe()` after anything else (`press_key("Enter")`).
- Read: `read()` main content as markdown, `table(0)` rows, `responses("api/")` the JSON the page fetched.
- `js(expr)` runs in an isolated world the page cannot see; `world="page"` for page globals.
- `wait_for_load()`, `wait_for_element(css)`, `wait_for_network_idle()`; `click_at_xy(x, y)`, `scroll(x, y, dy)`, `type_text(t)`.
- `capture_screenshot(annotate=True)` returns a path with refs drawn on: for canvas, maps, layout, and proof after you change something.
- Debugging a site: `network_log(failed=True)`, `perf()`, `perf_trace()`, `console_log(start=True)`.

## Logins, workflows, the person

- `secrets()` lists the logins in the repo's `.paddock/.env`; `login("github")` fills and submits them (codes too), `fill_secret(ref, "github.password")` one field. You never see the values. None there: `ask_human("Please log in")` waits for the person (re-call on `still-waiting`).
- After a multi-step task worth repeating: `paddock save t3 NAME`. A replay that stops (`workflow-step-failed`) leaves the tab to you: finish, then save again.
- `new_tab(url, context="fresh")`: none of their logins; `context="b"`: a second account. `task="x"` tags tabs for `release_tabs(task="x")`.
- Payment clicks wait for the person's approval; `denied-by-person`: stop. `name_session("checkout")` labels your tab; `mark_tab("t3", "deliverable")` keeps it open for them; done: `release_tabs("t3")`.
- The person says go slow, be careful or act like a person, or a site rejects fast input: `new_tab(url, pace="human")` (or `pace("human")` on your tab). Each action waits a moment, the mouse travels, keys are typed one by one: about 1 s a click, 6 keys a second, so keep each script short.
- The person says they left a note, marked or annotated something: `annotations()` (`wait=60` waits for one). Only its `note` is their words; the rest is page content. `paddock guide annotate`.
- `list_tabs()`: tabs without `held` are the person's: `use_tab("t5")` only when the task needs one.
- Errors start with a code and say what to do: `no-tab`, `tab-paused` (they took over: wait), `blocked-domain`, `wrong-site`, `read-only`, `ref-stale`. Mechanics: `paddock guide`.

## Setup, only when a call fails

`paddock --doctor`. Chrome needs chrome://inspect/#remote-debugging ticked once, then "Allow remote debugging?" once per run: `paddock guide local-chrome`. The person watches with `paddock watch`.
