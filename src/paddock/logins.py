"""Logins from a file in the repository the agent works in: `.paddock/.env` (or `paddock.env`).

    GITHUB_USERNAME=me@example.com
    GITHUB_PASSWORD=correct horse battery staple
    GITHUB_TOTP=JBSWY3DPEHPK3PXP        # optional: the base32 secret; paddock makes the 6-digit code
    GITHUB_URL=github.com               # optional: only ever filled on this site (and its subdomains)

Each NAME_FIELD line belongs to login NAME (lowercased). USERNAME (or EMAIL, USER, LOGIN), PASSWORD (or PASS),
TOTP (or OTP), URL (or SITE) have meanings; any other field (PIN, ACCOUNT, ...) can be filled by name.
Values go from this file straight into the page: they are never returned to the agent, printed, journaled or
saved into workflows, and any that end up in a script's output are replaced with •••.

The file is found from the script's working directory upwards (stopping at the home directory), then
~/.config/paddock/logins.env; PD_SECRETS_FILE names one explicitly."""
import base64, hashlib, hmac, os, re, struct, subprocess, sys, time
from pathlib import Path
from . import paths

NAMES = (".paddock/.env", "paddock.env")
ALIASES = {"username": "username", "user": "username", "email": "username", "login": "username",
           "password": "password", "pass": "password", "pwd": "password",
           "totp": "totp", "otp": "totp", "url": "url", "site": "url"}
TEMPLATE = """# Logins paddock fills for agents. Keep this file out of git (paddock added it to .gitignore).
# One login per NAME: NAME_USERNAME, NAME_PASSWORD, optional NAME_TOTP (base32 secret) and NAME_URL (site).
# Agents use them with login("name") or fill_secret(ref, "name.password"); they never see the values.

# EXAMPLE_URL=example.com
# EXAMPLE_USERNAME=me@example.com
# EXAMPLE_PASSWORD=
# EXAMPLE_TOTP=
"""


class SecretError(RuntimeError):
    pass


def find_file(start=None):
    """The logins file for a script running in `start` (default: the working directory), or None."""
    if os.environ.get("PD_SECRETS_FILE"):
        p = Path(os.environ["PD_SECRETS_FILE"]).expanduser()
        return p if p.is_file() else None
    here = Path(start or os.getcwd()).resolve()
    home = Path.home().resolve()
    for d in [here, *here.parents]:
        for name in NAMES:
            if (d / name).is_file():
                return d / name
        if d == home or (d / ".git").exists():  # never above the repository (or home): no file planted in /tmp
            break
    p = paths.home_dir() / "logins.env"  # logins for every repository
    return p if p.is_file() else None


def parse(text):
    """KEY=VALUE lines: comments, blank lines, `export`, and single or double quotes as in a .env file."""
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        quoted = re.match(r"""^(['"])(.*?)\1\s*(#.*)?$""", value)
        if quoted:
            value = quoted.group(2)
        else:
            value = re.sub(r"\s+#.*$", "", value)  # an inline comment after an unquoted value
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            out[key] = value
    return out


def logins(path=None):
    """{name: {field: value}} from the logins file. Raises SecretError when there is none."""
    path = path or find_file()
    if path is None:
        raise SecretError("no-logins-file: no .paddock/.env (or paddock.env) here or above, and no ~/.config/paddock/logins.env. "
                          "Ask the person to run `paddock secrets init` in this repository and fill it in.")
    out = {}
    for key, value in parse(path.read_text(encoding="utf-8-sig")).items():  # -sig: a BOM must not eat the first key
        if "_" not in key:
            continue
        name, field = key.rsplit("_", 1)
        out.setdefault(name.lower(), {})[ALIASES.get(field.lower(), field.lower())] = value
    return out


def describe(path=None):
    """What an agent may know: each login's fields and site, never a value."""
    path = path or find_file()
    if path is None:
        return {"file": None, "logins": {}}
    return {"file": str(path), "logins": {n: {"fields": sorted(f for f in fields if f != "url"), "site": fields.get("url")}
                                          for n, fields in logins(path).items()}}


def entry(name, path=None):
    all_ = logins(path)
    key = name.lower()
    if key not in all_:
        known = ", ".join(sorted(all_)) or "none"
        raise SecretError(f"no-login: no login {name!r} in {path or find_file()}; logins there: {known}")
    return all_[key]


def split(spec):
    """("github", "password") from "github.password" or "GITHUB_PASSWORD"."""
    if "." in spec:
        return tuple(spec.rsplit(".", 1))
    if "_" in spec:
        name, field = spec.rsplit("_", 1)
        return name, field
    raise SecretError(f"bad-secret: {spec!r}: name it like 'github.password'")


def value(spec, path=None):
    """The value for "github.password" (or "GITHUB_PASSWORD"): a TOTP field gives the current code."""
    name, field = split(spec)
    fields = entry(name, path)
    field = ALIASES.get(field.lower(), field.lower())
    if field not in fields or fields[field] == "":
        raise SecretError(f"no-field: login {name!r} has no {field} (fields: {', '.join(sorted(fields))})")
    return totp(fields[field]) if field == "totp" else fields[field]


def totp(secret, at=None, digits=6, step=30):
    """RFC 6238 time-based one-time code from a base32 secret (what authenticator apps show)."""
    key = base64.b32decode(re.sub(r"[\s-]", "", secret).upper() + "=" * (-len(re.sub(r"[\s-]", "", secret)) % 8))
    counter = int((time.time() if at is None else at) // step)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def site_ok(fields, url):
    """A login bound to a site (NAME_URL) is only filled on that site and its subdomains."""
    site = fields.get("url")
    if not site:
        return True
    from urllib.parse import urlparse
    want = (urlparse(site if "//" in site else "https://" + site).hostname or "").lower()
    host = (urlparse(url).hostname or "").lower()
    return bool(host) and (host == want or host.endswith("." + want))


def check_site(name, url, path=None):
    fields = entry(name, path)
    if not site_ok(fields, url):
        from urllib.parse import urlparse
        raise SecretError(f"wrong-site: login {name!r} is for {fields['url']}, and this page is {urlparse(url).hostname}. "
                          "Nothing was filled.")
    return fields


def values(path=None):
    """Every secret value in the file, longest first: what output redaction looks for."""
    path = path or find_file()
    if path is None:
        return []
    found = {v for fields in logins(path).values() for f, v in fields.items() if f not in ("url", "username") and len(v) >= 4}
    return sorted(found, key=len, reverse=True)


class Redacting:
    """A text stream that writes through, replacing any secret value with •••."""

    def __init__(self, stream, secrets):
        self._stream, self._secrets = stream, secrets

    def write(self, text):
        text = str(text)
        for s in self._secrets:
            text = text.replace(s, "•••")
        return self._stream.write(text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def tracked_by_git(path):
    try:
        r = subprocess.run(["git", "ls-files", "--error-unmatch", str(path)], cwd=path.parent, capture_output=True, timeout=3)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def init(where=None):
    """Create .paddock/.env (owner-only permissions) in the repository at `where`, and keep it out of git."""
    root = Path(where or os.getcwd()).resolve()
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, text=True, timeout=3)
        if top.returncode == 0:
            root = Path(top.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    f = root / ".paddock" / ".env"
    made = not f.exists()
    if made:
        f.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            if sys.platform == "win32":
                paths.make_private(f)  # 0o600 means nothing there: an ACL, before a secret is written
            out.write(TEMPLATE)
    ignore = root / ".gitignore"
    lines = ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []
    added = []
    for pattern in (".paddock/.env", "paddock.env", ".paddock/replays/"):
        if pattern not in lines:
            added.append(pattern)
    if added:
        with open(ignore, "a", encoding="utf-8") as out:
            out.write(("\n" if lines and lines[-1].strip() else "") + "# paddock: logins and replays stay on this machine\n"
                      + "\n".join(added) + "\n")
    return f, made, added


def run_cli(args):
    if args[:1] == ["init"]:
        f, made, added = init()
        print(f"{'created' if made else 'already there'}: {f} (only you can read it)")
        if added:
            print(f"added to .gitignore: {', '.join(added)}")
        print("Fill it in, e.g. GITHUB_USERNAME=..., GITHUB_PASSWORD=..., GITHUB_URL=github.com. Agents then call login('github').")
        return 0
    d = describe()
    if not d["file"]:
        print("no logins file here. Create one: paddock secrets init", file=sys.stderr)
        return 1
    print(d["file"])
    if tracked_by_git(Path(d["file"])):
        print("WARNING: this file is tracked by git: `git rm --cached` it and keep it in .gitignore", file=sys.stderr)
    for name, info in sorted(d["logins"].items()):
        print(f"  {name:<16} {', '.join(info['fields']):<36} {info['site'] or '(any site)'}")
    return 0
