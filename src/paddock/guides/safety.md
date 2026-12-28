# Safety: approvals, limits and the journal

Agents act as the person, in their own browser. These settings decide how far they can go. Set them in the
environment of the agent's shell (or the daemon's, for the daemon-side ones) and run `paddock --reload` after
changing a daemon setting.

## Approvals (`PD_CONFIRM`, per call)

`click(ref)` checks what the click commits to and asks the person first, through `ask_human()`:

- `payments` (default): buttons that pay, buy, place an order, subscribe, donate or transfer, and submitting a form
  with card fields.
- `destructive`: also delete, remove, cancel subscription, close account, unsubscribe.
- `all`: also every form submit.
- `off`: never ask.

The person approves in a pop-up, in `paddock watch` or in the Chrome extension. A yes in chat does not count, and
`paddock answer t3` can deny but not approve: an agent could run it too. An approval the agent does not collect within
5 minutes expires. A denial raises `denied-by-person: ... Nothing was clicked.`: stop and tell the user.

## Sites (`PD_DENY`, `PD_ALLOW`, daemon)

Comma-separated hosts; `bank.com` matches its subdomains too, globs work (`*.internal.*`).

- `PD_DENY=bank.com,paypal.com`: agents may not open these.
- `PD_ALLOW=github.com,linear.app`: agents may open only these.

`goto_url`/`new_tab` to a refused site fail with `blocked-domain` and send nothing. A link that leads there is left
for about:blank, and the next command reports it once.

## Read-only (`PD_READONLY=1`, daemon)

Agents can look (snapshot, read, screenshots, `js`) but every input event, file upload and DOM change through the
helpers is refused with `read-only`. `js()` still runs: scripts are trusted code.

## The person can step in

- `paddock watch`: every agent tab live; Take over (pause + bring to front), Pause, Resume, Close.
- A paused tab refuses agent commands with `tab-paused`; agents should wait and retry.
- `ask_human("...")` asks the person and waits. While `paddock watch` is on screen the question shows there, with a
  desktop notification. Otherwise a pop-up asks, with the buttons **Answer in chat** and **Done**.
- If they choose **Answer in chat**, `ask_human()` raises `answer-in-chat`: ask them in the conversation.
- On Linux the pop-up needs `zenity` or `kdialog`. Without one, or over SSH, open `paddock watch` to answer.
- `PD_POPUP=0` turns pop-ups off, `PD_NOTIFY=0` pop-ups and notifications (daemon).

## Logins

Logins live in `.paddock/.env` in the repository (`paddock guide logins`): values go into the page and never
back to the agent, into the journal, a workflow or a replay's password fields, and a login bound to a site is
refused anywhere else.

## Replays

Agent tabs are recorded with rrweb in the harness's isolated world (pages cannot see it; password fields masked)
to `~/.config/paddock/tmp/replays/`, kept `PD_REPLAY_DAYS` (default 3); `PD_REPLAY=0` turns recording off.

## The journal

Every agent action is recorded per tab (`journal()`, `paddock log [t3|all] [-f]`) and appended to a daily file
under `~/.config/paddock/tmp/journal/` (kept `PD_JOURNAL_DAYS`, default 7; `PD_JOURNAL=0`: memory only). Typed text
is never recorded, only its length; key presses of single characters show as `(char)`.

## What these protect against

Approvals, pauses and site limits guard against an agent's mistakes: a wrong button, a site it should not touch, a
step it should have asked about. They are not a wall against a hostile program running as you: anything with your
user's access to this machine can talk to the daemon directly, as `paddock watch` does.
