// Paddock companion: groups agent tabs in Chrome and surfaces agents' questions.
// It reads tab ownership from the local daemon through the native host (paddock setup extension) and never
// attaches to a page: chrome.debugger.getTargets() only maps the daemon's target ids to Chrome's tab ids.
const HOST = "com.paddock.host";
const COLORS = ["blue", "green", "purple", "cyan", "orange", "pink", "yellow", "red"];
let port = null;
const ours = new Set(); // tab ids Paddock grouped, so it never ungroups the person's own groups

function colorFor(key) {
  let h = 0;
  for (const c of key) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return COLORS[h % COLORS.length];
}

function connect() {
  port = chrome.runtime.connectNative(HOST);
  port.onMessage.addListener(onMessage);
  port.onDisconnect.addListener(() => {
    const why = chrome.runtime.lastError ? chrome.runtime.lastError.message : "";
    port = null;
    chrome.storage.session.set({state: {connected: false, error: why, tabs: []}});
    chrome.action.setBadgeText({text: "off"});
    chrome.action.setBadgeBackgroundColor({color: "#8e8e93"});
    setTimeout(connect, 5000);
  });
}

async function onMessage(msg) {
  if (msg.type !== "state") return;
  await chrome.storage.session.set({state: msg});
  const waiting = msg.tabs.filter(t => t.ask).length;
  chrome.action.setBadgeText({text: waiting ? String(waiting) : ""});
  chrome.action.setBadgeBackgroundColor({color: "#c27c0e"});
  await group(msg.tabs);
}

async function group(tabs) {
  const targets = await chrome.debugger.getTargets();
  const tabOf = Object.fromEntries(targets.filter(t => t.tabId !== undefined).map(t => [t.id, t.tabId]));
  const want = new Map(); // "windowId|key" -> {key, ask, tabIds}
  const held = new Set();
  for (const t of tabs) {
    const tabId = tabOf[t.target];
    if (!t.held || tabId === undefined) continue;
    let tab;
    try { tab = await chrome.tabs.get(tabId); } catch (_) { continue; }
    const key = t.label || t.task || t.name || "agent";
    const slot = `${tab.windowId}|${key}`;
    if (!want.has(slot)) want.set(slot, {key, ask: false, tabIds: [], windowId: tab.windowId});
    const g = want.get(slot);
    g.tabIds.push(tabId);
    g.ask = g.ask || !!t.ask;
    held.add(tabId);
  }
  for (const g of want.values()) {
    const existing = await chrome.tabGroups.query({windowId: g.windowId, title: g.key});
    const groupId = await chrome.tabs.group({tabIds: g.tabIds, ...(existing[0] ? {groupId: existing[0].id} : {createProperties: {windowId: g.windowId}})});
    await chrome.tabGroups.update(groupId, {title: (g.ask ? "✋ " : "") + g.key, color: colorFor(g.key)});
    g.tabIds.forEach(id => ours.add(id));
  }
  for (const id of [...ours]) { // released tabs leave their group
    if (held.has(id)) continue;
    ours.delete(id);
    try { await chrome.tabs.ungroup(id); } catch (_) {}
  }
}

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg.cmd === "answer" && port) port.postMessage(msg);
  if (msg.cmd === "show") {
    chrome.tabs.update(msg.tabId, {active: true});
    chrome.tabs.get(msg.tabId).then(t => chrome.windows.update(t.windowId, {focused: true}));
  }
  reply({ok: !!port});
});

connect();
