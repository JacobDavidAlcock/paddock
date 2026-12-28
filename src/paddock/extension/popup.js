const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
async function tabIdOf(target) {
  const t = (await chrome.debugger.getTargets()).find(x => x.id === target);
  return t ? t.tabId : undefined;
}
async function render() {
  const {state, picking} = await chrome.storage.session.get(["state", "picking"]);
  document.getElementById("annotate").textContent = picking ? "Cancel annotating" : "Annotate";
  const s = state || {connected: false, tabs: []};
  const dash = document.getElementById("dash");
  dash.style.display = s.watch ? "" : "none";
  dash.onclick = e => { e.preventDefault(); chrome.tabs.create({url: s.watch}); };
  if (!s.connected) {
    document.getElementById("asks").innerHTML = `<div class="empty">Not connected to paddock. Run <b>paddock setup extension</b>, then any paddock command.${s.error ? "<br><br>" + esc(s.error) : ""}</div>`;
    document.getElementById("tabs").innerHTML = document.getElementById("notes").innerHTML = "";
    return;
  }
  const asks = s.tabs.filter(t => t.ask);
  document.getElementById("asks").innerHTML = asks.map(t => `<div class="ask ${t.ask.kind}"><div class="q">${esc(t.ask.message)}</div>
    <div class="who">${esc(t.label || "An agent")} · ${esc(t.tab)}</div>
    ${t.ask.kind === "approve"
      ? `<button data-a="deny" data-t="${esc(t.tab)}" data-k="${esc(t.ask.id)}">Deny</button> <button class="primary" data-a="approve" data-t="${esc(t.tab)}" data-k="${esc(t.ask.id)}">Approve</button>`
      : `<button class="primary" data-a="done" data-t="${esc(t.tab)}" data-k="${esc(t.ask.id)}">Done</button>`}
    <button data-show="${esc(t.target)}">Open tab</button></div>`).join("");
  const notes = s.notes || [];
  document.getElementById("notes").innerHTML = notes.length ? `<h2>Notes waiting for an agent</h2>` + notes.map(n =>
    `<div class="note"><div title="${esc(n.note)}">${esc(n.note)}<br><span class="who">${esc(n.title)}</span></div><button data-drop="${esc(n.id)}">Delete</button></div>`).join("") : "";
  document.querySelectorAll("[data-drop]").forEach(b => b.onclick = () => chrome.runtime.sendMessage({cmd: "note", id: b.dataset.drop, delete: true}));
  const held = s.tabs.filter(t => t.held);
  document.getElementById("tabs").innerHTML = held.length ? held.map(t => `<div class="tab" data-show="${esc(t.target)}"><b>${esc(t.tab)}</b>
    <span>${esc(t.label || t.task || "")} ${esc(t.title || t.url)}</span></div>`).join("") : `<div class="empty">No agent is using your browser.</div>`;
  document.querySelectorAll("[data-a]").forEach(b => b.onclick = () => chrome.runtime.sendMessage(
    {cmd: "answer", tab: b.dataset.t, ask: b.dataset.k, answer: b.dataset.a}).then(() => setTimeout(render, 400)));
  document.querySelectorAll("[data-show]").forEach(b => b.onclick = async () => {
    const tabId = await tabIdOf(b.dataset.show);
    if (tabId !== undefined) chrome.runtime.sendMessage({cmd: "show", tabId});
  });
}
document.getElementById("annotate").onclick = async e => {
  e.preventDefault();
  await chrome.runtime.sendMessage({cmd: "annotate"});
  window.close();
};
chrome.commands.getAll().then(all => {
  const key = (all.find(c => c.name === "annotate") || {}).shortcut;
  document.getElementById("annotate").title = key ? `Shortcut: ${key}` : "No shortcut yet: set one at chrome://extensions/shortcuts";
});
render();
chrome.storage.session.onChanged.addListener(render);
