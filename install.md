---
name: paddock-install
description: Install paddock and connect it to a browser fast.
---

# paddock install

Use once. For browser work, read `SKILL.md`.

## Fast path

From a checkout of this repository:

```bash
uv tool install --python 3.12 --force -e /path/to/paddock
paddock <<'PY'
print(new_tab("about:blank"))
PY
```

If that prints a tab handle (`tab t1`), register the skill and stop:

- Claude Code: a skill named `paddock` whose body is the output of `paddock skill`
  (`mkdir -p ~/.claude/skills/paddock && paddock skill > ~/.claude/skills/paddock/SKILL.md`).
- Codex: `mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills/paddock" && paddock skill > "${CODEX_HOME:-$HOME/.codex}/skills/paddock/SKILL.md"`.
- Cursor and other MCP clients: see `docs/MCP.md`.

Remove an old `browser-harness` or `browser-use` skill if the agent keeps picking it instead.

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
"Allow remote debugging?" dialog remains, once per Chrome run. Set
`PD_PRESET_INSPECT_TOGGLE=0` to keep paddock from editing Local State.

If Chrome is already running:

1. Open `chrome://inspect/#remote-debugging`.
2. Tick "Allow remote debugging for this browser instance".
3. Retry, and click Allow on Chrome's popup.

On macOS, `paddock mac-approve` clicks that popup while the first command waits
(it needs Accessibility permission for the app running the CLI; it says so if missing).
Details: `paddock guide local-chrome`.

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
