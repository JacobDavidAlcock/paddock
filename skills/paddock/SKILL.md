---
name: paddock
description: "Drive the user's real Chrome, logged in as them, over CDP: click, type, navigate, read JS-rendered or logged-in pages. Many agents can use it at once. Not for plain HTTP fetches of public content - use curl for those."
---

# paddock

Your own background tabs in the user's real Chrome. Private: nothing leaves the machine, and pages cannot tell it is there.

```bash
paddock <<'PY'
new_tab("https://example.com")     # prints: tab t3
print(snapshot())
PY
paddock t3 <<'PY'                  # every later call: continue in YOUR tab
click("r4"); wait_for_load()
print(snapshot(diff=True))
PY
```

- A script has no tab until `new_tab(url)`, or `paddock t3` / `use_tab("t3")` for one you opened earlier. Always pass your handle: other agents share this browser and the handle keeps you on your page. Never use another agent's handle.
- Helpers are pre-imported Python; print what you need. Raw CDP on your tab: `cdp("Domain.method", **params)`.

## Pages

- `snapshot()`: one line per visible interactive element plus h1-h3, e.g. `[r12] button "Save"`, `[r7] textbox "Email" = "a@b.co"`. Act with `click("r12")`, `fill("r7", "text")`, `select("r3", "UK")`. Refs last until the page navigates (`ref-stale`: snapshot again). After an action, `snapshot(diff=True)` shows only what changed: the cheapest check.
- `wait_for_load()` after navigation, `wait_for_element(css)` for late-rendered UI, `wait_for_network_idle()` after submits.
- `js(expr)` reads the DOM in an isolated world the page cannot see. `js(expr, world="page")` for page globals (`window.__NEXT_DATA__`).
- Coordinates when refs do not fit (canvas, maps): `click_at_xy(x, y)`, `scroll(x, y, dy)`, `press_key("Enter")`, `type_text(t)`.
- `capture_screenshot(max_dim=1600)` returns a path: for layout or imagery, and as proof after you change something.
- `page_info()`: url, title, viewport, scroll; `{dialog}` while an alert is open. `goto_url(url)`, `upload_file(css, path)`, `http_get(url)` (no browser).

## Tabs

- `list_tabs()`: `{tab, url, title}` plus `held` (an agent drives it), `mark`, `label`, `current`. Tabs without `held` are the person's: take one with `use_tab("t5")` only when the task needs it.
- `name_session("checkout")` labels your tab. `mark_tab("t3", "deliverable")` keeps it open for the person; `"handoff"`: they should act in it now.
- Done, nothing pending: `release_tabs("t3")` closes unmarked tabs you opened and gives back the rest.
- Everything runs in the background. `activate_tab("t3")` only when the person asks to see it.

## Rules

- Login walls: stop and ask. Use SSO when Chrome is already signed in; stop for passwords, MFA, consent or an ambiguous account choice.
- Errors start with a code and say what to do next: `no-tab`, `tab-closed`, `tab-crashed`, `tab-changed`, `ref-stale`, `frame-not-yours`.
- Stuck on a browser mechanic: `paddock guide` lists guides (iframes, shadow-dom, dialogs, downloads, uploads, dropdowns, drag-and-drop, cookies, network-requests, scrolling, viewport, print-as-pdf, recordings); `paddock guide iframes` prints one.
- Task-specific helpers go in `$PD_AGENT_WORKSPACE/agent_helpers.py` (auto-imported).

## Setup, only when a call fails

- `paddock --doctor`. Chrome needs chrome://inspect/#remote-debugging ticked once, then asks "Allow remote debugging?" once per run: `paddock guide local-chrome`. macOS: `paddock mac-approve` while the call waits.
- Another browser: `PD_CDP_URL=http://127.0.0.1:9333` or `PD_CDP_WS=ws://...`; a separate daemon: `PD_NAME=work`.
- After editing paddock's own code: `paddock --reload`.
