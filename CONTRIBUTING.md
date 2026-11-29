# Contributing to Paddock

Keep changes small and focused. Before sending one:

```bash
uv run --with pytest --with mcp==2.1.1 python -m pytest tests/unit -q                     # no browser needed
PD_TEST_CHROME=/path/to/chrome uv run --with pytest python -m pytest tests/integration -q  # a real headless Chrome
PD_TEST_CHROME=/path/to/chrome uv run python bench/parallel.py --agents 8 --identity subagent
```

The parallel benchmark must stay at 0 errors. CI (`.github/workflows/ci.yml`) runs all three on every push, on Linux and
Windows, plus the unit tests on Python 3.11. Branded Chrome ignores `--load-extension`: set `PD_TEST_EXTENSION_CHROME` to
Chrome for Testing or Chromium to run the extension test (Windows skips it: native hosts live in the registry there).
`bench/eval.py --check` proves the real-task sites still work; run it with `--tool paddock` (and `--tool
browser-harness`) and the `claude` CLI before claiming an agent-level improvement. `tests/unit/test_privacy.py` must pass: Paddock never sends
anything off the machine, so no telemetry, update checks or cloud calls, including in code cherry-picked from upstream
browser-harness (`git remote add upstream https://github.com/browser-use/browser-harness`).

From a checkout, `./paddock` runs the working tree without installing it. Agent-facing docs use `paddock`.
After changing `src/paddock/`, `./paddock --reload` so the next call starts a daemon with the new code.
