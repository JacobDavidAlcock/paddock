"""Annotate: the person picks an element on a page and leaves a note about it for an agent.

Only the person starts it, in the Chrome extension. Chrome draws the highlight and swallows the click, so the page
sees neither (it still sees keys, like any page). The pick runs on a CDP session of its own that ends with it: a tab
of the person's is attached only while they pick, and no agent ever holds it."""
import asyncio, base64, io, os, time

from . import paths

CALL_TIMEOUT = 5.0  # s for one CDP command: a call Chrome never answers must not keep the tab busy
PICK_TIMEOUT = 30.0  # s without a click before the picker turns itself off
RELEASE = 3.0  # s the session outlives a pick: Chrome picks on the press, and only this session hides the release
KEEP = 100  # notes remembered
SHOT_MARGIN = 16  # CSS px of the page shown around the element
SHOT_AGE = 86400.0  # s a screenshot stays on disk
HINT = "Click anything to leave a note for your agent  ·  Esc cancels"
HIGHLIGHT = {"showInfo": True, "showAccessibilityInfo": False, "contentColor": {"r": 47, "g": 109, "b": 246, "a": 0.25},
             "borderColor": {"r": 47, "g": 109, "b": 246, "a": 0.9}}

# Runs on the picked node in an isolated world. Never a form field's value: it may be a password.
DESCRIBE = """function() {
const e = this.nodeType === 1 ? this : this.parentElement, clip = (s, n) => s.length > n ? s.slice(0, n - 1) + "…" : s;
const path = e => {
  const root = e.getRootNode(), one = s => { try { return root.querySelectorAll(s).length === 1 } catch (_) { return false } };
  const parts = [];
  for (let n = e; n && n.nodeType === 1; n = n.parentElement) {
    if (n.id && one("#" + CSS.escape(n.id))) { parts.unshift("#" + CSS.escape(n.id)); break }
    const same = n.parentNode ? [...n.parentNode.children].filter(c => c.localName === n.localName) : [n];
    parts.unshift(CSS.escape(n.localName) + (same.length > 1 ? `:nth-of-type(${same.indexOf(n) + 1})` : ""));
    if (one(parts.join(" > "))) break;
  }
  return (root.host ? path(root.host) + " >>> " : "") + parts.join(" > ");
};
const attrs = {}, css = getComputedStyle(e), styles = {};
for (const a of [...e.attributes].filter(a => !["value", "style", "srcset"].includes(a.name)).slice(0, 12)) attrs[a.name] = clip(a.value, 120);
for (const k of ["color", "background-color", "font-size", "font-family", "display", "position"]) styles[k] = clip(css.getPropertyValue(k), 80);
const text = /^(input|textarea|select)$/.test(e.localName) ? "" : (e.innerText ?? e.textContent ?? "");
return {tag: e.localName, selector: path(e), text: clip(text.replace(/\\s+/g, " ").trim(), 200), attributes: attrs, styles,
        dpr: devicePixelRatio};
}"""


async def _quiet(call):
    try:
        return await call
    except Exception:
        return None


def _frame_ids(tree):
    yield tree["frame"]["id"]
    for child in tree.get("childFrames") or []:
        yield from _frame_ids(child)


def _crop(png, box, dpr, path):
    """Save the part of a viewport screenshot around `box` (x, y, width, height in CSS px). False if it is off screen."""
    from PIL import Image
    img = Image.open(io.BytesIO(png))
    x, y, w, h = box
    edges = [round(v * dpr) for v in (x - SHOT_MARGIN, y - SHOT_MARGIN, x + w + SHOT_MARGIN, y + h + SHOT_MARGIN)]
    left, top, right, bottom = max(0, edges[0]), max(0, edges[1]), min(img.width, edges[2]), min(img.height, edges[3])
    if right <= left or bottom <= top:
        return False
    img.crop((left, top, right, bottom)).save(path)
    return True


def _preview(path):
    """A small copy of a screenshot as a data: URL, to show the person what they picked."""
    from PIL import Image
    img = Image.open(path).convert("RGB")
    img.thumbnail((784, 220))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


class Picker:
    def __init__(self, send, log=lambda message: None):
        self.cdp, self.log = send, log  # send(method, params, session_id): one CDP command
        self.target = None  # the tab being picked in
        self.sessions = {}  # session -> (its target, the session of the frame around it or None)
        self.done = None  # future: ("picked", session, backendNodeId) or ("cancelled", why)
        self.tasks = set()
        self.notes = {}  # id -> note; "state" is draft (no text yet), sent, or taken by an agent

    async def send(self, method, params, session):
        try:
            return await asyncio.wait_for(self.cdp(method, params, session), CALL_TIMEOUT)
        except asyncio.TimeoutError:
            self.log(f"annotate: Chrome did not answer {method}")
            raise RuntimeError(f"annotate-failed: Chrome did not answer {method} in {CALL_TIMEOUT:g} s. Try again.") from None

    # --- the pick ---

    def _finish(self, *result):
        if self.done and not self.done.done():
            self.done.set_result(result)

    def cancel(self, why="cancelled"):
        self._finish("cancelled", why)

    async def pick(self, target, url="", title="", tab=None):
        """Let the person click one element of `target`. Returns its draft note, or {"cancelled": why}."""
        if self.target:
            same = self.target == target
            self.cancel()
            if same:  # the shortcut again: that turns it off
                return {"cancelled": "cancelled"}
            while self.target:
                await asyncio.sleep(0.02)
        self.target, self.done = target, asyncio.get_running_loop().create_future()
        main = hint = None
        picked = False
        try:
            hint = await _quiet(self._hint(target))
            main = (await self.send("Target.attachToTarget", {"targetId": target, "flatten": True}, None))["sessionId"]
            self.sessions[main] = (target, None)
            await self._arm(main)
            try:
                result = await asyncio.wait_for(self.done, PICK_TIMEOUT)
            except asyncio.TimeoutError:
                return {"cancelled": "timeout"}
            picked = result[0] == "picked"
            await self._disarm()  # before the screenshot: the highlight and the hint must not be in it
            hint = await self._detach(hint)
            if result[0] == "cancelled":
                return {"cancelled": result[1]}
            element, shot = await self._describe(*result[1:], main)
            note = {"id": os.urandom(4).hex(), "at": time.time(), "note": "", "state": "draft", "tab": tab, "url": url,
                    "title": title, "element": element}
            if shot:
                note["screenshot"] = await asyncio.to_thread(self._save_shot, note["id"], *shot)
            self.notes[note["id"]] = note
            for old in list(self.notes)[:-KEEP]:
                del self.notes[old]
            preview = await asyncio.to_thread(_preview, note["screenshot"]) if note.get("screenshot") else None
            return {"note": {**self.view(note), "preview": preview}}
        finally:
            await self._detach(hint)
            if picked:
                self._later(self._detach(main, after=RELEASE))
            else:
                await self._disarm()
                await self._detach(main)
            self.sessions.clear()
            self.target = self.done = None

    def _later(self, work):
        task = asyncio.get_running_loop().create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _detach(self, session, after=0):
        if session:
            await asyncio.sleep(after)
            await _quiet(self.send("Target.detachFromTarget", {"sessionId": session}, None))

    async def _hint(self, target):
        """Dim the page and say what to do, with the banner Chrome draws for a paused page: the page cannot see it. On a
        session of its own, attached before the picker's: on one session Chrome shows only one of the two."""
        session = (await self.send("Target.attachToTarget", {"targetId": target, "flatten": True}, None))["sessionId"]
        for method, params in (("DOM.enable", {}), ("Overlay.enable", {}), ("Overlay.setPausedInDebuggerMessage", {"message": HINT})):
            await _quiet(self.send(method, params, session))
        return session

    async def _arm(self, session):
        await self.send("DOM.enable", {}, session)
        await self.send("Overlay.enable", {}, session)
        await self.send("Overlay.setInspectMode", {"mode": "searchForNode", "highlightConfig": HIGHLIGHT}, session)
        # A cross-site iframe is a target of its own: without the picker there too, the click would reach its page.
        await self.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}, session)

    async def _disarm(self):
        """Picker and highlight off. Overlay stays enabled: it swallows the release of the button that picked."""
        for s in list(self.sessions):
            await _quiet(self.send("Overlay.setInspectMode", {"mode": "none", "highlightConfig": {}}, s))

    def event(self, method, params, session):
        """Take an event of the picker's own sessions. Returns whether it was one."""
        if method == "Target.detachedFromTarget" and params.get("sessionId") in self.sessions:
            if self.sessions.pop(params["sessionId"])[1] is None:
                self.cancel("the tab closed")
            return True
        if session not in self.sessions:
            return False
        if method == "Overlay.inspectNodeRequested":
            self._finish("picked", session, params["backendNodeId"])
        elif method == "Overlay.inspectModeCanceled":  # Esc
            self.cancel()
        elif method == "Target.attachedToTarget" and params["targetInfo"]["type"] == "iframe" and not self.done.done():
            self.sessions[params["sessionId"]] = (params["targetInfo"]["targetId"], session)
            self._later(_quiet(self._arm(params["sessionId"])))
        return True

    # --- what was picked ---

    async def _describe(self, session, node, main):
        """The element's details, and (png, box, dpr) for its screenshot or None."""
        element = {}
        for frame in _frame_ids((await self.send("Page.getFrameTree", {}, session))["frameTree"]):
            try:
                world = (await self.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "pd"}, session))["executionContextId"]
                obj = (await self.send("DOM.resolveNode", {"backendNodeId": node, "executionContextId": world}, session))["object"]
                r = await self.send("Runtime.callFunctionOn", {"objectId": obj["objectId"], "functionDeclaration": DESCRIBE,
                                                               "returnByValue": True}, session)
                element = r["result"]["value"]
                break
            except (RuntimeError, KeyError):  # the node lives in another frame of this session
                continue
        if not element:
            n = (await self.send("DOM.describeNode", {"backendNodeId": node}, session))["node"]
            element = {"tag": n.get("localName") or n.get("nodeName", "").lower()}
        dpr = element.pop("dpr", 1)
        try:
            xs, ys = await self._quad(session, "border", backendNodeId=node)
            x, y, w, h = min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
            while (inner := self.sessions[session])[1]:  # in a cross-site iframe: add where that frame sits
                session = inner[1]
                owner = await self.send("DOM.getFrameOwner", {"frameId": inner[0]}, session)
                fx, fy = await self._quad(session, "content", backendNodeId=owner["backendNodeId"])
                x, y = x + min(fx), y + min(fy)
            element["box"] = [round(v) for v in (x, y, w, h)]
            png = await self.send("Page.captureScreenshot", {"format": "png"}, main)
        except (RuntimeError, KeyError):  # nothing to see (display: contents), or the frame went away
            return element, None
        return element, (base64.b64decode(png["data"]), (x, y, w, h), dpr)

    async def _quad(self, session, part, **node):
        quad = (await self.send("DOM.getBoxModel", node, session))["model"][part]
        return quad[::2], quad[1::2]

    def _save_shot(self, note_id, png, box, dpr):
        try:
            folder = paths.ensure_private_dir(paths.tmp_dir() / "notes")
            for f in folder.glob("*.png"):
                if time.time() - f.stat().st_mtime > SHOT_AGE:
                    f.unlink()
            path = folder / f"{note_id}.png"
            return str(path) if _crop(png, box, dpr, path) else None
        except (OSError, ValueError):
            return None

    # --- the notes ---

    @staticmethod
    def view(note):
        return {k: v for k, v in note.items() if k != "state" and v is not None}

    def write(self, note_id, text):
        """The person typed (or, with no text, dropped) the note of a pick."""
        note = self.notes.get(note_id)
        if note is None:
            return {"error": "note-unknown: this pick is gone, paddock restarted since. Pick the element again."}
        if not text.strip():
            if note["state"] == "draft":
                del self.notes[note_id]
                if note.get("screenshot"):
                    try:
                        os.unlink(note["screenshot"])
                    except OSError:
                        pass
            return {"dropped": note_id}
        note.update(note=text.strip()[:4000], state="sent")
        return {"sent": note_id}

    def take(self, taken=False):
        """Notes for an agent: the new ones, each handed out once, or with taken=True those handed out before."""
        out = [n for n in self.notes.values() if n["state"] == ("taken" if taken else "sent")]
        for n in out:
            n["state"] = "taken"
        return [self.view(n) for n in out]
