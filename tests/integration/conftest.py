"""A headless Chrome, a local site and the paddock CLI, for tests that drive a real browser.

Set PD_TEST_CHROME to a Chrome/Chromium binary (or have one on PATH); tests are skipped otherwise.
A test module serves its pages by defining PAGES = {path: html}."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


def devtools_endpoint(profile, timeout=30):
    """(port, path) from the DevToolsActivePort a just-launched Chrome writes into `profile`. Windows refuses to
    read it while Chrome still has it open, and it can be read half-written, so wait for a whole, readable one."""
    active = Path(profile) / "DevToolsActivePort"
    deadline = time.time() + timeout
    while True:
        try:
            port, path = active.read_text().split()[:2]
            return port, path
        except (OSError, ValueError):
            if time.time() > deadline:
                raise
            time.sleep(0.05)


def chrome_binary():
    path = os.environ.get("PD_TEST_CHROME")
    if path:
        return path
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        if found := shutil.which(name):
            return found
    pytest.skip("no Chrome binary: set PD_TEST_CHROME")


class Site:
    """Serves PAGES and records every request's headers, so tests can compare them."""

    def __init__(self, pages):
        site = self
        self.pages, self.requests = pages, []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                site.requests.append((self.path, dict(self.headers)))
                body = site.pages.get(self.path.split("?")[0])
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write((body or "").encode())

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture(scope="module")
def browser(request):
    """(run, site): run(code, tab=None) executes a script through the CLI and returns its stdout."""
    site = Site(getattr(request.module, "PAGES", {}))
    home = tempfile.mkdtemp(prefix="pd-test-")
    profile = Path(home) / "profile"
    chrome = subprocess.Popen(
        [chrome_binary(), "--headless=new", f"--user-data-dir={profile}", "--remote-debugging-port=0", "--no-first-run", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    port, path = devtools_endpoint(profile)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PD_", "BH_", "BU_", "CLAUDE_CODE"))}
    env.update({"PD_NAME": f"test-{uuid.uuid4().hex[:8]}", "PD_HOME": home, "PD_NOTIFY": "0", "PD_CDP_WS": f"ws://127.0.0.1:{port}{path}"})

    def run(code, tab=None, check=True, module="paddock.run", cwd=None):
        argv = [sys.executable, "-m", module] + ([tab] if tab else [])
        out = subprocess.run(argv, input=code.replace("BASE", site.base), env=env, capture_output=True, encoding="utf-8",
                             timeout=60, cwd=cwd)
        if check:
            assert out.returncode == 0, out.stderr
        return out if not check else out.stdout

    run.json = lambda code, tab=None: json.loads(run(code, tab).strip().splitlines()[-1])
    run.env = env
    yield run, site
    subprocess.run([sys.executable, "-c", "from paddock import zygote; zygote.stop()\nfrom paddock.admin import restart_daemon; restart_daemon()"],
                   env=env, timeout=30)
    chrome.kill()
    site.server.shutdown()
    shutil.rmtree(home, ignore_errors=True)
