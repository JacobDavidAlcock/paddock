---
name: paddock-install
description: Install paddock and connect it to a browser fast.
---

# paddock install

Use once. For browser work, read `SKILL.md`.

## Fast path

```bash
uv tool install --python 3.12 paddock-browser   # or from a checkout: uv tool install --python 3.12 --force -e .
paddock <<'PY'
new_tab("about:blank")
PY
```

### On Windows

The same commands work in Git Bash, which is the shell Claude Code uses on Windows. In PowerShell, pipe a here-string
instead, and set `$OutputEncoding` first: PowerShell 5.1 otherwise turns every non-ASCII character in your script into `?`.

```powershell
$OutputEncoding = [Text.UTF8Encoding]::new()
@'
new_tab("about:blank")
'@ | paddock
```

Install with a Python from uv or python.org, not the Microsoft Store one. The Store Python takes about twice as long
to start, and every `paddock` call starts one. `uv tool install --python 3.12` above does this.

If that prints a tab handle (`tab t1`), make your agent pick paddock and stop:

```bash
paddock setup claude      # or: codex, cursor
```

It installs the skill, adds a routing rule to the agent's global instructions (so "paddock", "browser harness",
"use my browser" mean this tool, not Claude in Chrome or the DevTools MCP) and, for Claude Code, a SessionEnd hook
that tidies the session's tabs. `--dry-run` shows the changes first; `--no-memory` / `--no-hook` skip parts; `--mcp`
also registers the MCP server; `--alias` adds a `browser-harness` command that runs paddock. Remove an old
`browser-harness` or `browser-use` skill directory if the agent keeps picking it.

Then open `paddock watch` to follow your agents live. While it is open, their questions and approvals show there.
Otherwise a pop-up asks you.

Optional, in each repository where agents should log in for you: `paddock secrets init`, then fill in
`.paddock/.env` (`paddock guide logins`).

Optional, the Chrome extension: `paddock setup extension`, then in Chrome open `chrome://extensions`, turn on
Developer mode, choose Load unpacked and pick the folder it prints. Agent tabs then sit in named, coloured tab
groups, and the toolbar button shows and answers agents' questions. Press `Alt+A` (`Option+A` on a Mac) to pick an
element and leave a note for an agent (`paddock guide annotate`). The extension reads Chrome's target list (the
"debugger" permission) only to match tabs; it never attaches to a page itself.

After you upgrade paddock, run `paddock setup extension` again, then click the reload icon on Paddock at
`chrome://extensions`. If `Alt+A` does nothing afterwards, set it at `chrome://extensions/shortcuts`: Chrome can leave a
new shortcut empty when it updates an extension.

## Recording consent

Run `paddock recordings`. If it reports `(default)`, ask the user once:

> Enable local browser recordings? This saves screenshots and action traces on
> this machine, which may include sensitive page content, so you can later ask
> "show me what you did" or request a video. Videos are never generated
> automatically. [y/N]

Default to no. Run `paddock recordings enable` only after yes; otherwise
`paddock recordings disable`.

## If Chrome blocks it

If Chrome is closed, skip this: paddock ticks the checkbox below in Chrome's
Local State and launches Chrome in the background. Only the one
"Allow remote debugging?" dialog remains, once per Chrome run (and again after
`paddock --reload`, which opens a new connection). Set
`PD_PRESET_INSPECT_TOGGLE=0` to keep paddock from editing Local State.

If Chrome is already running:

1. Open `chrome://inspect/#remote-debugging`.
2. Tick "Allow remote debugging for this browser instance".
3. Retry, and click Allow on Chrome's popup.

On macOS, `paddock mac-approve` clicks that popup while the first command waits
(it needs Accessibility permission for the app running the CLI; it says so if missing).
Details: `paddock guide local-chrome`.

## Background tabs

Agent tabs run in the background, and Chrome slows hidden tabs: on Chrome 158 a hidden tab runs about 5 timers a
second and no animation frames. So paddock shows each agent tab to its page as visible and focused (focus emulation),
which makes every `observe()` about 0.6 s faster. Set `PD_KEEP_ACTIVE=0` to turn that off. `paddock check-throttle`
measures your Chrome with and without it, and says when `PD_TAB_WINDOW=1` (each agent tab in its own window) helps more.

## Another browser, no popups

Launch a Chromium-family browser with `--remote-debugging-port=9333 --user-data-dir=<a non-default dir>`
and set `PD_CDP_URL=http://127.0.0.1:9333` (or `PD_CDP_WS=ws://...`). Give it its own daemon with `PD_NAME=work`.

## If still broken

```bash
paddock --doctor
```

- `chrome running` FAIL: ask the user to open Chrome.
- `daemon alive` FAIL: the remote-debugging permission is missing, Chrome is closed, or the CDP endpoint is unreachable.
- Snap Chromium on Linux: `paddock doctor --fix-snap`.

For orchestrators: `PD_NAME=<daemon> paddock doctor --json --require-existing-daemon` prints a JSON report and
exits nonzero unless that exact daemon has a live browser connection; it never starts another one.

State lives under `${XDG_CONFIG_HOME:-~/.config}/paddock` (agent workspace, runtime sockets, logs, screenshots);
override with `PD_HOME`. Nothing in it is ever sent anywhere.

Long-running hosts: `PD_IDLE_TIMEOUT=<seconds>` makes idle daemons exit; a daemon spawned with `PD_OWNS_BROWSER=1`
and `PD_CDP_WS` for a browser you launched defaults to 30 min and closes that browser. On a user's Chrome, each idle
exit means another Allow popup on the next call.
