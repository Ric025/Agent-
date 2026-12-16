// 本机办公助手的 Chrome 扩展（版本 30）。
//
// 做的事：连上这台电脑上的办公助手（ws://127.0.0.1:端口/extension），用 chrome.debugger 操作「助手」那一组标签页。
// 学的是 OpenClaw 的 Chrome 扩展（标签组当准入名单、chrome.debugger、本机中转），Claude in Chrome、Codex 的 Chrome 扩展
// 也是同一类做法。
//
// 规矩（扩展这边自己守，不靠对面）：
// - 只碰「助手」组里的标签页。程序新开的标签页都放进这一组；你把标签页拖出这一组，它就碰不到了（马上断开调试）。
// - 不碰 chrome://、扩展页面、无痕窗口。
// - cookie、浏览器存储、整个浏览器这一层的命令一律拒绝（见 BLOCKED）；Target.* 只放行三条。
// - 只去允许的网站（版本 31）：名单由助手连上以后发过来（没连上时是空的 = 哪都不让去）。接上调试的标签页里，
//   整页的跳转（点链接、网页自己跳、重定向、提交表单）去名单以外的，请求发出去之前就拦下（Fetch 拦截，只拦"文档"这一类请求）。
//   这些标签页弹出来的新标签页，去名单以外的马上关掉（这一条拦不住第一下请求，所以助手那边点链接之前还会先看链接去哪）。
// - 配对：贴进来的配对码里有端口和密钥。连上以后双方各用密钥证明一次自己（挑战应答），密钥不在网上传。
// - 弹出窗口里可以随时"断开"。Chrome 顶上会显示"正在调试此浏览器"，点那里的"取消"也会断开。

const GROUP_TITLE = '助手';
const PROTOCOL = 2;
const BLOCKED = [/^Browser\./, /^Storage\./, /^SystemInfo\./, /^Fetch\./, /^DOMStorage\./, /^IndexedDB\./, /^CacheStorage\./, /^Security\./,
  /^Network\.(getAllCookies|getCookies|setCookie|setCookies|deleteCookies|clearBrowserCookies|clearBrowserCache)$/,
  /^Page\.(getCookies|setCookie|deleteCookie|setBypassCSP)$/];
const TARGET_OK = new Set(['Target.setAutoAttach', 'Target.detachFromTarget', 'Target.getTargetInfo']);

export function blocked(method) {
  if (typeof method !== 'string') return true;
  if (method.startsWith('Target.')) return !TARGET_OK.has(method);
  return BLOCKED.some((r) => r.test(method));
}

let ws = null;
let authed = false;
let sites = [];                    // 只允许去这些网站（助手连上以后发过来）
const children = new Set();        // 接上调试的标签页弹出来的新标签页：去名单以外的就关掉
const mainFrame = new Map();       // tabId → 这个标签页最外层那一框的编号（判断"是不是整页的跳转"用）
const openGuard = new Map();       // tabId → 装在网页里的那段"弹窗先看去哪"的脚本的编号

export function hostAllowed(url, list = sites) {
  if (!url || url === 'about:blank') return true;
  let u;
  try { u = new URL(url); } catch (e) { return false; }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
  const h = u.hostname.replace(/^\[|\]$/g, '').replace(/^\.+|\.+$/g, '').toLowerCase();
  return list.some((s) => h === s || h.endsWith('.' + s));
}

function setSites(list) {
  sites = Array.isArray(list)
    ? list.map((s) => String(s || '').trim().replace(/^\.+|\.+$/g, '').toLowerCase()).filter(Boolean) : [];
  for (const tabId of [...attached]) installOpenGuard(tabId).catch(() => {});
}

// 装进网页里的一小段：网页用脚本弹新窗口（window.open）去名单以外的网站时，不弹。
// 弹出来的标签页不归扩展调试，等它开始加载再关就晚了一步，所以在弹之前拦。别的弹法（见 closeIfAway）只能事后关。
export function openGuardSource(list = sites) {
  return '(() => { const sites = ' + JSON.stringify(list) + ';'
    + ' const ok = (h) => { h = String(h || "").replace(/^\\[|\\]$/g, "").replace(/^\\.+|\\.+$/g, "").toLowerCase();'
    + ' return sites.some((s) => h === s || h.endsWith("." + s)); };'
    + ' const open = window.open;'
    + ' window.open = function (url) { try { if (url != null && String(url) !== "") { const u = new URL(String(url), document.baseURI);'
    + ' if ((u.protocol === "http:" || u.protocol === "https:") && !ok(u.hostname)) return null; } } catch (e) {}'
    + ' return open.apply(this, arguments); }; })();';
}

async function installOpenGuard(tabId) {
  const old = openGuard.get(tabId);
  if (old) {
    openGuard.delete(tabId);
    try { await chrome.debugger.sendCommand({ tabId }, 'Page.removeScriptToEvaluateOnNewDocument', { identifier: old }); } catch (e) { /* 没了就算了 */ }
  }
  const r = await chrome.debugger.sendCommand({ tabId }, 'Page.addScriptToEvaluateOnNewDocument', { source: openGuardSource() });
  if (r && r.identifier) openGuard.set(tabId, r.identifier);
}

function hostOf(url) {
  try { return new URL(url).hostname; } catch (e) { return ''; }
}
let status = { state: 'off', detail: '' };
const attached = new Set();
let reconnectTimer = null;

function setStatus(state, detail) {
  status = { state, detail: detail || '', at: Date.now() };
  chrome.storage.session.set({ status }).catch(() => {});
  const text = state === 'connected' ? '' : state === 'off' ? '' : '!';
  chrome.action.setBadgeText({ text }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ color: '#b3261e' }).catch(() => {});
}

function hex(buf) {
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, '0')).join('');
}

function randomHex(n) {
  const a = new Uint8Array(n);
  crypto.getRandomValues(a);
  return hex(a);
}

export function parseCode(code) {
  const parts = String(code || '').trim().split('.');
  if (parts.length !== 3 || parts[0] !== 'CA1' || !/^\d+$/.test(parts[1])) throw new Error('配对码不对');
  const b64 = parts[2].replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (parts[2].length % 4)) % 4);
  const raw = atob(b64);
  const key = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) key[i] = raw.charCodeAt(i);
  if (key.length !== 32) throw new Error('配对码不对');
  const port = Number(parts[1]);
  if (!(port > 0 && port < 65536)) throw new Error('配对码不对');
  return { port, key };
}

async function proof(key, role, nonce) {
  const k = await crypto.subtle.importKey('raw', key, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  const sig = await crypto.subtle.sign('HMAC', k, new TextEncoder().encode('ca-own-chrome|' + PROTOCOL + '|' + role + '|' + nonce));
  return hex(sig);
}

function send(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
}

// ---- 「助手」组 ----

async function groupIds() {
  const groups = await chrome.tabGroups.query({ title: GROUP_TITLE });
  return new Set(groups.map((g) => g.id));
}

function usableUrl(url) {
  return !url || url === 'about:blank' || /^https?:\/\//i.test(url);
}

async function agentTabs() {
  const ids = await groupIds();
  if (!ids.size) return [];
  const tabs = await chrome.tabs.query({});
  return tabs.filter((t) => ids.has(t.groupId) && !t.incognito && usableUrl(t.url || t.pendingUrl));
}

async function inGroup(tabId) {
  try {
    const t = await chrome.tabs.get(tabId);
    if (t.incognito || !usableUrl(t.url || t.pendingUrl)) return null;
    const ids = await groupIds();
    return ids.has(t.groupId) ? t : null;
  } catch (e) {
    return null;
  }
}

async function tabList() {
  return (await agentTabs()).map((t) => ({ tabId: t.id, url: t.url || t.pendingUrl || '', title: t.title || '', active: !!t.active }));
}

let tabsTimer = null;
function sendTabsSoon() {
  if (!authed) return;
  clearTimeout(tabsTimer);
  tabsTimer = setTimeout(async () => send({ type: 'tabs', tabs: await tabList() }), 150);
}

async function targetIdOf(tabId) {
  const targets = await chrome.debugger.getTargets();
  const t = targets.find((x) => x.tabId === tabId);
  return t ? t.id : '';
}

async function attach(tabId) {
  if (!attached.has(tabId)) {
    await chrome.debugger.attach({ tabId }, '1.3');
    attached.add(tabId);
    try {
      // 整页跳转的门：只拦"文档"类的请求，别的请求不经过这里。
      // 最外层那一框的编号现在就记下（之后跟着 Page.frameNavigated 更新）：请求停在门口的时候不能再发别的命令去问，
      // Page.navigate 没回来之前，同一个标签页上的命令都排在它后面，会互相等死
      const tree = await chrome.debugger.sendCommand({ tabId }, 'Page.getFrameTree');
      mainFrame.set(tabId, tree && tree.frameTree && tree.frameTree.frame ? tree.frameTree.frame.id : '');
      await chrome.debugger.sendCommand({ tabId }, 'Fetch.enable',
        { patterns: [{ urlPattern: '*', resourceType: 'Document', requestStage: 'Request' }] });
      await installOpenGuard(tabId);
    } catch (e) {
      await detach(tabId);              // 门装不上就不接这个标签页
      throw e;
    }
  }
  return targetIdOf(tabId);
}

async function onPaused(tabId, p) {
  let ok = true;
  if (p.resourceType === 'Document') {
    const main = mainFrame.get(tabId) || '';
    if (!main || p.frameId === main) ok = hostAllowed(p.request && p.request.url);       // 只管整页的跳转，页面里嵌的框不管
  }
  try {
    if (ok) {
      await chrome.debugger.sendCommand({ tabId }, 'Fetch.continueRequest', { requestId: p.requestId });
    } else {
      await chrome.debugger.sendCommand({ tabId }, 'Fetch.failRequest', { requestId: p.requestId, errorReason: 'BlockedByClient' });
      send({ type: 'blocked', tabId, host: hostOf(p.request && p.request.url) });
    }
  } catch (e) { /* 标签页已经关了 */ }
}

async function detach(tabId) {
  if (!attached.has(tabId)) return;
  attached.delete(tabId);
  mainFrame.delete(tabId);
  openGuard.delete(tabId);
  try { await chrome.debugger.detach({ tabId }); } catch (e) { /* 已经断开了 */ }
}

async function createTab(url) {
  if (!usableUrl(url)) throw new Error('只能打开 http、https 的网址');
  if (!hostAllowed(url)) throw new Error('这个网站不在允许的名单里');
  const win = await chrome.windows.getLastFocused({ windowTypes: ['normal'] }).catch(() => null);
  // 先开空白页、接上调试、装好门，再去网址：第一下跳转（包括它的重定向）也过门
  const tab = await chrome.tabs.create({ url: 'about:blank', active: false, ...(win && !win.incognito ? { windowId: win.id } : {}) });
  const groups = await chrome.tabGroups.query({ title: GROUP_TITLE, windowId: tab.windowId });
  let groupId;
  if (groups.length) {
    groupId = await chrome.tabs.group({ tabIds: [tab.id], groupId: groups[0].id });
  } else {
    groupId = await chrome.tabs.group({ tabIds: [tab.id], createProperties: { windowId: tab.windowId } });
    await chrome.tabGroups.update(groupId, { title: GROUP_TITLE, color: 'blue', collapsed: false });
  }
  const targetId = await attach(tab.id);
  if (url && url !== 'about:blank') await chrome.tabs.update(tab.id, { url });
  return { tabId: tab.id, targetId };
}

// ---- 中转的命令 ----

async function run(msg) {
  switch (msg.type) {
    case 'createTab':
      return createTab(msg.url);
    case 'attach': {
      if (!(await inGroup(msg.tabId))) throw new Error('这个标签页不在「助手」组里');
      return { targetId: await attach(msg.tabId) };
    }
    case 'detach':
      await detach(msg.tabId);
      return {};
    case 'cdp': {
      if (blocked(msg.method)) throw new Error('扩展不允许这个命令：' + msg.method);
      if (!attached.has(msg.tabId) || !(await inGroup(msg.tabId))) throw new Error('这个标签页不在「助手」组里');
      const target = msg.sessionId ? { tabId: msg.tabId, sessionId: msg.sessionId } : { tabId: msg.tabId };
      return (await chrome.debugger.sendCommand(target, msg.method, msg.params || {})) || {};
    }
    case 'closeTab': {
      if (!(await inGroup(msg.tabId))) throw new Error('这个标签页不在「助手」组里');
      await chrome.tabs.remove(msg.tabId);
      return {};
    }
    case 'activateTab': {
      const t = await inGroup(msg.tabId);
      if (!t) throw new Error('这个标签页不在「助手」组里');
      await chrome.tabs.update(t.id, { active: true });
      await chrome.windows.update(t.windowId, { focused: true });
      return {};
    }
    default:
      throw new Error('不认识的命令');
  }
}

async function onMessage(ev, key, myNonce) {
  let msg;
  try { msg = JSON.parse(ev.data); } catch (e) { return; }
  if (!authed) {
    if (msg.type === 'challenge' && msg.protocol === PROTOCOL) {
      const info = navigator.userAgentData && navigator.userAgentData.brands
        ? (navigator.userAgentData.brands.find((b) => /Chrom/.test(b.brand)) || {}) : {};
      const full = /Chrome\/([\d.]+)/.exec(navigator.userAgent);
      send({ type: 'hello', protocol: PROTOCOL, nonce: myNonce, proof: await proof(key, 'extension', msg.nonce),
             userAgent: navigator.userAgent, browserVersion: 'Chrome/' + (full ? full[1] : info.version || '0'),
             extensionVersion: chrome.runtime.getManifest().version, tabs: [] });
    } else if (msg.type === 'welcome') {
      if (msg.proof !== (await proof(key, 'relay', myNonce))) {
        setStatus('error', '对面没有通过验证（端口上可能是别的程序）');
        ws.close();
        return;
      }
      authed = true;
      setSites(msg.sites);
      setStatus('connected');
      sendTabsSoon();
    } else if (msg.type === 'challenge') {
      setStatus('error', '助手程序和扩展的版本对不上：把两边都更新到最新（扩展在 chrome://extensions 里点“重新加载”）');
    } else if (msg.type === 'refused') {
      setStatus('error', '配对码不对：在助手的 设置 → 操作网页 里重新复制一次');
    }
    return;
  }
  if (msg.type === 'ping') return send({ type: 'pong' });
  if (msg.type === 'sites') return setSites(msg.sites);
  if (typeof msg.seq !== 'number') return;
  try {
    const result = await run(msg);
    send({ type: 'result', seq: msg.seq, result });
  } catch (e) {
    send({ type: 'error', seq: msg.seq, message: String((e && e.message) || e) });
  }
}

export async function connect() {
  if (ws && (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN)) return;
  const { code, enabled } = await chrome.storage.local.get({ code: '', enabled: true });
  if (!enabled) return setStatus('off', '已断开');
  if (!code) return setStatus('error', '还没有配对：把助手设置页上的配对码贴进来');
  let parsed;
  try { parsed = parseCode(code); } catch (e) { return setStatus('error', '配对码不对'); }
  const myNonce = randomHex(16);
  authed = false;
  setStatus('connecting');
  const sock = new WebSocket('ws://127.0.0.1:' + parsed.port + '/extension');
  ws = sock;
  sock.onmessage = (ev) => onMessage(ev, parsed.key, myNonce);
  sock.onclose = () => {
    if (ws !== sock) return;
    ws = null;
    authed = false;
    sites = [];
    children.clear();
    for (const t of [...attached]) detach(t);
    if (status.state === 'connected' || status.state === 'connecting') setStatus('error', '连不上：确认助手程序开着');
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(connect, 5000);
  };
}

export async function disconnect() {
  await chrome.storage.local.set({ enabled: false });
  clearTimeout(reconnectTimer);
  const s = ws;
  ws = null;
  authed = false;
  for (const t of [...attached]) await detach(t);
  if (s) s.close();
  setStatus('off', '已断开');
}

// ---- Chrome 的事件 ----

chrome.debugger.onEvent.addListener((source, method, params) => {
  if (method === 'Fetch.requestPaused' && source.tabId && attached.has(source.tabId) && !source.sessionId) {
    onPaused(source.tabId, params || {});          // 门在扩展里守，不转给助手
    return;
  }
  if (typeof method === 'string' && method.startsWith('Fetch.')) return;
  if (method === 'Page.frameNavigated' && source.tabId && !source.sessionId && params && params.frame && !params.frame.parentId) {
    mainFrame.set(source.tabId, params.frame.id);
  }
  if (!authed || !source.tabId || !attached.has(source.tabId)) return;
  const m = { type: 'cdpEvent', tabId: source.tabId, method, params: params || {} };
  if (source.sessionId) m.sessionId = source.sessionId;
  send(m);
});

chrome.debugger.onDetach.addListener((source, reason) => {
  if (!source.tabId || !attached.has(source.tabId)) return;
  attached.delete(source.tabId);
  mainFrame.delete(source.tabId);
  openGuard.delete(source.tabId);
  send({ type: 'detached', tabId: source.tabId, reason: String(reason || '') });
});

chrome.tabs.onRemoved.addListener((tabId) => {
  attached.delete(tabId);
  mainFrame.delete(tabId);
  openGuard.delete(tabId);
  children.delete(tabId);
  sendTabsSoon();
});

// 接上调试的标签页弹出来的新标签页：去名单以外的马上关掉，之后它再跳到名单以外也关
async function closeIfAway(tab, url) {
  if (hostAllowed(url)) return;
  children.delete(tab.id);
  try { await chrome.tabs.remove(tab.id); } catch (e) { /* 已经关了 */ }
  send({ type: 'blocked', tabId: tab.openerTabId, host: hostOf(url), popup: true });
}

// 怎么认"弹出来的"：有来源标签页，而且一出生就在「助手」组里（Chrome 把从组里的标签页弹出来的新标签页放进同一组；
// 扩展自己开的标签页出生时不在组里，是后放进去的；你后来拖进组里的标签页不算，不会被关）。
chrome.tabs.onCreated.addListener(async (tab) => {
  if (tab.openerTabId == null || tab.groupId == null || tab.groupId < 0 || attached.has(tab.id)) return;
  if (!(await groupIds()).has(tab.groupId)) return;
  children.add(tab.id);
  closeIfAway(tab, tab.pendingUrl || tab.url || '');
});

chrome.tabs.onUpdated.addListener(async (tabId, change) => {
  if ('groupId' in change && attached.has(tabId) && !(await inGroup(tabId))) {
    await detach(tabId);                     // 拖出了「助手」组：马上断开
    send({ type: 'detached', tabId, reason: 'left_group' });
  }
  if ('url' in change && children.has(tabId) && !attached.has(tabId)) {
    const t = await chrome.tabs.get(tabId).catch(() => null);
    if (t) await closeIfAway(t, change.url);
  }
  if ('groupId' in change || 'url' in change || 'title' in change) sendTabsSoon();
});

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (!msg || typeof msg !== 'object') return false;
  if (msg.type === 'status') {
    tabList().then((tabs) => reply({ status, tabs: tabs.length }));
    return true;
  }
  if (msg.type === 'pair') {
    try { parseCode(msg.code); } catch (e) { reply({ ok: false, error: '配对码不对' }); return false; }
    chrome.storage.local.set({ code: String(msg.code).trim(), enabled: true }).then(() => {
      const s = ws;
      ws = null;
      if (s) s.close();
      return connect();
    }).then(() => reply({ ok: true }));
    return true;
  }
  if (msg.type === 'connect') {
    chrome.storage.local.set({ enabled: true }).then(connect).then(() => reply({ ok: true }));
    return true;
  }
  if (msg.type === 'disconnect') {
    disconnect().then(() => reply({ ok: true }));
    return true;
  }
  return false;
});

chrome.alarms.create('reconnect', { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((a) => { if (a.name === 'reconnect') connect(); });
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
connect();
