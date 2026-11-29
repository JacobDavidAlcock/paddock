"""`paddock setup claude|codex|cursor`: install paddock where an agent looks, so it picks paddock.

Agents choose a browser tool from what their host tells them: installed skills, global instructions
and MCP servers. "Use browser harness" lost to Claude in Chrome or the Chrome DevTools MCP because
nothing told the agent those words mean this tool. Setup fixes that in one command: the skill (whose
description carries the trigger phrases), a short routing rule in the agent's global instructions,
and, for Claude Code, a SessionEnd hook that tidies the session's tabs. Re-running it updates in place."""
import json, os, shutil, subprocess, sys
from importlib import resources
from pathlib import Path

ROUTING = (
    "## Browser\n"
    "When I say paddock, browser harness, \"use my browser\", \"my Chrome\" or \"logged in as me\", or a task needs my "
    "logged-in sessions, use the `paddock` CLI (see the paddock skill). Do not use Claude in Chrome, the Chrome "
    "DevTools MCP or another browser tool for that unless I ask for it by name.\n"
)
START, END = "<!-- paddock:start -->", "<!-- paddock:end -->"
HOOK = "paddock release --hook"


def _skill_text():
    return resources.files("paddock").joinpath("SKILL.md").read_text(encoding="utf-8")


def _write(path, text, dry):
    """Atomic: an interrupted setup never leaves a half-written CLAUDE.md or settings.json."""
    if dry:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.paddock-tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)


def _block(path, body, dry):
    """Put `body` between paddock's markers in `path`, replacing an earlier copy; the rest is left alone."""
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    block = f"{START}\n{body.rstrip()}\n{END}\n"
    start = old.find(START)
    end = old.find(END, start + len(START)) if start >= 0 else -1
    if start >= 0 and end >= 0:  # only a well-formed earlier block is replaced; stray markers are left as they are
        new = old[:start] + block + old[end + len(END):].lstrip("\n")
    else:
        new = (old.rstrip("\n") + "\n\n" if old.strip() else "") + block
    if new != old:
        _write(path, new, dry)
    return new != old


def _hook(settings, dry):
    """Add the SessionEnd hook that releases the session's tabs, unless it is there already."""
    try:
        data = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
    except ValueError:
        return "skipped: settings.json is not valid JSON"
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict) \
            or not isinstance(data.get("hooks", {}).get("SessionEnd", []), list):
        return "skipped: settings.json has an unexpected shape; add the hook by hand: " + HOOK
    groups = data.setdefault("hooks", {}).setdefault("SessionEnd", [])
    if any(isinstance(g, dict) and isinstance(h, dict) and HOOK in (h.get("command") or "")
           for g in groups for h in (g.get("hooks") or [])):
        return "already there"
    groups.append({"hooks": [{"type": "command", "command": HOOK}]})
    _write(settings, json.dumps(data, indent=2) + "\n", dry)
    return "added"


def _alias(dry):
    """`browser-harness` on PATH, pointing at paddock: agents that remember the old command still land here."""
    if shutil.which("browser-harness"):
        return "skipped: a browser-harness command already exists"
    target = shutil.which("paddock")
    if not target:
        return "skipped: paddock is not on PATH"
    link = Path(target).with_name("browser-harness")
    if not dry:
        link.symlink_to(target)
    return f"{link} -> {target}"


def claude(opts):
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    done = []
    skill = home / "skills" / "paddock" / "SKILL.md"
    _write(skill, _skill_text(), opts.dry_run)
    done.append(f"skill        {skill}")
    if opts.memory:
        changed = _block(home / "CLAUDE.md", ROUTING, opts.dry_run)
        done.append(f"routing rule {home / 'CLAUDE.md'}" + ("" if changed else " (unchanged)"))
    if opts.hook:
        done.append(f"session hook {home / 'settings.json'}: {_hook(home / 'settings.json', opts.dry_run)}")
    if opts.mcp:
        cmd = ["claude", "mcp", "add", "--scope", "user", "paddock", "--", "paddock-mcp"]
        if shutil.which("claude") and not opts.dry_run:
            r = subprocess.run(cmd, capture_output=True, text=True)
            done.append("mcp server   " + ("added" if r.returncode == 0 else (r.stderr or r.stdout).strip()[:200]))
        else:
            done.append("mcp server   run: " + " ".join(cmd))
    if opts.alias:
        done.append(f"alias        {_alias(opts.dry_run)}")
    return done


def codex(opts):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    skill = home / "skills" / "paddock" / "SKILL.md"
    _write(skill, _skill_text(), opts.dry_run)
    done = [f"skill        {skill}"]
    if opts.memory:
        changed = _block(home / "AGENTS.md", ROUTING, opts.dry_run)
        done.append(f"routing rule {home / 'AGENTS.md'}" + ("" if changed else " (unchanged)"))
    if opts.alias:
        done.append(f"alias        {_alias(opts.dry_run)}")
    return done


def cursor(opts):
    path = Path.home() / ".cursor" / "mcp.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError:
        return [f"skipped: {path} is not valid JSON"]
    data.setdefault("mcpServers", {})["paddock"] = {"command": "paddock-mcp"}
    _write(path, json.dumps(data, indent=2) + "\n", opts.dry_run)
    return [f"mcp server   {path}",
            "routing rule add this to Cursor Settings > Rules > User Rules:\n\n" + ROUTING]


def run_cli(args):
    import argparse
    ap = argparse.ArgumentParser(prog="paddock setup", description="Install paddock where your agent looks for tools.")
    ap.add_argument("agent", choices=("claude", "codex", "cursor"))
    ap.add_argument("--no-memory", dest="memory", action="store_false", help="do not add the routing rule to global instructions")
    ap.add_argument("--no-hook", dest="hook", action="store_false", help="Claude Code: no SessionEnd hook")
    ap.add_argument("--mcp", action="store_true", help="Claude Code: also register the MCP server")
    ap.add_argument("--alias", action="store_true", help="also install a `browser-harness` command that runs paddock")
    ap.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    opts = ap.parse_args(args)
    done = {"claude": claude, "codex": codex, "cursor": cursor}[opts.agent](opts)
    print(("would set up" if opts.dry_run else "set up") + f" paddock for {opts.agent}:")
    for line in done:
        print("  " + line)
    if not shutil.which("paddock"):
        print("\nnote: `paddock` is not on PATH yet: uv tool install -e /path/to/paddock", file=sys.stderr)
    return 0
