"""The warm interpreter: same results as a cold start, a fraction of the start-up."""
import os
import sys
import time

import pytest

WINDOWS = sys.platform == "win32"


def _wait_for_zygote(run):
    sys.path.insert(0, "src")
    from paddock import zygote
    old = dict(os.environ)
    os.environ.clear()
    os.environ.update(run.env)
    try:
        path = zygote.sock_path()
    finally:
        os.environ.clear()
        os.environ.update(old)
    if WINDOWS:
        path = path.with_suffix(".port")  # loopback TCP and a token there, not a Unix socket
    deadline = time.time() + 15
    while not path.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert path.exists(), "no zygote started"


def test_scripts_run_in_the_warm_interpreter_like_a_cold_start(browser, tmp_path):
    run, _ = browser
    fast = lambda code, tab=None, **kw: run(code, tab, module="paddock.fast", **kw)
    tab = fast("print(new_tab('about:blank'))").split()[-1]  # cold: starts the zygote
    _wait_for_zygote(run)
    if WINDOWS:  # its workers are still importing paddock: until one is ready, calls run cold
        deadline = time.time() + 15
        while fast("import os; print(os.environ.get('PD_IN_ZYGOTE'))").strip() != "1" and time.time() < deadline:
            time.sleep(0.2)
    out = fast("import os; print(os.environ.get('PD_IN_ZYGOTE'), page_info()['url'])", tab)
    assert out.strip() == "1 about:blank"  # ran in a forked child, on the script's own tab
    err = fast("import sys; print('to stderr', file=sys.stderr); sys.exit(3)", tab, check=False)
    assert (err.returncode, err.stderr.strip()) == (3, "to stderr")
    boom = fast("raise ValueError('boom')", tab, check=False)
    assert boom.returncode == 1 and "ValueError: boom" in boom.stderr
    no_tab = fast("print(page_info())", check=False)
    assert no_tab.returncode == 1 and "no-tab" in no_tab.stderr
    (tmp_path / "data.txt").write_text("from cwd")
    assert fast("print(open('data.txt').read())", tab, cwd=tmp_path).strip() == "from cwd"
    def fastest(call):  # the quickest of a few: one slow call on a busy machine must not decide it
        times = []
        for _ in range(5):
            t0 = time.monotonic()
            call("print(1)", tab)
            times.append(time.monotonic() - t0)
        return min(times)
    warm, cold = fastest(fast), fastest(run)
    assert warm < cold, (warm, cold)


def test_a_stalled_or_broken_caller_never_blocks_the_others(browser):
    import array, socket
    run, _ = browser
    fast = lambda code, tab=None, **kw: run(code, tab, module="paddock.fast", **kw)
    fast("print(1)")
    _wait_for_zygote(run)
    old = dict(os.environ)
    os.environ.clear()
    os.environ.update(run.env)
    try:
        from paddock import zygote
        path = str(zygote.sock_path())
    finally:
        os.environ.clear()
        os.environ.update(old)
    if WINDOWS:
        port = int(open(path[:-len(".sock")] + ".port").read().split()[0])
        stalled = socket.create_connection(("127.0.0.1", port))  # connects and never sends
        broken = socket.create_connection(("127.0.0.1", port))
        broken.sendall((5).to_bytes(8, "big") + b"junk!")  # not a valid request
        fds = ()
    else:
        stalled = socket.socket(socket.AF_UNIX)
        stalled.connect(path)  # connects and never sends
        broken = socket.socket(socket.AF_UNIX)
        broken.connect(path)
        fds = os.pipe()
        r, w = fds
        broken.sendmsg([(5).to_bytes(8, "big")], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [r, w, w]))])
        broken.sendall(b"junk!")  # not a valid request
    t0 = time.monotonic()
    assert fast("print('still serving')").strip() == "still serving"
    assert time.monotonic() - t0 < 3
    stalled.close(); broken.close()
    for fd in fds:
        os.close(fd)
    time.sleep(1.5)  # Windows: the zygote replaces the workers those two took
    assert fast("import os; print(os.environ.get('PD_IN_ZYGOTE'))").strip() == "1"  # the same zygote, alive
