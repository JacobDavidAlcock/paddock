// Paddock companion: groups agent tabs in Chrome and surfaces agents' questions.
// It reads tab ownership from the local daemon through the native host (paddock setup extension) and never
// attaches to a page: chrome.debugger.getTargets() only maps the daemon's target ids to Chrome's tab ids.
const HOST = "com.paddock.host";
const COLORS = ["blue", "green", "purple", "cyan", "orange", "pink", "yellow", "red"];
let port = null;
let waiting = 0; // questions for the person
let picking = false; // the element picker is on
let target = null; // the page it is, or was last, on
let noteWin = null; // the open note window: {id, error}
const ours = new Set(); // tab ids Paddock grouped, so it never ungroups the person's own groups

function colorFor(key) {
  let h = 0;
  for (const c of key) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return COLORS[h % COLORS.length];
}

function badge() {
  chrome.action.setBadgeText({text: picking ? "pick" : waiting ? String(waiting) : ""});
  chrome.action.setBadgeBackgroundColor({color: picking ? "#2f6df6" : "#c27c0e"});
}

// Annotate: the picker runs in the tab the person is looking at, and only after they ask for it.
async function annotate() {
  if (noteWin && !noteWin.error) return chrome.windows.update(noteWin.id, {focused: true}); // finish that note first
  if (picking) return;
  setPicking(true);
  try {
    const w = await chrome.windows.getLastFocused({windowTypes: ["normal"]});
    const [tab] = await chrome.tabs.query({active: true, windowId: w.id});
    target = ((await chrome.debugger.getTargets()).find(t => t.tabId === tab.id && t.type === "page") || {}).id;
    if (!port) return onPicked({error: "Not connected to paddock. Run paddock setup extension, then any paddock command."});
    if (!target) return onPicked({error: "Paddock can't annotate this page. Open a website and try again."});
    port.postMessage({cmd: "annotate", target});
  } catch (e) {
    onPicked({error: String(e.message || e)});
  }
}

function setPicking(on) {
  picking = on;
  chrome.storage.session.set({picking});
  badge();
}

async function onPicked(msg) {
  if (msg.note || msg.error) await noteWindow({note: msg.note, error: msg.error});
  setPicking(false);
}

async function noteWindow(pick) {
  if (noteWin) await chrome.windows.remove(noteWin.id).catch(() => {}); // only ever one
  await chrome.storage.session.set({pick, noted: null});
  const w = await chrome.windows.getLastFocused({windowTypes: ["normal"]}), width = 420, height = pick.error ? 170 : 400;
  const made = await chrome.windows.create({type: "popup", url: "note.html", width, height, focused: true,
    left: Math.round(w.left + (w.width - width) / 2), top: Math.round(w.top + (w.height - height) / 3)});
  noteWin = {id: made.id, error: !!pick.error};
}
chrome.windows.onRemoved.addListener(id => { if (noteWin && noteWin.id === id) noteWin = null; });

// Held down, the keys repeat: only the first press counts.
let pressed = 0;
function onCommand(name) {
  const again = Date.now() - pressed < 1000;
  pressed = Date.now();
  if (name === "annotate" && !again) annotate();
}
chrome.commands.onCommand.addListener(onCommand);

function connect() {
  port = chrome.runtime.connectNative(HOST);
  port.onMessage.addListener(onMessage);
  port.onDisconnect.addListener(() => {
    const why = chrome.runtime.lastError ? chrome.runtime.lastError.message : "";
    port = null;
    setPicking(false);
    chrome.storage.session.set({state: {connected: false, error: why, tabs: []}});
    chrome.action.setBadgeText({text: "off"});
    chrome.action.setBadgeBackgroundColor({color: "#8e8e93"});
    setTimeout(connect, 5000);
  });
}

async function onMessage(msg) {
  if (msg.type === "picked") return onPicked(msg);
  if (msg.type === "noted") return chrome.storage.session.set({noted: msg});
  if (msg.type !== "state") return;
  await chrome.storage.session.set({state: msg});
  waiting = msg.tabs.filter(t => t.ask).length;
  badge();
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
  if ((msg.cmd === "answer" || msg.cmd === "note") && port) port.postMessage(msg);
  if (msg.cmd === "annotate") picking && port ? port.postMessage({cmd: "annotate", target}) : annotate(); // again: cancels
  if (msg.cmd === "show") {
    chrome.tabs.update(msg.tabId, {active: true});
    chrome.tabs.get(msg.tabId).then(t => chrome.windows.update(t.windowId, {focused: true}));
  }
  reply({ok: !!port});
});

connect();
