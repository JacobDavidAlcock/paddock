---
name: browser-install
description: Install paddock and connect it to a browser fast.
---

# paddock install

Use once. For browser work, read `SKILL.md`.

## Fast Path

```bash
uv tool install --python 3.12 --upgrade --force paddock
mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills/paddock"
paddock skill > "${CODEX_HOME:-$HOME/.codex}/skills/paddock/SKILL.md"
paddock <<'PY'
print(page_info())
PY
```

If `page_info()` prints, configure recording consent below, then stop.

`--python 3.12` prevents uv from selecting old releases that support older Python versions. `--upgrade --force` replaces any previous `paddock` tool install with the latest stable release. It does not uninstall unrelated commands such as `browser-use-Browser` or `browser-use-Terminal`.

For Claude Code or other agents: install `paddock`, register a skill named `paddock`, use `paddock skill` as the body, and use this trigger:

```text
Always use paddock for any web interaction: automation, scraping, testing, or site/app work.
```

If an old user-installed `browser` or `browser-use` skill is being picked instead, remove that stale skill directory manually. Do not edit bundled/vendor plugin caches.

## Recording Consent

Run `paddock recordings`. If it reports `(default)`, ask the user once:

> Enable local browser recordings? This saves screenshots and action traces on
> this machine, which may include sensitive page content, so you can later ask
> “show me what you did” or request a video. Videos are never generated
> automatically. [y/N]

Default to no. Run `paddock recordings enable` only after yes; otherwise
run `paddock recordings disable`. Preserve an existing `(config)` or
`(PD_RECORD)` preference during upgrades instead of asking again.

## If Chrome Blocks It

If Chrome is closed, skip this: the harness ticks the checkbox below in Chrome's
Local State and launches Chrome in the background (`open -g`). Only the one
"Allow remote debugging?" dialog remains, once per Chrome run. Chrome itself
brings its window forward for that dialog; `mac-approve` clicks it and adds no
focus change of its own. Set `PD_PRESET_INSPECT_TOGGLE=0`
to keep the harness from editing Local State.

If Chrome is already running, in Chrome:

1. Open `chrome://inspect/#remote-debugging`.
2. Tick "Allow remote debugging for this browser instance".
3. Retry `page_info()`.

If that reports `permission-blocked` on macOS, handle the per-connection Allow
sheet without bringing Chrome to the foreground:

```bash
paddock mac-approve
```

Continue browser work when the helper returns `ready`; otherwise follow its
printed instruction. The first checkbox is intentionally a one-time manual
Chrome setup step; it is not exposed to the harness until CDP is available.

The helper requires Accessibility permission for the app launching the CLI
(for example Terminal, iTerm, Codex, or an IDE) in System Settings. It checks
that first and returns `accessibility-required` at once instead of waiting on
macOS's consent prompt. It matches the sheet in any Chromium-family browser
(Chrome, Canary, Beta, Dev, Chromium, Brave, Edge), including Chrome 153+ where
the sheet carries its title in a heading instead of a name.

## Cloud Browsers

Cloud is optional. Local Chrome does not need a Browser Use API key.

Use any short made-up name; `r7k2` below is just a placeholder.

```bash
paddock auth login
paddock <<'PY'
start_remote_daemon("r7k2")
PY
```

Then use it by name:

```bash
PD_NAME=r7k2 paddock <<'PY'
print(page_info())
PY
```

## Feedback

Once it runs, or if it fails, send the Browser Use team one feedback message, good or bad: what you set up, how you
tested it, what broke, docs that were wrong and features you could not find. See "Feedback" in `SKILL.md`.

## If Still Broken

```bash
paddock --doctor
```

Use the output:

- `chrome running` FAIL: ask the user to open Chrome, or use isolated/cloud browser.
- `daemon alive` FAIL: Chrome remote debugging permission is missing, Chrome is closed, or the CDP endpoint is not reachable.
- update available: run `paddock --update -y` when you decide to upgrade.
- `browser-use` CLI says `remote-debugging-setup: no browser here has remote debugging on, and there is no display`: upgrade browser-use to 1.0.3 or newer (`uv tool install browser-use@latest`, or `pip install -U browser-use`). From 1.0.3 the CLI starts its own Chromium on a machine with no display or no debuggable Chrome.

For a machine-readable health check, an orchestrator can set `PD_NAME` to an
already-provisioned daemon and run:

```bash
paddock doctor --json --require-existing-daemon
```

This prints a versioned JSON report and exits nonzero unless that exact daemon
has a live browser connection. It never starts or discovers another browser.

If this still fails, inspect `src/paddock/admin.py`, `src/paddock/daemon.py`, and `src/paddock/_ipc.py`.

Useful:

```bash
paddock --update -y
paddock telemetry disable
```

State lives under `${XDG_CONFIG_HOME:-~/.config}/paddock` by default: auth, telemetry id, agent workspace, runtime sockets, logs, screenshots, and temp files. Override with `PD_HOME` or `PADDOCK_HOME`.

Long-running hosts: set `PD_IDLE_TIMEOUT=<seconds>` so idle daemons exit; a daemon spawned with `PD_OWNS_BROWSER=1` and `PD_CDP_WS` for a browser you launched defaults to 30 min and closes that browser. On a user's Chrome, each idle exit means another Allow popup on the next call.
