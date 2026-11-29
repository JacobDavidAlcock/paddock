"""paddock filesystem layout."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def home_dir() -> Path:
    raw = os.environ.get("PD_HOME") or os.environ.get("PADDOCK_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return (Path(base).expanduser() / "paddock").resolve()
    return (Path.home() / ".config" / "paddock").resolve()


def make_private(path: Path) -> None:
    """Only this user may read or change `path`. On Windows chmod does not do that: a folder outside the
    profile (C:\\dev\\repo) lets every local user read what it holds, so the ACL is replaced instead."""
    if sys.platform != "win32":
        os.chmod(path, 0o700 if path.is_dir() else 0o600)
        return
    import getpass, subprocess
    user = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser()}".lstrip("\\")
    # No inherited entries, full control for this user, and none for the broad groups (Everyone, Authenticated Users,
    # Users) should a machine give them explicitly. SYSTEM and Administrators may stay: they can read any file anyway.
    subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:{'(OI)(CI)F' if path.is_dir() else 'F'}",
                    "/remove:g", "*S-1-1-0", "*S-1-5-11", "*S-1-5-32-545"], capture_output=True, check=True)


def ensure_private_dir(path: Path) -> Path:
    existed = path.exists()
    path.mkdir(parents=True, exist_ok=True)
    if not existed:
        try:
            make_private(path)
        except Exception:
            pass  # best effort: paddock's own dirs sit in the user's profile, private already on Windows
    return path


def config_dir() -> Path:
    raw = os.environ.get("PD_CONFIG_DIR")
    return ensure_private_dir(Path(raw).expanduser().resolve() if raw else home_dir())


def inspect_marker() -> Path:
    """Marker recording that the harness opened a chrome://inspect tab"""
    return config_dir() / "inspect-opened"


def runtime_dir() -> Path:
    raw = os.environ.get("PD_RUNTIME_DIR")
    return ensure_private_dir(Path(raw).expanduser().resolve() if raw else home_dir() / "runtime")


def tmp_dir() -> Path:
    raw = os.environ.get("PD_TMP_DIR")
    return ensure_private_dir(Path(raw).expanduser().resolve() if raw else home_dir() / "tmp")


def workspace_dir() -> Path:
    raw = os.environ.get("PD_AGENT_WORKSPACE")
    return ensure_private_dir(Path(raw).expanduser().resolve() if raw else home_dir() / "agent-workspace")
