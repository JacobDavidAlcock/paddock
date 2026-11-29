"""`paddock check-throttle`: how much this Chrome slows agent tabs it runs in the background.

Every agent tab is a background tab. Chrome slows timers in hidden tabs (to once a second after 10 s,
and harder after 5 minutes) and stops requestAnimationFrame entirely, so some pages load, animate or
react slowly. This measures it on your own Chrome, then measures again with focus emulation and an
"active" lifecycle state (what paddock applies to every agent tab unless PD_KEEP_ACTIVE=0), and says what to set."""
import os
import json, sys, time

PROBE = r"""new Promise(done => {
  let timers = 0, frames = 0; const start = performance.now();
  (function tick() { timers++; if (performance.now() - start < 2000) setTimeout(tick, 0); else
    done({timers, frames, visibility: document.visibilityState, focus: document.hasFocus()}); })();
  (function frame() { frames++; requestAnimationFrame(frame); })();
})"""


def _probe(js):
    r = js(PROBE)
    return {**r, "timers_per_s": round(r["timers"] / 2), "frames_per_s": round(r["frames"] / 2)}


def run_cli(args):
    from . import admin, helpers
    try:
        admin.ensure_daemon()
    except RuntimeError as e:
        print(f"paddock: {e}", file=sys.stderr)
        return 1
    hidden_wait = 12 if "--quick" not in args else 0
    tab = helpers.new_tab("about:blank")
    try:
        js = lambda expr: helpers.js(expr, world="page")
        print("measuring a background agent tab…", flush=True)
        fresh = _probe(js)
        if hidden_wait:
            print(f"waiting {hidden_wait}s (Chrome slows tabs that stay hidden)…", flush=True)
            time.sleep(hidden_wait)
        later = _probe(js)
        helpers.cdp("Emulation.setFocusEmulationEnabled", enabled=True)
        helpers.cdp("Page.setWebLifecycleState", state="active")
        kept = _probe(js)
        shots = []
        for _ in range(3):  # agents screenshot their background tabs; Chrome must render a hidden tab to do it
            t0 = time.monotonic()
            try:
                helpers.capture_screenshot(str(helpers.ipc._TMP / "throttle-check.png"))
                shots.append(time.monotonic() - t0)
            except Exception:
                shots.append(float("inf"))
    finally:
        helpers.close_tab(tab)
    rows = [("just opened", fresh), (f"hidden {hidden_wait}s", later), ("with focus emulation", kept)]
    if os.environ.get("PD_KEEP_ACTIVE", "1") != "0":  # the daemon gave the tab focus emulation as it attached
        print("\nagent tabs get focus emulation (on by default): run with PD_KEEP_ACTIVE=0 to measure Chrome without it")
    print(f"\n{'':22}{'visibility':>12}{'timers/s':>10}{'frames/s':>10}")
    for label, r in rows:
        print(f"{label:22}{r['visibility']:>12}{r['timers_per_s']:>10}{r['frames_per_s']:>10}")
    slow = later["frames_per_s"] < 5 or later["timers_per_s"] < 50
    helped = kept["frames_per_s"] > later["frames_per_s"] * 2 or kept["timers_per_s"] > later["timers_per_s"] * 2
    worst = max(shots)
    print(f"\nbackground screenshot: {', '.join('timed out' if s == float('inf') else f'{s:.1f}s' for s in shots)}")
    if worst > 5:
        print("Screenshots of background tabs stall in this Chrome. Prefer snapshot()/read() to look at pages; "
              "PD_TAB_WINDOW=1 (each agent tab the active tab of its own window) usually avoids the stall.")
    print()
    if not slow:
        print("Background agent tabs run at full speed here: nothing to change.")
    elif helped and os.environ.get("PD_KEEP_ACTIVE") == "0":
        print("Chrome slows background agent tabs, and focus emulation helps, but PD_KEEP_ACTIVE=0 turns it off. "
              "Unset it (then `paddock --reload`). Pages see document.hasFocus() as true, as for a person using the tab.")
    elif helped:
        print("Chrome slows background agent tabs; the focus emulation paddock applies to them (on by default) brings "
              "them to full speed. Nothing to change.")
    else:
        print("Chrome slows background agent tabs and focus emulation does not help. Set PD_TAB_WINDOW=1 so each agent "
              "tab opens in its own window, and keep those windows uncovered (a second display or desktop).")
    if "--json" in args:
        print(json.dumps(dict(rows)))
    return 0
