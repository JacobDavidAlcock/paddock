import os, re, sys, time
from io import StringIO

# Windows default stdout/stderr encoding is cp1252
# which can't encode many page titles (emoji, CJK, or anything
# else outside the locale charset). Force UTF-8 so `print(page_info())` and
# tracebacks carrying page titles don't UnicodeEncodeError on Windows. #124(4).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try: _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception: pass
# Scripts arrive as UTF-8 too (a cp1252 read turns "café" into "cafÃ©"); -sig drops PowerShell's BOM.
if hasattr(sys.stdin, "reconfigure"):
    try: sys.stdin.reconfigure(encoding="utf-8-sig")
    except Exception: pass

from . import _ipc


def _alias_named_local_daemon_to_owner():
    """`PD_NAME=<x>` on the local Chrome, with no daemon of that name, means owner x
    on the shared daemon instead of a second browser connection.

    Agents invent per-job names (`gmail1375`) to isolate work. On the local Chrome
    a second daemon isolates nothing more than an owner does, and each one costs
    another "Allow remote debugging?" dialog that brings Chrome to the front (3
    named daemons = 3 dialogs, measured). Remote and CDP daemons keep their names:
    a live daemon of that name, a name whose remote browser ended (it fails closed
    with remote-browser-ended instead of falling back to local Chrome),
    PD_CDP_URL/PD_CDP_WS, PD_REQUIRE_EXISTING_DAEMON=1 or PD_NAMED_LOCAL_DAEMON=1
    leaves PD_NAME alone. Runs before the modules that read PD_NAME at import, so
    it is silent: _print_owner_alias() says it when a script runs, under the CLI's
    name (help, doctor and a host that imports this module print nothing)."""
    global _owner_alias
    name = os.environ.get("PD_NAME")
    if not name or name == "default":
        return False
    if (os.environ.get("PD_CDP_URL") or os.environ.get("PD_CDP_WS")
            or os.environ.get("PD_REQUIRE_EXISTING_DAEMON") == "1"
            or os.environ.get("PD_NAMED_LOCAL_DAEMON") == "1"):
        return False
    try:
        if _ipc.ping(name, timeout=0.5) or _ipc.read_remote_marker(name) is not None:
            return False
    except Exception:
        return False
    os.environ.setdefault("PD_OWNER", name)
    os.environ["PD_NAME_GIVEN"] = name  # what the caller asked for, for tools that record it (setup extension)
    os.environ["PD_NAME"] = "default"
    _owner_alias = name
    return True


_owner_alias = None  # the PD_NAME that became an owner, for the notice when a script runs
_alias_named_local_daemon_to_owner()

from .admin import (
    _version,
    daemon_alive,
    ensure_daemon,
    require_existing_daemon,
    restart_daemon,
    run_doctor,
    run_doctor_fix_snap,
    run_doctor_json,
)
from . import recorder
from .helpers import *
from .naming import cli_name as _cli_name, named as _named

HELP = """Paddock

Read SKILL.md for the default workflow and examples.

Typical usage:
  paddock <<'PY'
  new_tab("https://example.com")
  print(page_info())
  PY

Helpers are pre-imported. The daemon auto-starts and connects to the running browser.

Commands:
  paddock --version        print the installed version
  paddock --doctor         diagnose install, daemon, and browser state
  paddock doctor           same as --doctor
  paddock doctor --json [--require-existing-daemon]
                                    print machine-readable runtime health
  paddock doctor --fix-snap   print how to fix Snap Chromium blocking CDP (Linux)
  paddock mac-approve         approve Chrome's macOS remote debugging sheet
  paddock skill               print the paddock skill text
  paddock guide [topic]       list the browser-mechanics guides, or print one
  paddock setup claude|codex|cursor   install the skill and routing rule so agents pick paddock
  paddock setup extension     the Chrome extension: agent tabs grouped and coloured, questions in the toolbar,
                              Alt+A to leave an agent a note on a page element
  paddock watch               open the live dashboard: every agent tab, questions waiting for you, activity
  paddock log [t3|all] [-n N] [-f]   recent agent actions (-f: follow)
  paddock answer t3 [done|deny] [note]   answer an agent waiting in ask_human()
  paddock pause t3 | resume t3       stop or let an agent drive a tab
  paddock release [t3 ...] [--task NAME] [--hook]   close what agents opened, give back the rest
  paddock check-throttle      measure how much this Chrome slows background agent tabs
  paddock secrets [init]      list this repository's logins (.paddock/.env), or create the file
  paddock save t3 NAME        save what was done in tab t3 as .paddock/workflows/NAME.py
  paddock run NAME [k=v ...]  replay a saved workflow with no model; `paddock workflows` lists them
  paddock record NAME [URL]   record what you do in a new tab as workflow NAME
  paddock replay t3 [--open]  build a replay of what happened in tab t3 (recorded locally)
  paddock recordings          show recording status and recent sessions
  paddock recordings --latest   print the newest recording directory
  paddock recordings enable   save browser actions locally by default
  paddock recordings disable  stop saving browser actions by default
  paddock video init <recording>      prepare a recording for editing
  paddock video review <recording>    compile and review the video
  paddock video export <recording> --reviewed   export a verified MP4
  paddock --reload         stop the daemon so next call picks up code changes
"""

USAGE = """Usage:
  paddock <<'PY'
  print(page_info())
  PY
"""


def _print_owner_alias():
    if _owner_alias:
        print(f"{_cli_name()}: PD_NAME={_owner_alias} has no browser of its own; using the shared local Chrome as owner {os.environ.get('PD_OWNER') or _owner_alias!r} (no extra Allow prompt). Set PD_NAMED_LOCAL_DAEMON=1 for a separate connection.", file=sys.stderr)


def _print_guide(args):
    from importlib import resources
    guides = resources.files("paddock").joinpath("guides")
    names = sorted(p.name[:-3] for p in guides.iterdir() if p.name.endswith(".md"))
    if not args:
        print("guides: " + ", ".join(names) + f"\n{_cli_name()} guide <topic> prints one.")
        return
    topic = args[0].removesuffix(".md")
    if topic not in names:
        sys.exit(f"no guide {topic!r}; guides: {', '.join(names)}")
    print(guides.joinpath(f"{topic}.md").read_text(encoding="utf-8"), end="")


def _person(req):
    """A request to the running daemon as the person: pauses and gates do not apply to it."""
    c, token = _ipc.connect(os.environ.get("PD_NAME", "default"), timeout=2.0)
    try:
        c.settimeout(10)
        r = _ipc.request(c, token, {"owner": "person", "person": True, **req})
    finally:
        c.close()
    if "error" in r:
        raise RuntimeError(r["error"])
    return r


def _log_line(e):
    t = time.strftime("%H:%M:%S", time.localtime(e["at"]))
    what = e["do"].replace("Input.", "").replace("Page.", "").replace("Runtime.", "") + (f"  {e['what']}" if e.get("what") else "")
    line = f"{t}  {e['tab']:<4} {what}  ({e['ms']} ms)"
    return line + (f"\n          ✗ {e['error']}" if e.get("error") else "")


def _person_cli(cmd, rest):
    try:
        if cmd == "release" and "--hook" in rest:  # Claude Code SessionEnd: {"session_id": ...} on stdin
            import json
            try:
                session = json.loads(sys.stdin.read() or "{}").get("session_id")
            except ValueError:
                session = None
            if session:
                try:
                    _person({"meta": "release_tabs", "release_owner": session})
                except (OSError, RuntimeError):
                    pass  # no daemon, nothing to tidy: a hook must never fail the session
            return 0
        if cmd == "release":
            task = rest[rest.index("--task") + 1] if "--task" in rest else None
            tabs = [a for a in rest if re.fullmatch(r"t\d+", a)]
            if not task and not tabs:
                print(f"usage: {_cli_name()} release [t3 ...] [--task NAME] [--hook]", file=sys.stderr)
                return 2
            r = _person({"meta": "release_tabs", "tabs": tabs, **({"task": task} if task else {})})
            for h, what in r["released"].items():
                print(f"{h}: {what}")
            return 0
        if cmd == "log":
            n = int(rest[rest.index("-n") + 1]) if "-n" in rest else 20
            tab = next((a for a in rest if re.fullmatch(r"t\d+", a)), None)
            seen = set()
            while True:
                for e in _person({"meta": "journal", "tab": tab, "limit": n})["journal"]:
                    key = (e["at"], e["tab"], e["do"])
                    if key not in seen:
                        seen.add(key)
                        print(_log_line(e), flush=True)
                if "-f" not in rest and "--follow" not in rest:
                    return 0
                time.sleep(1)
        tab = rest[0] if rest and re.fullmatch(r"t\d+", rest[0]) else None
        if not tab:
            print(f"usage: {_cli_name()} {cmd} t3" + (" [done|deny] [note]" if cmd == "answer" else ""), file=sys.stderr)
            return 2
        if cmd == "answer":
            answer = rest[1] if len(rest) > 1 and rest[1] in ("done", "approve", "deny") else "done"
            note = " ".join(rest[2:] if len(rest) > 1 and rest[1] in ("done", "approve", "deny") else rest[1:])
            ask = next((t.get("ask") for t in _person({"meta": "tabs"})["tabs"] if t["tab"] == tab), None)
            if not ask:
                print(f"{tab} is not waiting for you", file=sys.stderr)
                return 1
            r = _person({"meta": "answer", "tab": tab, "answer": answer, "note": note, "ask": ask["id"]})
            print(f"{tab}: {r['answer']} — {ask['message']}")
            return 0
        r = _person({"meta": cmd, "tab": tab})
        print(f"{tab}: {'paused' if r['paused'] else 'resumed'}")
        return 0
    except KeyboardInterrupt:
        return 0
    except (OSError, ConnectionError):
        print(f"{_cli_name()}: no paddock daemon is running", file=sys.stderr)
        return 1
    except RuntimeError as e:
        print(f"{_cli_name()}: {e}", file=sys.stderr)
        return 1


def _print_skill():
    from importlib import resources
    # SKILL.md is UTF-8 (contains emoji); locale-codec read crashes on gbk Windows
    print(resources.files("paddock").joinpath("SKILL.md").read_text(encoding="utf-8"), end="")


def _traced(name, fn):
    """Feed each helper call to the local recorder (a no-op unless recording is on)."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start = time.monotonic()
        result = fn(*args, **kwargs)
        recorder.observe(name, args, kwargs, round(time.monotonic() - start, 3))
        return result

    wrapper.__pd_traced__ = True
    return wrapper


def _install_helper_trace():
    from . import helpers

    g = globals()
    for name in dir(helpers):
        if name.startswith("_"):
            continue
        fn = g.get(name)
        if callable(fn) and not isinstance(fn, type) and not getattr(fn, "__pd_traced__", False):
            g[name] = _traced(name, fn)


def main(prog=None):
    """The CLI. prog: the command name a wrapping CLI prints in help, usage and hints (sets PD_CLI_NAME)."""
    if prog:
        os.environ["PD_CLI_NAME"] = prog  # env, so subcommands and the daemon it spawns say the same name
    _run(sys.argv[1:])


def _run(args):
    if args and args[0] in {"-h", "--help"}:
        print(_named(HELP))
        return
    if args and args[0] == "--version":
        print(_version() or "unknown")
        return
    if args and args[0] == "--doctor":
        sys.exit(run_doctor())
    if args and args[0] == "doctor":
        rest = args[1:]
        if rest == ["--fix-snap"]:
            sys.exit(run_doctor_fix_snap())
        if rest and set(rest).issubset({"--json", "--require-existing-daemon"}) \
                and "--json" in rest and len(rest) == len(set(rest)):
            sys.exit(run_doctor_json(require_existing_daemon="--require-existing-daemon" in rest))
        if rest:
            print(f"usage: {_cli_name()} doctor [--fix-snap|--json [--require-existing-daemon]]", file=sys.stderr)
            sys.exit(2)
        sys.exit(run_doctor())
    if args and args[0] == "mac-approve":
        from . import macos

        sys.exit(macos.run_cli(args[1:]))
    if args and args[0] == "skill":
        if len(args) != 1:
            print(f"usage: {_cli_name()} skill", file=sys.stderr)
            sys.exit(2)
        _print_skill()
        return
    if args and args[0] == "guide":
        _print_guide(args[1:])
        return
    if args and args[0] == "setup":
        from . import setup
        sys.exit(setup.run_cli(args[1:]))
    if args and args[0] == "watch":
        from . import watch
        port = args[args.index("--port") + 1] if "--port" in args else None
        watch.serve(port=port, open_browser="--no-open" not in args)
        return
    if args and args[0] == "check-throttle":
        from . import checks
        sys.exit(checks.run_cli(args[1:]))
    if args and args[0] == "secrets":
        from . import logins
        sys.exit(logins.run_cli(args[1:]))
    if args and args[0] in ("save", "run", "workflows"):
        from . import workflow
        sys.exit(workflow.run_cli(args[0], args[1:]))
    if args and args[0] == "replay":
        from . import replay
        sys.exit(replay.run_cli(args[1:]))
    if args and args[0] == "record":
        from . import workflow
        sys.exit(workflow.record_cli(args[1:]))
    if args and args[0] in ("log", "answer", "pause", "resume", "release"):
        sys.exit(_person_cli(args[0], args[1:]))
    if args and args[0] == "recordings":
        rest = args[1:]
        if rest == ["--latest"]:
            latest = recorder.latest_recording()
            if latest is None:
                print("no recordings found", file=sys.stderr)
                sys.exit(1)
            print(latest)
            return
        if rest in (["enable"], ["disable"]):
            enabled = rest == ["enable"]
            recorder.set_auto_recording(enabled)
            print(f"auto-recording preference {'enabled' if enabled else 'disabled'}")
            return
        if rest:
            print(f"usage: {_cli_name()} recordings [--latest|enable|disable]", file=sys.stderr)
            sys.exit(2)
        enabled, source = recorder.auto_recording_setting()
        print(f"auto-recording: {'on' if enabled else 'off'} ({source})")
        active = recorder.recording_dir()
        print(f"active: {active or 'none'}")
        recent = recorder.recordings()
        print(f"latest: {recent[0] if recent else 'none'}")
        return
    if args and args[0] == "video":
        from . import video

        sys.exit(video.run_cli(args[1:]))
    if args and args[0] == "--reload":
        from . import zygote
        zygote.stop()
        restart_daemon()
        print("daemon stopped — will restart fresh on next call")
        return
    if args and args[0] == "--debug-clicks":
        os.environ["PD_DEBUG_CLICKS"] = "1"
        args = args[1:]
    if args and args[0] == "--tab" and len(args) == 2:  # `paddock --tab checkout`: a handle or a tab name
        from . import helpers
        helpers._TAB.set(args[1])
        args = []
    if args and (re.fullmatch(r"t\d+", args[0]) or re.fullmatch(r"@[A-Za-z][\w-]*", args[0])):
        from . import helpers  # `paddock t3 <<'PY'` / `paddock @checkout <<'PY'`: the script continues in that tab
        helpers._TAB.set(args[0].lstrip("@"))
        args = args[1:]
    if not args and not sys.stdin.isatty():
        code = sys.stdin.read()
        if not code.strip():
            sys.exit(_named(USAGE))
    else:
        sys.exit(_named(USAGE))
    _print_owner_alias()
    try:
        if os.environ.get("PD_REQUIRE_EXISTING_DAEMON") == "1":
            require_existing_daemon()
        else:
            ensure_daemon()
    except RuntimeError as e:
        # Setup/permission errors are instructions for calling agent
        print(f"{_cli_name()}: {e}", file=sys.stderr)
        sys.exit(1)
    if not os.environ.get("PD_IN_ZYGOTE"):
        try:  # the next call skips Python's start-up and imports (zygote.py)
            from . import zygote
            zygote.spawn()
        except Exception:
            pass
    _install_helper_trace()
    redacting = _redact_secrets()
    try:
        exec(code, globals())
    except SystemExit:
        raise
    except BaseException:
        if not redacting:
            raise
        import traceback
        traceback.print_exc()  # while the streams still redact: an exception message can carry a secret
        sys.exit(1)
    finally:
        if redacting:
            sys.stdout, sys.stderr = sys.stdout._stream, sys.stderr._stream


def _redact_secrets():
    """With a .paddock/.env in reach, every value in it is replaced by ••• in this script's output."""
    try:
        from . import logins
        values = logins.values()
    except Exception:
        return False
    if not values:
        return False
    sys.stdout, sys.stderr = logins.Redacting(sys.stdout, values), logins.Redacting(sys.stderr, values)
    return True


if __name__ == "__main__":
    main()
