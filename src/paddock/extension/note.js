// The note for one pick. Page text only ever goes in as text, never as HTML.
const $ = id => document.getElementById(id);
let note = null, keep = false; // keep: it was sent, or its text (with the screenshot's path) was copied
const drop = () => { if (note && !keep) chrome.runtime.sendMessage({cmd: "note", id: note.id, text: ""}); };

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
  $("say").textContent = "Sending…";
  chrome.runtime.sendMessage({cmd: "note", id: note.id, text}).then(r => {
    if (!r.ok) $("say").textContent = "Not connected to paddock. Copy as text instead.";
  });
}
chrome.storage.session.onChanged.addListener(({noted}) => {
  const r = noted && noted.newValue;
  if (!r || !note || r.id !== note.id) return;
  if (r.error) return void ($("say").textContent = r.error);
  if (r.sent) { keep = true; window.close(); }
});
$("send").onclick = send;
$("copy").onclick = async () => {
  const e = note.element;
  await navigator.clipboard.writeText([$("text").value.trim(), "", `Page: ${note.title} ${note.url}`, `Element: <${e.tag}> ${e.selector || ""}`,
    e.text && `Text: ${e.text}`, note.screenshot && `Screenshot: ${note.screenshot}`].filter((l, i) => l || i === 1).join("\n"));
  keep = true;
  $("say").textContent = "Copied.";
};
document.addEventListener("keydown", e => {
  if (e.key === "Escape") window.close();
  if (e.key === "Enter" && !e.shiftKey && e.target === $("text") && !e.isComposing) { e.preventDefault(); send(); }
});
window.addEventListener("pagehide", drop);
