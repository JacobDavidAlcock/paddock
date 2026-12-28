// The note for one pick. Page text only ever goes in as text, never as HTML.
const $ = id => document.getElementById(id);
let note = null, timer = null;
let keep = false; // it was sent, or its text (with the screenshot's path) was copied: closing does not drop the pick
let discard = false; // Esc was pressed once with text in the box

const unsaved = () => note && !keep && !discard && $("text").value.trim();
const say = text => { clearTimeout(timer); $("say").textContent = text; };

chrome.storage.session.get("pick").then(({pick}) => {
  if (!pick || !pick.note) {
    $("what").textContent = ((pick && pick.error) || "Nothing was picked.").replace(/^[a-z-]+: /, "");
    $("what").style.whiteSpace = "normal";
    $("title").textContent = "Nothing to annotate";
    $("text").hidden = $("copy").hidden = true;
    $("send").textContent = "OK";
    $("send").onclick = () => window.close();
    $("send").focus();
    return;
  }
  note = pick.note;
  const tag = document.createElement("b");
  tag.textContent = `<${note.element.tag}> `;
  $("what").append(tag, note.element.text || note.element.selector || "");
  if (note.preview) { $("shot").src = note.preview; $("shot").hidden = false; }
  $("text").focus();
});

function send() {
  const text = $("text").value.trim();
  if (!note || !text) return $("text").focus();
  say("Sending…");
  const failed = () => say("Paddock did not answer. Try again, or copy it.");
  timer = setTimeout(failed, 12000);
  chrome.runtime.sendMessage({cmd: "note", id: note.id, text}).then(r => { if (!r.ok) failed(); }, failed);
}

function sent(waiting) {
  keep = true;
  clearTimeout(timer);
  for (const e of document.body.children) e.hidden = e.id !== "done";
  const b = document.createElement("b");
  b.textContent = "Note sent";
  $("done").replaceChildren(b, waiting ? "Your agent was waiting and has it now." : "Now tell your agent you left a note.");
  setTimeout(() => window.close(), 2500);
}

chrome.storage.session.onChanged.addListener(({noted}) => {
  const r = noted && noted.newValue;
  if (!r || !note || r.id !== note.id) return;
  if (r.error) say(r.error.replace(/^[a-z-]+: /, ""));
  else if (r.sent) sent(r.waiting);
});
$("send").onclick = send;
$("copy").onclick = async () => {
  const e = note.element;
  await navigator.clipboard.writeText([$("text").value.trim(), "", `Page: ${note.title} ${note.url}`, `Element: <${e.tag}> ${e.selector || ""}`,
    e.text && `Text: ${e.text}`, note.screenshot && `Screenshot: ${note.screenshot}`].filter((l, i) => l || i === 1).join("\n"));
  keep = true;
  say("Copied.");
};
$("text").oninput = () => { if (discard) { discard = false; say(""); } };
document.addEventListener("keydown", e => {
  if (e.key === "Escape") {
    if (!unsaved()) return window.close();
    discard = true;
    say("Press Esc again to throw this note away.");
  }
  if (e.key === "Enter" && !e.shiftKey && e.target === $("text") && !e.isComposing) { e.preventDefault(); send(); }
});
window.addEventListener("beforeunload", e => { if (unsaved()) e.preventDefault(); }); // Chrome asks before it closes
window.addEventListener("pagehide", () => { if (note && !keep) chrome.runtime.sendMessage({cmd: "note", id: note.id, text: ""}); });
