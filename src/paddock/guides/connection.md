# Connection & Tab Visibility

## Your tabs

The daemon holds one connection to the browser, shared by every agent. A script
has no tab until it opens one or names one, so agents never drive each other's
pages, whatever identity their host gives them.

```python
h = new_tab("https://example.com")   # background tab; prints "tab t3"
print(list_tabs())                   # {tab, url, title} + held / mark / label / current
```

Later calls continue in that tab: `paddock t3 <<'PY'` or `use_tab("t3")`.
To work in a tab the person already has open, take it with `use_tab("t5")`.

## Startup sequence

1. `paddock` calls `ensure_daemon()`; it reuses the running daemon, so Chrome asks to Allow only once per run.
2. `new_tab(url)` for a fresh tab, or `use_tab(handle)` for a listed one. Neither changes Chrome's visible tab; use `activate_tab(handle)` only for a user-requested visible switch.

## Bringing Chrome to front

If Chrome is behind other windows or on another desktop and the user explicitly wants it shown:

```python
import subprocess
subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'])
```

For normal agent work, do not activate Chrome. Screenshots and CDP input work
on your background tab; activate only for a page that demonstrably pauses
visibility-dependent rendering while hidden.
