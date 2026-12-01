# paddock CLI: one-time install prerequisite

Do this once; after `paddock` prints a tab handle, never repeat install or connection steps during normal browser work.

```bash
uv tool install --python 3.12 paddock-browser   # or from a checkout: uv tool install --python 3.12 --force -e .
paddock <<'PY'
print(new_tab("about:blank"))
PY
```

If that prints `tab t1`, you're done. Otherwise run `paddock --doctor` and follow the repository's `install.md`
(Chrome's chrome://inspect/#remote-debugging checkbox, the one Allow popup per Chrome run, `paddock mac-approve` on macOS).
