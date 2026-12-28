"""Native messaging host for the Paddock Chrome extension (`paddock setup extension` installs it).

Chrome starts this process when the extension connects and talks to it over stdin/stdout (4-byte length +
JSON). Every 2 s it sends the extension the tabs agents hold and the questions waiting for the person; the
extension groups those tabs in Chrome and shows the questions. Answers come back the same way. It only talks
to the local daemon; nothing leaves the machine."""
import json, os, struct, sys, threading, time

from . import _ipc as ipc


def _read():
    head = sys.stdin.buffer.read(4)
    if len(head) < 4:
        return None
    return json.loads(sys.stdin.buffer.read(struct.unpack("<I", head)[0]))


_lock = threading.Lock()


def _write(msg):
    data = json.dumps(msg).encode()
    with _lock:
        sys.stdout.buffer.write(struct.pack("<I", len(data)) + data)
        sys.stdout.buffer.flush()


def _daemon(req):
    c, token = ipc.connect(os.environ.get("PD_NAME", "default"), timeout=2.0)
    try:
        c.settimeout(10)
        return ipc.request(c, token, {"owner": "person", "person": True, **req})
    finally:
        c.close()


def _state():
    try:
        tabs = _daemon({"meta": "tabs", "targets": True}).get("tabs", [])
    except OSError:
        return {"type": "state", "connected": False, "tabs": []}
    from .watch import watch_url
    return {"type": "state", "connected": True, "watch": watch_url(),
            "tabs": [t for t in tabs if t.get("held") or t.get("ask")]}


def main():
    last = None

    def pump():
        nonlocal last
        while True:
            state = _state()
            if state != last:
                _write(state)
                last = state
            time.sleep(2)

    threading.Thread(target=pump, daemon=True).start()
    while True:
        msg = _read()
        if msg is None:
            return
        try:
            if msg.get("cmd") == "answer":
                r = _daemon({"meta": "answer", "tab": msg["tab"], "answer": msg.get("answer", "done"),
                             "ask": msg.get("ask"), "note": msg.get("note", ""), "via": "extension"})
                _write({"type": "answered", "tab": msg["tab"], "result": r})
            elif msg.get("cmd") == "state":
                _write(_state())
        except (OSError, KeyError, ValueError) as e:
            _write({"type": "error", "error": str(e)})


if __name__ == "__main__":
    main()
