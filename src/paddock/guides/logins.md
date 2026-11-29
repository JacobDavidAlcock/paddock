# Logins from .paddock/.env

The person keeps logins in the repository the agent works in, in `.paddock/.env` (or `paddock.env`):

```
GITHUB_USERNAME=me@example.com
GITHUB_PASSWORD=correct horse battery staple
GITHUB_TOTP=JBSWY3DPEHPK3PXP        # optional: the authenticator secret; paddock makes the 6-digit code
GITHUB_URL=github.com               # optional: only ever filled on this site and its subdomains
```

`paddock secrets init` creates the file (only the owner can read it) and adds it to `.gitignore`;
`paddock secrets` lists what is in it (names, fields, sites; never values). Without a repository file,
`~/.config/paddock/logins.env` is used; `PD_SECRETS_FILE` names one explicitly.

```python
print(secrets())            # {'file': ..., 'logins': {'github': {'fields': ['password', 'totp', 'username'], 'site': 'github.com'}}}
print(login("github"))      # finds username, password and code fields, fills, submits, follows multi-step forms
fill_secret("r7", "github.password")   # one field you picked from snapshot()
fill_secret("r9", "github.totp")       # the current one-time code
```

- Values go from the file into the page. They are never returned, journaled, saved into workflows or shown in
  replays (password fields are masked), and any that reach a script's output are printed as `•••`.
- A login with a URL is refused on any other site (`wrong-site: ... Nothing was filled.`): a phishing page or an
  unexpected redirect does not get it.
- Other fields work too: `BANK_PIN=1234` → `fill_secret(ref, "bank.pin")`.
- This guards against accidents, not a determined agent: the file is readable by anything running as the person.
