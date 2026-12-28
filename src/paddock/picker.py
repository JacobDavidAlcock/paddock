"""Annotate: the person picks an element on a page and leaves a note about it for an agent.

Only the person starts it, in the Chrome extension. Chrome draws the highlight and swallows the click, so the page
sees neither (it still sees keys, like any page). The pick runs on a CDP session of its own that ends with it: a tab
of the person's is attached only while they pick, and no agent ever holds it."""
import asyncio, base64, io, json, os, time

from . import paths

CALL_TIMEOUT = 5.0  # s for one CDP command: a call Chrome never answers must not keep the tab busy
PICK_TIMEOUT = 30.0  # s without a click before the picker turns itself off
RELEASE = 3.0  # s the session outlives a pick: Chrome picks on the press, and only this session hides the release
KEEP = 100  # notes remembered
SHOT_MARGIN = 16  # CSS px of the page shown around the element
MAX_AGE = 86400.0  # s a note stays after an agent collected it (or nobody wrote it), and its screenshot with it
HINT = "Click anything to leave a note for your agent  ·  Esc cancels"
HIGHLIGHT = {"showInfo": True, "showAccessibilityInfo": False, "contentColor": {"r": 47, "g": 109, "b": 246, "a": 0.25},
             "borderColor": {"r": 47, "g": 109, "b": 246, "a": 0.9}}

# A point on the element under the pointer (in the frames and shadow roots this world can reach), or null.
HOVERED = """(() => {
let root = document, x = 0, y = 0, point = null;
for (;;) {
  const e = [...root.querySelectorAll(":hover")].pop();
  if (!e) return point;
  const r = e.getBoundingClientRect(), view = e.ownerDocument.defaultView;
  const l = Math.max(0, r.left), t = Math.max(0, r.top), w = Math.min(view.innerWidth, r.right) - l, h = Math.min(view.innerHeight, r.bottom) - t;
  const at = [.5, .1, .9, .3, .7].flatMap(i => [.5, .1, .9, .3, .7].map(j => [l + w * i, t + h * j]));
  const [px, py] = at.find(p => root.elementFromPoint(...p) === e) || at[0];
  point = [x + px, y + py];
  let inner = null;
  try { inner = e.contentDocument } catch (_) {}
  if (inner) { x += r.left + e.clientLeft; y += r.top + e.clientTop }
  root = inner || e.shadowRoot;
  if (!root) return point;
}
})()"""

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
return {tag: e.localName, selector: path(e), text: clip(text.replace(/\\s+/g, " ").trim(), 200), attributes: attrs, styles};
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
        self.file = None  # where they are kept across a restart, set by load()
        self.asked = 0.0  # when an agent last looked for notes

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
                    "title": title, "element": element, "target": target}
            if shot:
                note["screenshot"] = await asyncio.to_thread(self._save_shot, note["id"], shot)
            self.notes[note["id"]] = note
            self._save()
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
        await self._hover(session)
        # A cross-site iframe is a target of its own: without the picker there too, the click would reach its page.
        await self.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}, session)

    async def _hover(self, session):
        """Tell the picker what the pointer already rests on. It takes a click only after it saw a move: without this, a
        click before the mouse moves would go to the page, and could buy something."""
        try:
            point = await self._evaluate(HOVERED, session)
        except (RuntimeError, KeyError):
            point = None
        if point or self.sessions[session][1] is None:  # nothing known under it: any point still makes the picker take the click
            x, y = point or (1, 1)
            await self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, session)

    async def _evaluate(self, expression, session):
        """In an isolated world of the session's top frame: the page cannot see it."""
        world = (await self.send("Page.createIsolatedWorld", {"frameId": self.sessions[session][0], "worldName": "pd"}, session))["executionContextId"]
        r = await self.send("Runtime.evaluate", {"expression": expression, "contextId": world, "returnByValue": True}, session)
        return r["result"].get("value")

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
        """The element's details, and a PNG of it (bytes) or None."""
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
        try:
            xs, ys = await self._quad(session, "border", backendNodeId=node)
            x, y, w, h = min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
            while (inner := self.sessions[session])[1]:  # in a cross-site iframe: add where that frame sits
                session = inner[1]
                owner = await self.send("DOM.getFrameOwner", {"frameId": inner[0]}, session)
                fx, fy = await self._quad(session, "content", backendNodeId=owner["backendNodeId"])
                x, y = x + min(fx), y + min(fy)
            element["box"] = [round(v) for v in (x, y, w, h)]
            width, height, left, top = await self._evaluate("[innerWidth, innerHeight, scrollX, scrollY]", main)
            x0, y0 = max(0, x - SHOT_MARGIN), max(0, y - SHOT_MARGIN)
            x1, y1 = min(width, x + w + SHOT_MARGIN), min(height, y + h + SHOT_MARGIN)
            if x1 - x0 < 1 or y1 - y0 < 1:
                raise RuntimeError("the element is off screen")
            # Chrome cuts it out: the size of a whole screenshot does not always match a viewport an agent has set.
            png = await self.send("Page.captureScreenshot", {"format": "png", "clip": {
                "x": x0 + left, "y": y0 + top, "width": x1 - x0, "height": y1 - y0, "scale": 1}}, main)
        except (RuntimeError, KeyError, TypeError) as e:  # nothing to see (display: contents), or the frame went away
            self.log(f"annotate: no screenshot: {e}")
            return element, None
        return element, base64.b64decode(png["data"])

    async def _quad(self, session, part, **node):
        quad = (await self.send("DOM.getBoxModel", node, session))["model"][part]
        return quad[::2], quad[1::2]

    def _save_shot(self, note_id, png):
        try:
            folder = paths.ensure_private_dir(paths.tmp_dir() / "notes")
            path = folder / f"{note_id}.png"
            path.write_bytes(png)
            return str(path)
        except OSError as e:
            self.log(f"annotate: no screenshot: {e}")
            return None

    # --- the notes ---

    def load(self, file):
        """Take back the notes of the daemon that ran before this one."""
        self.file = file
        try:
            self.notes = {n["id"]: n for n in json.loads(file.read_text(encoding="utf-8")) if n["state"] and n["element"]}
        except FileNotFoundError:
            pass
        except Exception as e:  # a damaged file must never keep the daemon from starting
            self.log(f"annotate: load notes: {e!r}")

    def _save(self):
        old = [n for n in self.notes.values() if n["state"] != "sent" and time.time() - n["at"] > MAX_AGE]
        for n in old + list(self.notes.values())[:-KEEP]:
            self._forget(n["id"])
        if not self.file:
            return
        try:
            tmp = self.file.with_name(f"{self.file.name}.tmp")
            tmp.write_text(json.dumps(list(self.notes.values())), encoding="utf-8")
            os.replace(tmp, self.file)
        except OSError as e:
            self.log(f"annotate: save notes: {e}")

    def _forget(self, note_id):
        note = self.notes.pop(note_id, None)
        if note and note.get("screenshot"):
            try:
                os.unlink(note["screenshot"])
            except OSError:
                pass

    @staticmethod
    def view(note):
        return {k: v for k, v in note.items() if k not in ("state", "target") and v is not None}

    def write(self, note_id, text):
        """The person typed (or, with no text, dropped) the note of a pick."""
        note = self.notes.get(note_id)
        if note is None:
            return {"error": "note-unknown: paddock no longer has this pick. Copy your text, then pick the element again."}
        if note["state"] != "draft":
            return {"sent": note_id}
        if not text.strip():
            self._forget(note_id)
            self._save()
            return {"dropped": note_id}
        note.update(note=text.strip()[:4000], state="sent")
        self._save()
        return {"sent": note_id, "waiting": time.time() - self.asked < 3}  # waiting: an agent is, so it gets it at once

    def delete(self, note_id):
        """The person took back a note no agent has collected."""
        if (note := self.notes.get(note_id)) and note["state"] == "sent":
            self._forget(note_id)
            self._save()
        return {"deleted": note_id}

    def unread(self):
        """The notes no agent has collected, for the person's list."""
        return [{"id": n["id"], "note": n["note"], "title": n["title"] or n["url"]} for n in self.notes.values() if n["state"] == "sent"]

    def take(self, taken=False, tab_of=lambda target: None):
        """Notes for an agent: the new ones, each handed out once, or with taken=True those handed out before.
        tab_of: the tab's handle now (a restart can change it), or None if it closed."""
        self.asked = time.time()
        out = [n for n in self.notes.values() if n["state"] == ("taken" if taken else "sent")]
        for n in out:
            n.update(state="taken", tab=tab_of(n["target"]))
            if n.get("screenshot") and not os.path.exists(n["screenshot"]):
                n["screenshot"] = None
        if out:
            self._save()
        return [self.view(n) for n in out]
