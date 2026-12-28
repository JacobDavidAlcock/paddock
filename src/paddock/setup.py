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
    if sys.platform == "win32":  # a symlink needs admin there, and only .exe/.cmd names run
        link = Path(target).with_name("browser-harness.cmd")
        _write(link, f'@"{target}" %*\n', dry)
    else:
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


EXTENSION_ID = "ljccgmapcdldiehdgcjgdknkcipffafa"  # pinned by the "key" in extension/manifest.json
HOST_NAME = "com.paddock.host"
_MAC_BROWSERS = ("Google/Chrome", "Google/Chrome Beta", "Google/Chrome Canary", "Chromium", "BraveSoftware/Brave-Browser",
                 "Microsoft Edge", "Arc/User Data", "Vivaldi")
_LINUX_BROWSERS = ("google-chrome", "google-chrome-beta", "chromium", "BraveSoftware/Brave-Browser", "microsoft-edge", "vivaldi")
# Windows finds native hosts through HKCU\Software\<browser>\NativeMessagingHosts\<name>, not a folder
_WINDOWS_BROWSERS = ("Google\\Chrome", "Google\\Chrome Beta", "Google\\Chrome SxS", "Chromium", "BraveSoftware\\Brave-Browser",
                     "Microsoft\\Edge", "Vivaldi")


def _register_windows(manifest_path, dry):
    """Point each installed browser's registry key at the manifest. Returns the keys."""
    import winreg
    keys = []
    for browser in _WINDOWS_BROWSERS:
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"Software\\{browser}"))
        except OSError:
            continue  # not installed for this user
        key = f"Software\\{browser}\\NativeMessagingHosts\\{HOST_NAME}"
        if not dry:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, str(manifest_path))
        keys.append(f"HKCU\\{key}")
    return keys


def _host_dirs(extra=None):
    """NativeMessagingHosts folders of the Chromium-family browsers installed for this user (plus `extra`)."""
    if extra:
        return [Path(extra) / "NativeMessagingHosts"]
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
        return [base / b / "NativeMessagingHosts" for b in _MAC_BROWSERS if (base / b).is_dir()]
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return [base / b / "NativeMessagingHosts" for b in _LINUX_BROWSERS if (base / b).is_dir()]


def extension(opts):
    """Copy the extension to a stable folder and register its native host with each browser found."""
    from . import paths
    windows = sys.platform == "win32"
    home = paths.home_dir()
    target = home / "extension"
    done = []
    if not opts.dry_run:
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(resources.files("paddock").joinpath("extension"), target)
    done.append(f"extension    {target}")
    launcher = home / ("native-host.bat" if windows else "native-host")
    env = {k: os.environ[k] for k in ("PD_HOME", "PD_RUNTIME_DIR") if os.environ.get(k)}
    # A PD_NAME with no daemon yet became an owner alias at start-up (run.py): keep the name the caller gave.
    name = os.environ.get("PD_NAME_GIVEN") or os.environ.get("PD_NAME")
    if name and name != "default":
        env["PD_NAME"] = name
    # Chrome starts the host with its own environment: settings not given at setup must not leak in from it.
    stray = [k for k in ("PD_HOME", "PD_NAME", "PD_RUNTIME_DIR", "PD_TMP_DIR", "BH_HOME", "BU_NAME", "BH_RUNTIME_DIR",
                         "BH_TMP_DIR", "PADDOCK_HOME") if k not in env]
    if windows:  # Chrome runs a .bat through cmd; `set "K="` unsets
        keep = "".join(f'set "{k}="\n' for k in stray) + "".join(f'set "{k}={v}"\n' for k, v in env.items())
        _write(launcher, f'@echo off\n{keep}"{sys.executable}" -m paddock.native_host\n', opts.dry_run)
    else:
        import shlex
        keep = f"unset {' '.join(stray)}\n" + "".join(f"export {k}={shlex.quote(v)}\n" for k, v in env.items())
        _write(launcher, f"#!/bin/sh\n{keep}exec {shlex.quote(sys.executable)} -m paddock.native_host\n", opts.dry_run)
        if not opts.dry_run:
            os.chmod(launcher, 0o755)
    manifest = json.dumps({"name": HOST_NAME, "description": "Paddock: agent tabs and questions for the extension",
                           "path": str(launcher), "type": "stdio",
                           "allowed_origins": [f"chrome-extension://{EXTENSION_ID}/"]}, indent=2) + "\n"
    if windows and not opts.browser_dir:
        path = home / f"{HOST_NAME}.json"
        _write(path, manifest, opts.dry_run)
        keys = _register_windows(path, opts.dry_run)
        done += [f"native host  {k}" for k in keys] or ["native host  no Chromium-family browser found for this user"]
    else:
        dirs = _host_dirs(opts.browser_dir)
        for d in dirs:
            _write(d / f"{HOST_NAME}.json", manifest, opts.dry_run)
            done.append(f"native host  {d / (HOST_NAME + '.json')}")
        if not dirs:
            done.append("native host  no Chromium-family browser profile found; pass --browser-dir <its user data dir>")
    done.append("first time:  chrome://extensions → turn on Developer mode → Load unpacked → choose " + str(target))
    done.append("updating:    chrome://extensions → the reload icon on Paddock")
    return done


def run_cli(args):
    import argparse
    ap = argparse.ArgumentParser(prog="paddock setup", description="Install paddock where your agent looks for tools.")
    ap.add_argument("agent", choices=("claude", "codex", "cursor", "extension"))
    ap.add_argument("--browser-dir", help="extension: the browser's user data dir, if it is not a standard one")
    ap.add_argument("--no-memory", dest="memory", action="store_false", help="do not add the routing rule to global instructions")
    ap.add_argument("--no-hook", dest="hook", action="store_false", help="Claude Code: no SessionEnd hook")
    ap.add_argument("--mcp", action="store_true", help="Claude Code: also register the MCP server")
    ap.add_argument("--alias", action="store_true", help="also install a `browser-harness` command that runs paddock")
    ap.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    opts = ap.parse_args(args)
    done = {"claude": claude, "codex": codex, "cursor": cursor, "extension": extension}[opts.agent](opts)
    print(("would set up" if opts.dry_run else "set up") + f" paddock for {opts.agent}:")
    for line in done:
        print("  " + line)
    if not shutil.which("paddock"):
        print("\nnote: `paddock` is not on PATH yet: uv tool install paddock-browser", file=sys.stderr)
    return 0
