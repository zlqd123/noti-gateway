/* WebChat 消息面板前端逻辑 */

const GATE_WEBCHAT = location.pathname.startsWith("/gate/webchat");
const API = GATE_WEBCHAT ? "/gate/webchat/api" : "/webchat/api";
const WS_PATH = GATE_WEBCHAT ? "/gate/webchat/ws" : "/webchat/ws";
const AUTH_API = "/gate/api";
const SESSION_STORAGE_KEY = "noti_gate_session_v1";
const $ = (sel) => document.querySelector(sel);
const escapeHtml = (s) =>
  String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// 总览与子页面共享当前标签页会话；截止时间来自令牌签发时间，永不滑动。
let authenticated = false;
let sessionToken = "";
let sessionDeadline = 0;
let sessionTimer = null;
const mediaUrls = new Set();
const mediaCache = new Map();
function tokenDeadline(token, expiresIn = 10800) {
  const issued = Number(String(token).split(".", 1)[0]);
  if (!Number.isSafeInteger(issued) || issued <= 0) throw new Error("会话令牌格式无效");
  return Math.min(Date.now() + Math.min(Number(expiresIn), 10800) * 1000, issued * 1000 + 10800000);
}
function armSessionTimer() {
  clearTimeout(sessionTimer);
  sessionTimer = setTimeout(() => showTokenOverlay("登录已满 3 小时，请重新输入动态码"), Math.max(0, sessionDeadline - Date.now()));
}
function checkDeadline() {
  if (sessionToken && Date.now() >= sessionDeadline) showTokenOverlay("登录已满 3 小时，请重新输入动态码");
}
function rememberSession(data) {
  if (!data.token || !(Number(data.expires_in) > 0)) throw new Error("登录响应不完整");
  sessionToken = data.token;
  sessionDeadline = tokenDeadline(sessionToken, data.expires_in);
  if (Date.now() >= sessionDeadline) throw new Error("会话令牌已过期，请重新验证");
  try { sessionStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify({ version: 1, token: sessionToken, expiresAt: sessionDeadline })); } catch { /* 存储不可用时仅当前文档有效。 */ }
  armSessionTimer();
}
function restoreSession() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(SESSION_STORAGE_KEY) || "null");
    if (!saved || saved.version !== 1 || typeof saved.token !== "string") return false;
    sessionToken = saved.token;
    sessionDeadline = tokenDeadline(sessionToken);
    if (Number.isFinite(saved.expiresAt)) sessionDeadline = Math.min(sessionDeadline, saved.expiresAt);
    if (Date.now() >= sessionDeadline) {
      sessionStorage.removeItem(SESSION_STORAGE_KEY); sessionToken = ""; sessionDeadline = 0;
      return false;
    }
    armSessionTimer();
    return true;
  } catch {
    try { sessionStorage.removeItem(SESSION_STORAGE_KEY); } catch { /* 存储可能被禁用。 */ }
    sessionToken = ""; sessionDeadline = 0;
    return false;
  }
}
let sessionEpoch = 0;
let authChannel = null;
try {
  authChannel = new BroadcastChannel("noti-gate-auth");
  authChannel.onmessage = (event) => { if (event.data?.type === "logout") showTokenOverlay("已在另一个页面退出登录"); };
} catch { /* 不支持跨标签页通知时，每次请求仍验证内存令牌。 */ }
for (const name of ["localStorage", "sessionStorage"]) {
  try { window[name].removeItem("webchat_session"); } catch { /* 浏览器可禁用存储。 */ }
}
let aliases = {};
try {
  const saved = JSON.parse(localStorage.getItem("webchat_aliases") || "{}");
  if (saved && typeof saved === "object" && !Array.isArray(saved)) aliases = saved;
} catch { /* 损坏或被禁用的本地别名不应阻止登录。 */ }
function saveAliases() {
  try { localStorage.setItem("webchat_aliases", JSON.stringify(aliases)); } catch { /* 仍保留内存别名。 */ }
}
let chats = [];
let current = null;          // 当前会话 key
let currentMsgs = [];        // 当前会话内存中的消息
let oldestSeq = null;
let hasMore = false;
let loadingHistory = false;  // 历史分页加载中（防重复触发）
let unread = {};             // chat -> 未读数（仅本地）
let replyTarget = null;      // {msg_id, user, nickname, text}
let ws = null;
let wsRetry = 0;
let wsRetryTimer = null;
let botOnline = null;
let pendingFile = null;      // 待发送附件
let pendingFileUrl = null;
let memberMap = {};          // openid -> 昵称（当前会话已见过的成员）
let profiles = {};           // openid -> {username, avatar, allow_proactive_msg}（官方资料，会话级）
let sending = false;         // 发送请求进行中（防连点）
// 当前会话的消息筛选（切换会话/退出登录时重置）
let speakerFilter = "";      // "" = 全部；"bot" = 机器人；其他为发送者 id
let timeFrom = null;         // 起始时间（秒级时间戳，含）
let timeTo = null;           // 结束时间（秒级时间戳，含）
let lastRenderedDay = "";     // 消息区最后渲染的日期分隔，供实时追加判断

/* -------------------------------------------------------------- 工具 */

function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function fmtDay(ts) {
  const d = new Date(ts * 1000);
  const today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  if (sameDay) return "今天";
  const yesterday = new Date(today.getTime() - 86400000);
  if (d.toDateString() === yesterday.toDateString()) return "昨天";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
function fmtFullTime(ts) {
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
function timeTag(ts) {
  const d = new Date(Number(ts) * 1000);
  const text = fmtFullTime(ts);
  const iso = Number.isNaN(d.getTime()) ? "" : d.toISOString();
  return `<time${iso ? ` datetime="${iso}"` : ""} title="${escapeHtml(text)}">${escapeHtml(text)}</time>`;
}
function avatarColor(str) {
  let h = 0;
  for (const ch of String(str)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return `hsl(${h % 360}, 55%, 45%)`;
}
function shortId(s) { return String(s || "").slice(0, 10); }
function avatarSrc(rel) {
  if (!rel) return "";
  try {
    const url = new URL(rel, location.origin);
    if (url.origin !== location.origin || !/^\/(?:gate\/)?webchat\/api\/media$/.test(url.pathname)) return "";
    url.searchParams.delete("token");
    return url.pathname + url.search;
  } catch { return ""; }
}
async function loadProtectedImage(image, rel) {
  const path = avatarSrc(rel), ownEpoch = sessionEpoch;
  if (!path || !sessionToken) return;
  let pending = mediaCache.get(path);
  if (!pending) {
    pending = (async () => {
      const response = await fetch(path, { headers: { "X-Webchat-Token": sessionToken }, credentials: "omit", cache: "no-store" });
      if (ownEpoch !== sessionEpoch) return "";
      if (response.status === 401) { showTokenOverlay("会话已过期，请重新登录"); return ""; }
      if (!response.ok) throw new Error("图片不可用");
      const blob = await response.blob();
      if (ownEpoch !== sessionEpoch) return "";
      if (!blob.type.startsWith("image/")) throw new Error("图片格式不支持");
      const url = URL.createObjectURL(blob); mediaUrls.add(url); return url;
    })();
    mediaCache.set(path, pending);
  }
  try {
    const url = await pending;
    if (url && ownEpoch === sessionEpoch) image.src = url;
  } catch {
    mediaCache.delete(path);
    if (ownEpoch === sessionEpoch) image.dispatchEvent(new Event("error"));
  }
}
function hydrateMedia(root) {
  root.querySelectorAll("img[data-media-src]").forEach((image) => { loadProtectedImage(image, image.dataset.mediaSrc); });
}
function displayName(chat, type, name) {
  // 用户手动改的别名优先，其次官方群名/资料用户名，最后 openid 短格式
  const base = aliases[chat] || name;
  if (base) return base;
  if (type === "friend" && profiles[chat.slice(7)]?.username) return profiles[chat.slice(7)].username;
  return type === "group" ? `群聊 ${shortId(chat.slice(6))}` :
    type === "friend" ? `好友 ${shortId(chat.slice(7))}` :
    type === "dms" ? `私信 ${shortId(chat.slice(4))}` :
    `频道 ${shortId(chat.slice(6))}`;
}
function setStatus(text, cls = "") {
  const el = $("#statusLine");
  el.textContent = text || "";
  el.className = "status-line " + cls;
}
function toast(text, cls = "") {
  const div = document.createElement("div");
  div.className = "toast " + cls;
  div.textContent = text;
  $("#toasts").appendChild(div);
  setTimeout(() => div.remove(), 6000);
}
function updateTitle() {
  const n = Object.values(unread).reduce((a, b) => a + b, 0);
  document.title = n > 0 ? `(${n}) WebChat 消息面板` : "WebChat 消息面板";
}

/* -------------------------------------------------------------- 成员与 @ */

function rebuildMemberMap() {
  const map = {};
  for (const m of currentMsgs) {
    if (m.dir === "in" && m.user && m.user !== "bot") {
      if (m.nickname) map[m.user] = m.nickname;
      else if (!(m.user in map)) map[m.user] = "";
    }
  }
  memberMap = map;
}

function memberName(id) {
  const nick = memberMap[id];
  return escapeHtml(nick || shortId(id));
}

// 展示文本：<@openid> 发送标记与后端渲染的 @openid 都解析成昵称
function renderText(text) {
  let html = escapeHtml(text);
  html = html.replace(/&lt;@(\w{8,})&gt;/g, (m, id) => "@" + memberName(id));
  html = html.replace(/@([0-9A-Fa-f]{12,})/g, (m, id) => "@" + memberName(id));
  return html;
}

// 出站 markdown 卡片的展示层还原（网关 MD 卡片：加粗标题 / 正文 / > 字段 / *页脚*）。
// 先整体转义再识别标记，只处理最常见的行首与行内语法；空行转成段间距。
function renderMd(text) {
  const inline = (t) => escapeHtml(t)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/~~(.+?)~~/g, "<del>$1</del>")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/(^|[^*\w])\*([^*]+)\*(?![\w*])/g, "$1<em>$2</em>");
  const blocks = [];
  let gap = false;
  for (const raw of String(text || "").split("\n")) {
    const line = raw.trim();
    if (!line) { gap = true; continue; }
    let cls = "";
    let body = line;
    let m;
    if ((m = line.match(/^#{1,6}\s+(.*)$/))) { cls = "md-h"; body = m[1]; }
    else if ((m = line.match(/^>\s?(.*)$/))) { cls = "md-quote"; body = m[1]; }
    else if ((m = line.match(/^[-*+]\s+(.*)$/))) { cls = "md-li"; body = "\u2022 " + m[1]; }
    const classes = [cls, gap && "md-gap"].filter(Boolean).join(" ");
    blocks.push(`<div${classes ? ' class="' + classes + '"' : ""}>${inline(body)}</div>`);
    gap = false;
  }
  return `<div class="md-body">${blocks.join("")}</div>`;
}

function openMentionPopup() {
  const popup = $("#mentionPopup");
  const entries = Object.entries(memberMap);
  popup.innerHTML = "";
  if (!entries.length) {
    popup.innerHTML = `<div class="mention-empty">暂无已知成员<br>需先收到过该成员在会话中的发言</div>`;
    popup.hidden = false;
    return;
  }
  entries.sort((a, b) => (b[1] ? 1 : 0) - (a[1] ? 1 : 0));
  for (const [id, nick] of entries) {
    const div = document.createElement("div");
    div.className = "mention-item";
    div.textContent = nick || shortId(id);
    div.title = id;
    div.addEventListener("click", () => {
      insertMentionToken(id);
      closeMentionPopup();
    });
    popup.appendChild(div);
  }
  popup.hidden = false;
}

function closeMentionPopup() {
  $("#mentionPopup").hidden = true;
}

function insertMentionToken(id) {
  const input = $("#input");
  const start = input.selectionStart ?? input.value.length;
  const end = input.selectionEnd ?? start;
  input.setRangeText(`<@${id}>`, start, end, "end");
  input.focus();
  autosize();
}

/* -------------------------------------------------------------- API */

async function api(path, opts = {}) {
  checkDeadline();
  if (!sessionToken) throw new Error("unauthorized");
  const ownEpoch = sessionEpoch;
  const resp = await fetch(API + path, {
    ...opts,
    credentials: "omit",
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      "X-Webchat-Token": sessionToken,
      ...(opts.headers || {}),
    },
  });
  if (ownEpoch !== sessionEpoch) throw Object.assign(new Error("stale"), { stale: true });
  if (resp.status === 401) { showTokenOverlay("会话已过期，请重新登录"); throw new Error("unauthorized"); }
  if (resp.status === 403) { setStatus("跨站请求被拒绝，请从同源入口重试", "err"); throw new Error("forbidden"); }
  const data = await resp.json().catch(() => ({}));
  if (ownEpoch !== sessionEpoch) throw Object.assign(new Error("stale"), { stale: true });
  if (!resp.ok) throw new Error(typeof data.detail === "string" ? data.detail : `请求失败（${resp.status}）`);
  return data;
}

/* -------------------------------------------------------------- 侧栏 */

async function fetchChats() {
  const data = await api("/chats");
  chats = data.chats || [];
  renderChatList();
}

function renderChatList() {
  const kw = $("#search").value.trim().toLowerCase();
  const list = $("#chatList");
  list.innerHTML = "";
  const filtered = chats.filter((c) => {
    if (!kw) return true;
    const alias = (aliases[c.chat] || "").toLowerCase();
    return c.chat.toLowerCase().includes(kw) || alias.includes(kw) ||
      (c.last_text || "").toLowerCase().includes(kw);
  });
  if (!filtered.length) {
    list.innerHTML = `<div class="chat-empty">${kw ? "没有匹配的会话" : "暂无会话<br>收到消息后自动出现"}</div>`;
    return;
  }
  for (const c of filtered) {
    const div = document.createElement("div");
    div.className = "chat-item" + (c.chat === current ? " active" : "");
    const name = displayName(c.chat, c.type, c.name);
    const preview = (c.last_dir === "out" ? "【bot】" : "") + (c.last_text || "");
    const n = unread[c.chat] || 0;
    const av = (c.avatar || (c.type === "friend" && profiles[c.chat.slice(7)]?.avatar) || "");
    const avHtml = av
      ? `<img class="avatar-img" data-media-src="${escapeHtml(avatarSrc(av))}" alt="" onerror="this.remove()">`
      : escapeHtml(name.slice(0, 1));
    div.innerHTML = `
      <div class="chat-avatar" style="background:${avatarColor(c.chat)}">${avHtml}</div>
      <div class="chat-meta">
        <div class="chat-name">${escapeHtml(name)}</div>
        <div class="chat-preview">${escapeHtml(preview)}</div>
      </div>
      <div class="chat-side">
        <span class="chat-time">${c.last_ts ? fmtTime(c.last_ts) : ""}</span>
        ${n ? `<span class="chat-badge">${n > 99 ? "99+" : n}</span>` : ""}
      </div>`;
    div.querySelector(".chat-name").addEventListener("dblclick", () => {
      const input = prompt("重命名会话（留空恢复默认）：", aliases[c.chat] || "");
      if (input === null) return;
      if (input.trim()) aliases[c.chat] = input.trim();
      else delete aliases[c.chat];
      saveAliases();
      renderChatList();
      if (c.chat === current) renderChatHead();
    });
    div.addEventListener("click", () => openChat(c.chat).catch((err) => { if (authenticated) setStatus("加载会话失败：" + err.message, "err"); }));
    list.appendChild(div);
    hydrateMedia(div);
  }
}

/* -------------------------------------------------------------- 消息区 */

async function openChat(chat) {
  const chatInfo = chats.find((c) => c.chat === chat);
  current = chat;
  document.body.classList.add("in-chat");  // 移动端切到对话视图
  unread[chat] = 0;
  updateTitle();
  renderChatList();
  renderChatHead(chatInfo);
  setStatus("");
  currentMsgs = [];
  memberMap = {};
  oldestSeq = null;
  hasMore = false;
  resetMessageFilter();
  setPendingFile(null);  // 切换会话必须清空附件，防止发错目标
  closeMentionPopup();
  $("#loadMoreWrap").hidden = true;
  await reloadHistory();
  await refreshReplyTarget();
  if (chat.startsWith("friend_")) warmProfile(chat.slice(7));
}

// 拉取单个用户官方资料（用户名/头像/主动消息权限），完成后刷新列表与头部
async function warmProfile(openid) {
  if (!openid || profiles[openid]) { renderChatHead(chats.find((c) => c.chat === current)); return; }
  try {
    const d = await api(`/user_info?openid=${encodeURIComponent(openid)}`);
    if (d && d.ok) {
      profiles[openid] = d;
      renderChatList();
      renderChatHead(chats.find((c) => c.chat === current));
    } else {
      profiles[openid] = { username: "", avatar: "", allow_proactive_msg: null };  // 负缓存防反复请求
    }
  } catch { /* 静默：面板资料是增强信息，失败不影响主功能 */ }
}

function proactiveBadge(profile) {
  if (!profile || typeof profile.allow_proactive_msg !== "boolean") return "";
  return profile.allow_proactive_msg
    ? " · ✅ 主动消息：允许"
    : " · ⚠️ 主动消息受限（被动回复窗口外发不出）";
}

function renderChatHead(chatInfo) {
  const headAv = $("#headAvatar");
  if (!current) { $("#chatTitle").textContent = "选择一个会话"; $("#chatSub").textContent = ""; $("#renameBtn").hidden = true; headAv.hidden = true; $("#msgFilter").hidden = true; return; }
  const type = chatInfo ? chatInfo.type : current.split("_", 1)[0];
  $("#chatTitle").textContent = displayName(current, type, chatInfo && chatInfo.name);
  const typeText = { group: "QQ 群聊", friend: "好友私聊", dms: "群私信", guild: "频道" }[type] || type;
  const p = type === "friend" ? profiles[current.slice(7)] : null;
  let sub = `${typeText} · ${current}`;
  if (p && p.username) sub = `${typeText} · ${p.username}`;
  sub += proactiveBadge(p);
  $("#chatSub").textContent = sub;
  if (p && p.avatar) { loadProtectedImage(headAv, p.avatar); headAv.hidden = false; }
  else headAv.hidden = true;
  $("#renameBtn").hidden = false;
  $("#msgFilter").hidden = false;
}

/* -------------------------------------------------------------- 消息筛选 */

function inputToEpoch(value) {
  if (!value) return null;
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
}

function filterActive() {
  return Boolean(speakerFilter) || timeFrom !== null || timeTo !== null;
}

function matchesFilter(m) {
  if (speakerFilter === "bot") {
    if (m.dir !== "out") return false;
  } else if (speakerFilter) {
    if (m.dir === "out" || String(m.user || "") !== speakerFilter) return false;
  }
  const ts = Number(m.ts);
  if (timeFrom !== null && (!Number.isFinite(ts) || ts < timeFrom)) return false;
  if (timeTo !== null && (!Number.isFinite(ts) || ts > timeTo)) return false;
  return true;
}

function rebuildSpeakerOptions() {
  const select = $("#speakerFilter");
  if (!select) return;
  const previous = select.value;
  const entries = new Map([["bot", "bot（机器人）"]]);
  for (const m of currentMsgs) {
    if (m.dir === "out" || !m.user) continue;
    if (!entries.has(String(m.user))) {
      entries.set(String(m.user), m.nickname || shortId(m.user));
    }
  }
  select.replaceChildren();
  const all = document.createElement("option");
  all.value = "";
  all.textContent = "全部";
  select.appendChild(all);
  for (const [id, label] of entries) {
    const option = document.createElement("option");
    option.value = id;
    option.textContent = label;
    select.appendChild(option);
  }
  if ([...select.options].some((option) => option.value === previous)) select.value = previous;
  else speakerFilter = "";
}

function updateFilterCount() {
  const el = $("#filterCount");
  if (!el) return;
  if (!filterActive()) {
    el.textContent = currentMsgs.length ? `${currentMsgs.length} 条消息` : "";
    return;
  }
  const shown = currentMsgs.filter(matchesFilter).length;
  el.textContent = `已筛选 ${shown} / ${currentMsgs.length} 条`;
}

function applyFilterChange() {
  speakerFilter = $("#speakerFilter").value;
  timeFrom = inputToEpoch($("#timeFrom").value);
  timeTo = inputToEpoch($("#timeTo").value);
  renderMessages(false);
}

function resetMessageFilter() {
  speakerFilter = "";
  timeFrom = null;
  timeTo = null;
  lastRenderedDay = "";
  const speaker = $("#speakerFilter");
  if (speaker) speaker.value = "";
  const from = $("#timeFrom");
  const to = $("#timeTo");
  if (from) from.value = "";
  if (to) to.value = "";
  const count = $("#filterCount");
  if (count) count.textContent = "";
}


async function reloadHistory() {
  const data = await api(`/messages?chat=${encodeURIComponent(current)}&limit=100`);
  currentMsgs = data.messages || [];
  rebuildMemberMap();
  hasMore = !!data.has_more;
  if (currentMsgs.length) oldestSeq = currentMsgs[0].seq;
  rebuildSpeakerOptions();
  renderMessages();
  $("#loadMoreWrap").hidden = !hasMore;
}

async function loadMore() {
  if (!current || oldestSeq === null || loadingHistory) return;
  loadingHistory = true;
  const btn = $("#loadMoreBtn");
  btn.disabled = true;
  btn.textContent = "加载中…";
  const area = $("#msgArea");
  const prevHeight = area.scrollHeight;
  const prevTop = area.scrollTop;
  try {
    const data = await api(`/messages?chat=${encodeURIComponent(current)}&limit=100&before=${oldestSeq}`);
    const older = data.messages || [];
    if (older.length) {
      oldestSeq = older[0].seq;
      currentMsgs = older.concat(currentMsgs);
      rebuildMemberMap();
      rebuildSpeakerOptions();
      renderMessages(false);
      // 前插内容后保持视口停在原消息上
      area.scrollTop = area.scrollHeight - prevHeight + prevTop;
    }
    hasMore = !!data.has_more && older.length > 0;
    $("#loadMoreWrap").hidden = !hasMore;
  } finally {
    btn.disabled = false;
    btn.textContent = "加载更早的消息";
    loadingHistory = false;
  }
}

function renderMessages(scrollBottom = true) {
  const list = $("#msgList");
  list.innerHTML = "";
  lastRenderedDay = "";
  for (const m of currentMsgs) {
    if (!matchesFilter(m)) continue;
    const day = fmtDay(m.ts);
    if (day !== lastRenderedDay) {
      const divider = document.createElement("div");
      divider.className = "day-divider";
      divider.textContent = day;
      list.appendChild(divider);
      lastRenderedDay = day;
    }
    list.appendChild(renderMsg(m));
  }
  if (!list.childElementCount) {
    const empty = document.createElement("div");
    empty.className = "filter-empty";
    empty.textContent = filterActive() ? "没有符合筛选条件的消息" : "暂无消息";
    list.appendChild(empty);
  }
  updateFilterCount();
  if (scrollBottom) scrollBottomIfNear(true);
}

// 消息文本里的 QQ 图片直链（聊天记录/合并转发会把图片展平成 URL 文本）
function extractImageUrls(text) {
  return (String(text).match(/https:\/\/multimedia\.nt\.qq\.com\.cn\/download\?[^\s"']+/g) || []);
}

function renderMsg(m) {
  const out = m.dir === "out";
  const div = document.createElement("div");
  div.className = "msg " + (out ? "out" : "in");
  const who = out ? "bot" : (m.nickname || shortId(m.user));
  const meta = `${escapeHtml(who)} · ${timeTag(m.ts)}` +
    (m.msg_id ? `<span class="msg-id">#${escapeHtml(shortId(m.msg_id))}</span>` : "");
  const replyFlag = out && m.reply_to ? `<div class="reply-flag">↩ 被动回复</div>` : "";
  // 出站卡片按 markdown 还原展示；其余（用户消息、纯文本）保持原样
  const content = out && m.kind === "markdown"
    ? renderMd(m.text || "")
    : renderText(m.text || "");
  const p = !out && m.user ? profiles[m.user] : null;
  const inAv = p && p.avatar ? `<img class="avatar-img" data-media-src="${escapeHtml(avatarSrc(p.avatar))}" alt="" onerror="this.remove()">` : escapeHtml(who.slice(0, 1));
  const outAv = `<span class="bot-avatar-mark" aria-label="bot">🐳</span>`;
  div.innerHTML = `
    <div class="msg-avatar" style="background:${avatarColor(out ? "bot" : m.user)}">${out ? outAv : inAv}</div>
    <div class="msg-body">
      <div class="msg-meta">${meta}</div>
      <div class="bubble">${replyFlag}${content}</div>
    </div>`;
  // 图片：附件 URL + 文本内嵌 URL 合并去重，经面板代理展示（本地转存优先）
  const urls = [...new Set([...(m.media_urls || []), ...extractImageUrls(m.text || "")])];
  if (urls.length) {
    const mediaBox = document.createElement("div");
    mediaBox.className = "msg-media";
    for (const u of urls) {
      const img = document.createElement("img");
      img.className = "msg-img";
      loadProtectedImage(img, `${API}/media?u=${encodeURIComponent(u)}`);
      img.loading = "lazy";
      img.alt = "[图片]";
      img.title = "点击查看原图";
      img.addEventListener("error", () => {
        const ph = document.createElement("span");
        ph.className = "img-broken";
        ph.textContent = "[图片已过期或无法加载]";
        img.replaceWith(ph);
      });
      img.addEventListener("click", () =>
        { if (img.src.startsWith("blob:")) window.open(img.src, "_blank", "noopener,noreferrer"); });
      mediaBox.appendChild(img);
    }
    div.querySelector(".msg-body").appendChild(mediaBox);
  }
  // 悬停操作：收到的消息可设为回复目标；bot 消息可复用文本
  const actions = document.createElement("div");
  actions.className = "msg-actions";
  if (!out && m.msg_id) {
    const btn = document.createElement("button");
    btn.textContent = "↩ 回复";
    btn.addEventListener("click", () => {
      setReplyTarget({ msg_id: m.msg_id, user: m.user, nickname: m.nickname, text: m.text });
      setMode("passive");
    });
    actions.appendChild(btn);
  }
  if (out && m.text) {
    const btn = document.createElement("button");
    btn.textContent = "✎ 复用编辑";
    btn.addEventListener("click", () => { $("#input").value = m.text; $("#input").focus(); autosize(); });
    actions.appendChild(btn);
  }
  div.querySelector(".msg-body").appendChild(actions);
  hydrateMedia(div);
  return div;
}

function appendMessage(m) {
  const area = $("#msgArea");
  const nearBottom = area.scrollHeight - area.scrollTop - area.clientHeight < 80;
  const isNewMember = m.dir !== "out" && m.user && m.user !== "bot" && m.nickname && !memberMap[m.user];
  currentMsgs.push(m);
  if (m.dir === "in" && m.user && m.user !== "bot" && m.nickname) {
    memberMap[m.user] = m.nickname;
  }
  if (isNewMember && document.activeElement !== $("#speakerFilter")) rebuildSpeakerOptions();
  if (!matchesFilter(m)) {
    updateFilterCount();
    return;
  }
  $("#msgList").querySelector(".filter-empty")?.remove();
  const day = fmtDay(m.ts);
  if (day !== lastRenderedDay) {
    const divider = document.createElement("div");
    divider.className = "day-divider";
    divider.textContent = day;
    $("#msgList").appendChild(divider);
    lastRenderedDay = day;
  }
  $("#msgList").appendChild(renderMsg(m));
  updateFilterCount();
  scrollBottomIfNear(nearBottom);
}

function scrollBottomIfNear(force) {
  const area = $("#msgArea");
  if (force) area.scrollTop = area.scrollHeight;
}

function systemLine(text, ok = false) {
  const div = document.createElement("div");
  div.className = "system-line" + (ok ? " ok" : "");
  div.textContent = text;
  $("#msgList").appendChild(div);
  scrollBottomIfNear(true);
}

/* -------------------------------------------------------------- 回复目标 */

async function refreshReplyTarget() {
  if (!current) return;
  const data = await api(`/reply_target?chat=${encodeURIComponent(current)}`);
  if (data.msg) setReplyTarget(data.msg);
  else setReplyTarget(null);
}

function setReplyTarget(target) {
  replyTarget = target;
  updateModeUI();
  if (target) {
    const who = target.nickname || shortId(target.user);
    $("#replyChipText").textContent = `${who}：${(target.text || "").slice(0, 60)}`;
  }
}

function setMode(mode) {
  document.querySelector(`input[name="mode"][value="${mode}"]`).checked = true;
  updateModeUI();
}

function currentMode() {
  return document.querySelector('input[name="mode"]:checked').value;
}

// 回复目标提示条仅在被动模式下有意义
function updateModeUI() {
  $("#replyChip").hidden = currentMode() === "active" || !replyTarget;
}

// 发送按钮状态由内容驱动：有会话且有文本/附件才可点
function updateSendBtn() {
  $("#sendBtn").disabled = !authenticated || sending || !current ||
    (!pendingFile && !$("#input").value.trim());
}

/* -------------------------------------------------------------- 发送 */

function fmtSize(n) {
  return n > 1048576 ? (n / 1048576).toFixed(1) + "MB" : Math.ceil(n / 1024) + "KB";
}

function setPendingFile(file) {
  if (pendingFileUrl) { URL.revokeObjectURL(pendingFileUrl); pendingFileUrl = null; }
  pendingFile = file;
  const chip = $("#attachChip");
  if (!file) { chip.hidden = true; updateSendBtn(); return; }
  const thumb = $("#attachChipThumb");
  if (file.type.startsWith("image/")) {
    pendingFileUrl = URL.createObjectURL(file);
    thumb.src = pendingFileUrl;
    thumb.hidden = false;
  } else {
    thumb.hidden = true;
  }
  $("#attachChipName").textContent = file.name;
  $("#attachChipSize").textContent = fmtSize(file.size);
  chip.hidden = false;
  updateSendBtn();
}

async function sendMedia() {
  if (!authenticated || !pendingFile || !current || sending) return;
  const active = currentMode() === "active";
  let replyMsgId = null;
  if (!active) {
    if (!replyTarget || !replyTarget.msg_id) {
      setStatus("暂无可被动回复的消息，请先等收到消息，或切换为主动发送", "err");
      return;
    }
    replyMsgId = replyTarget.msg_id;
  }
  checkDeadline();
  if (!sessionToken) return;
  const uploadEpoch = sessionEpoch;
  const fd = new FormData();
  fd.append("chat", current);
  fd.append("file", pendingFile);
  fd.append("caption", $("#input").value.trim());
  fd.append("reply_msg_id", replyMsgId || "");
  fd.append("active", active ? "true" : "false");
  sending = true;
  updateSendBtn();
  setStatus(`上传中（${fmtSize(pendingFile.size)}）…`);
  try {
    const resp = await fetch(API + "/send_media", {
      method: "POST",
      credentials: "omit",
      headers: { "X-Webchat-Token": sessionToken },
      body: fd,
    });
    if (uploadEpoch !== sessionEpoch) return;
    if (resp.status === 401) { showTokenOverlay("会话已过期，请重新登录"); return; }
    const data = await resp.json().catch(() => ({}));
    if (data.ok) {
      $("#input").value = "";
      autosize();
      setPendingFile(null);
      setStatus("已发送", "ok");
    } else {
      setStatus(data.error || "发送失败", "err");
      toast(`发送失败：${data.error || "未知错误"}`, "err");
    }
  } catch (err) {
    setStatus("网络错误：" + err.message, "err");
  } finally {
    sending = false;
    updateSendBtn();
  }
}

async function send() {
  if (pendingFile) return sendMedia();
  const input = $("#input");
  const text = input.value.trim();
  if (!authenticated || !text || !current || sending) return;
  const active = currentMode() === "active";
  let replyMsgId = null;
  if (!active) {
    if (!replyTarget || !replyTarget.msg_id) {
      setStatus("暂无可被动回复的消息，请先等收到消息，或切换为主动发送", "err");
      return;
    }
    replyMsgId = replyTarget.msg_id;
  }
  sending = true;
  updateSendBtn();
  try {
    const resp = await api("/send", {
      method: "POST",
      body: JSON.stringify({ chat: current, text, reply_msg_id: replyMsgId, active }),
    });
    if (resp.ok) {
      input.value = "";
      autosize();
      setStatus(ws ? "已发送" : "已发送（WebSocket 未连接，显示可能延迟）", "ok");
      if (!ws) toast("WebSocket 未连接，消息可能延迟显示", "err");
    } else {
      setStatus(resp.error || "发送失败", "err");
      toast(`发送失败：${resp.error || "未知错误"}`, "err");
    }
  } catch (err) {
    if (err.message !== "unauthorized" && err.message !== "forbidden" && !err.stale) {
      setStatus("网络错误：" + err.message, "err");
    }
  } finally {
    sending = false;
    updateSendBtn();
    input.focus();
  }
}

/* -------------------------------------------------------------- WebSocket */

function disconnectWS() {
  clearTimeout(wsRetryTimer);
  wsRetryTimer = null;
  if (ws) {
    ws.onclose = null;
    ws.onerror = null;
    try { ws.close(); } catch { /* 已关闭则忽略。 */ }
    ws = null;
  }
}

function connectWS() {
  if (!authenticated) return;
  // 子协议携带当前文档令牌，避免凭据出现在 URL 和访问日志中。
  checkDeadline();
  if (!sessionToken) return;
  disconnectWS();
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const connectionEpoch = sessionEpoch;
  const connectionToken = sessionToken;
  const connection = new WebSocket(`${proto}://${location.host}${WS_PATH}`, ["noti-gate", connectionToken]);
  ws = connection;
  connection.onopen = () => {
    if (!authenticated || ws !== connection) return;
    wsRetry = 0;
    setBotStatus(botOnline);
    if (current) reloadHistory().catch((err) => { if (!err.stale && connectionEpoch === sessionEpoch) setStatus("刷新历史失败：" + err.message, "err"); });
    fetchChats().catch((err) => { if (!err.stale && connectionEpoch === sessionEpoch) setStatus("刷新会话失败：" + err.message, "err"); });
  };
  connection.onmessage = (ev) => {
    if (!authenticated || ws !== connection) return;
    let record;
    try { record = JSON.parse(ev.data); } catch { return; }
    handleRecord(record);
  };
  connection.onclose = (event) => {
    if (!authenticated || ws !== connection) return;
    if (event.code === 4401) { showTokenOverlay("会话已过期，请重新登录"); return; }
    ws = null;
    setBotStatus(null);
    const delay = Math.min(1000 * 2 ** wsRetry, 15000);
    wsRetry += 1;
    wsRetryTimer = setTimeout(async () => {
      if (!authenticated || connectionEpoch !== sessionEpoch || connectionToken !== sessionToken) return;
      try {
        checkDeadline();
        if (!sessionToken) return;
        const response = await fetch(AUTH_API + "/session", { headers: { "X-Webchat-Token": connectionToken }, credentials: "omit", cache: "no-store" });
        if (connectionEpoch !== sessionEpoch || connectionToken !== sessionToken) return;
        if (response.status === 401) { showTokenOverlay("会话已过期，请重新登录"); return; }
      } catch { /* 网络恢复后继续按退避重连。 */ }
      if (connectionEpoch === sessionEpoch && connectionToken === sessionToken && authenticated) connectWS();
    }, delay);
  };
  connection.onerror = () => connection.close();
}

function handleRecord(record) {
  if (record.type === "hello" || record.type === "status") {
    botOnline = record.bots ? Object.values(record.bots).some(Boolean) : null;
    setBotStatus(botOnline);
    return;
  }
  if (record.type === "chat_name") {
    const c = chats.find((x) => x.chat === record.chat);
    if (c) c.name = record.name;
    renderChatList();
    if (record.chat === current) renderChatHead(chats.find((x) => x.chat === current));
    return;
  }
  if (record.type === "send_error") {
    if (record.chat === current) systemLine(`发送失败：${record.error}`);
    toast(`发送失败：${record.error || record.text || ""}`, "err");
    return;
  }
  if (!record.chat) return;  // 普通消息记录
  const isCurrent = record.chat === current;
  if (isCurrent) {
    appendMessage(record);
  } else {
    unread[record.chat] = (unread[record.chat] || 0) + 1;
    updateTitle();
  }
  // 更新侧栏预览与排序（新会话则整表刷新）
  const existing = chats.find((c) => c.chat === record.chat);
  if (existing) {
    existing.last_text = record.text || "";
    existing.last_ts = record.ts;
    existing.last_dir = record.dir;
    chats.sort((a, b) => (b.last_ts || 0) - (a.last_ts || 0));
    renderChatList();
  } else {
    fetchChats().catch((error) => { if (!error.stale && authenticated) setStatus("刷新会话失败：" + error.message, "err"); });
  }
}

function setBotStatus(online) {
  const dot = $("#botDot");
  const sub = $("#botSub");
  dot.className = "brand-dot" + (online ? " on" : online === false ? " off" : "");
  sub.textContent = online ? "机器人在线" : online === false ? "机器人离线" : "正在连接机器人…";
}

/* -------------------------------------------------------------- 登录会话 */

function showTokenOverlay(errText = "", clearStored = true) {
  sessionEpoch += 1;
  authenticated = false;
  if (clearStored) {
    sessionToken = ""; sessionDeadline = 0;
    clearTimeout(sessionTimer); sessionTimer = null;
    try { sessionStorage.removeItem(SESSION_STORAGE_KEY); } catch { /* 浏览器可禁用存储。 */ }
  }
  for (const url of mediaUrls) URL.revokeObjectURL(url);
  mediaUrls.clear(); mediaCache.clear();
  disconnectWS();
  chats = []; current = null; currentMsgs = []; profiles = {}; unread = {}; memberMap = {};
  replyTarget = null; hasMore = false; oldestSeq = null;
  resetMessageFilter();
  setPendingFile(null);
  $("#chatList").replaceChildren();
  $("#msgList").replaceChildren();
  $("#input").value = "";
  $("#toasts").replaceChildren();
  closeMentionPopup();
  setStatus("");
  setBotStatus(null);
  $("#loadMoreWrap").hidden = true;
  $("#logout").disabled = true;
  $("#tokenOverlay").hidden = false;
  $("#tokenErr").textContent = errText;
  $("#tokenInput").disabled = false;
  $("#tokenSave").hidden = false;
  $("#tokenSave").disabled = false;
  $("#tokenSave").textContent = "登 录";
  $("#tokenInput").value = "";
  $("#sessionRetry").hidden = clearStored;
  renderChatHead(); updateModeUI(); updateTitle();
  $("#tokenInput").focus();
}

async function tryLogin(code, attempt) {
  const ownEpoch = sessionEpoch;
  const resp = await fetch(AUTH_API + "/login", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code }),
    signal: attempt.controller.signal,
  });
  const data = await resp.json().catch(() => ({}));
  if (ownEpoch !== sessionEpoch || !attempt.current()) return false;
  if (resp.ok && data.ok) {
    rememberSession(data);
    authenticated = true;
    return true;
  }
  if (attempt.manual) $("#tokenErr").textContent = data.error || data.detail || "登录失败";
  return false;
}

function logout() {
  const oldToken = sessionToken;
  showTokenOverlay("已退出登录");
  authChannel?.postMessage({ type: "logout" });
  // End local authentication immediately, even when the gateway cannot be reached.
  void fetch(AUTH_API + "/logout", {
    method: "POST", headers: { "X-Webchat-Token": oldToken }, credentials: "same-origin",
  }).catch(() => {});
}

/* -------------------------------------------------------------- 输入框 */

function autosize() {
  const input = $("#input");
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 160) + "px";
}

/* -------------------------------------------------------------- 启动 */

function bindEvents() {
  $("#search").addEventListener("input", renderChatList);
  $("#speakerFilter").addEventListener("change", applyFilterChange);
  $("#timeFrom").addEventListener("change", applyFilterChange);
  $("#timeTo").addEventListener("change", applyFilterChange);
  $("#filterClear").addEventListener("click", () => {
    resetMessageFilter();
    renderMessages(false);
  });
  // 移动端返回按钮：回到会话列表
  $("#backBtn").addEventListener("click", () => {
    closeMentionPopup();
    document.body.classList.remove("in-chat");
  });
  // 滚动到顶部自动加载更早的历史
  $("#msgArea").addEventListener("scroll", () => {
    const area = $("#msgArea");
    if (area.scrollTop < 80 && hasMore && !loadingHistory && current) loadMore();
  });
  $("#sendBtn").addEventListener("click", send);
  $("#input").addEventListener("input", () => {
    autosize();
    updateSendBtn();
    // @提及：官方接口 <at:openid> 个人提及实测未生效，先下线
    // const pos = e.target.selectionStart;
    // if (pos > 0 && e.target.value[pos - 1] === "@") openMentionPopup();
  });
  // Ctrl+Enter / Cmd+Enter 发送，Enter 换行
  $("#input").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
      e.preventDefault();
      send();
    }
    if (e.key === "Escape") closeMentionPopup();
  });
  // $("#atBtn").addEventListener("click", () => {
  //   if ($("#mentionPopup").hidden) openMentionPopup();
  //   else closeMentionPopup();
  // });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#mentionPopup") &&
        e.target !== $("#input")) closeMentionPopup();
  });
  document.querySelectorAll('input[name="mode"]').forEach((r) =>
    r.addEventListener("change", updateModeUI));
  $("#attachBtn").addEventListener("click", () => $("#fileInput").click());
  $("#fileInput").addEventListener("change", (e) => {
    const file = e.target.files[0];
    if (file) setPendingFile(file);
    e.target.value = "";
  });
  $("#attachClear").addEventListener("click", () => setPendingFile(null));
  $("#loadMoreBtn").addEventListener("click", loadMore);
  $("#replyClear").addEventListener("click", () => setReplyTarget(null));
  $("#renameBtn").addEventListener("click", () => {
    if (!current) return;
    const input = prompt("重命名会话（留空恢复默认）：", aliases[current] || "");
    if (input === null) return;
    if (input.trim()) aliases[current] = input.trim();
    else delete aliases[current];
    saveAliases();
    renderChatList();
    renderChatHead(chats.find((c) => c.chat === current));
  });
  $("#resetToken").addEventListener("click", (e) => { e.preventDefault(); if (authenticated) logout(); });
  $("#logout").addEventListener("click", logout);
  $("#sessionRetry").addEventListener("click", checkSession);
  let autoLoginAttempt = "";
  let autoLoginEpoch = -1;
  let loginAttempt = null;
  function resetLoginButton() {
    $("#tokenSave").disabled = false; $("#tokenSave").textContent = "登 录";
  }
  async function submitToken(silent = false) {
    const value = $("#tokenInput").value.trim();
    if (!/^\d{6}$/.test(value)) {
      if (!silent) $("#tokenErr").textContent = "请输入 6 位数字动态码";
      return;
    }
    if (loginAttempt?.code === value && loginAttempt.epoch === sessionEpoch) {
      if (!silent) {
        loginAttempt.manual = true;
        $("#tokenSave").disabled = true; $("#tokenSave").textContent = "正在验证…";
        $("#tokenErr").textContent = "";
      }
      return;
    }
    loginAttempt?.controller.abort();
    const attempt = { code: value, manual: !silent, epoch: sessionEpoch, controller: new AbortController() };
    attempt.current = () => loginAttempt === attempt && attempt.epoch === sessionEpoch && $("#tokenInput").value.trim() === value;
    loginAttempt = attempt;
    if (attempt.manual) {
      $("#tokenSave").disabled = true; $("#tokenSave").textContent = "正在验证…";
      $("#tokenErr").textContent = "";
    }
    try {
      if (await tryLogin(value, attempt)) {
        $("#tokenOverlay").hidden = true;
        $("#tokenInput").value = "";
        await enterPanel();
      }
    } catch {
      if (attempt.current() && attempt.manual) $("#tokenErr").textContent = "无法连接网关，请检查网络后重试";
    } finally {
      if (loginAttempt === attempt) { loginAttempt = null; resetLoginButton(); }
    }
  }
  function onCodeInput() {
    const value = $("#tokenInput").value.trim();
    if (loginAttempt && loginAttempt.code !== value) {
      loginAttempt.controller.abort(); loginAttempt = null; resetLoginButton();
    }
    if (!/^\d{6}$/.test(value)) { autoLoginAttempt = ""; return; }
    if (value === autoLoginAttempt && autoLoginEpoch === sessionEpoch) return;
    autoLoginAttempt = value;
    autoLoginEpoch = sessionEpoch;
    void submitToken(true);
  }
  $("#tokenInput").addEventListener("input", onCodeInput);
  $("#tokenInput").addEventListener("change", onCodeInput);
  $("#tokenSave").addEventListener("click", () => { void submitToken(false); });
  $("#tokenInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); void submitToken(false); }
  });
  updateSendBtn();
  updateModeUI();
}

async function checkSession() {
  if (!sessionToken && !restoreSession()) {
    showTokenOverlay("请输入动态码；主页面与子页面在本标签页共用验证状态，刷新不会重新验证，单次最长 3 小时");
    return;
  }
  checkDeadline();
  if (!sessionToken) return;
  const probeToken = sessionToken;
  const probeEpoch = ++sessionEpoch;
  authenticated = false;
  disconnectWS();
  $("#tokenOverlay").hidden = false;
  $("#tokenInput").disabled = true;
  $("#tokenSave").hidden = true;
  $("#sessionRetry").hidden = true;
  $("#tokenErr").textContent = "正在检查本标签页登录状态…";
  try {
    const response = await fetch(AUTH_API + "/session", {
      headers: { "X-Webchat-Token": probeToken }, credentials: "omit", cache: "no-store",
    });
    if (probeEpoch !== sessionEpoch || probeToken !== sessionToken) return;
    if (response.status === 401) { showTokenOverlay("登录已过期，请重新输入动态码"); return; }
    if (!response.ok) throw new Error("无法确认登录状态");
    authenticated = true;
    $("#tokenOverlay").hidden = true;
    $("#tokenInput").disabled = false;
    $("#tokenSave").hidden = false;
    armSessionTimer();
    await enterPanel();
  } catch {
    if (probeEpoch !== sessionEpoch || probeToken !== sessionToken) return;
    showTokenOverlay("无法连接网关确认登录状态；本标签页会话已保留，请检查网络后重试", false);
  }
}

async function boot() {
  window.addEventListener("pagehide", () => {
    showTokenOverlay("正在检查本标签页登录状态…", false);
    sessionToken = ""; sessionDeadline = 0;
    clearTimeout(sessionTimer); sessionTimer = null;
    $("#tokenInput").disabled = true;
    $("#tokenSave").hidden = true;
  });
  window.addEventListener("pageshow", (event) => { if (event.persisted) void checkSession(); });
  document.addEventListener("visibilitychange", checkDeadline);
  window.addEventListener("focus", checkDeadline);
  bindEvents();
  await checkSession();
}

// 面板入口：桌面端自动打开最近会话；移动端停留在会话列表
async function enterPanel() {
  const entryEpoch = sessionEpoch;
  const entryToken = sessionToken;
  $("#logout").disabled = false;
  wsRetry = 0;
  updateSendBtn();
  try {
    await fetchChats();
    if (entryEpoch !== sessionEpoch || entryToken !== sessionToken || !authenticated) return;
    connectWS();
    // 预热好友官方资料（服务端 6h 缓存 + 在飞去重；首轮冷缓存由后台温场）
    for (const c of chats.filter((c) => c.type === "friend").slice(0, 30)) {
      if (!profiles[c.chat.slice(7)]) warmProfile(c.chat.slice(7));
    }
    const desktop = !window.matchMedia("(max-width: 720px)").matches;
    if (chats.length && desktop) await openChat(chats[0].chat);
  } catch (err) {
    if (err.stale || entryEpoch !== sessionEpoch || entryToken !== sessionToken) return;
    if (err.message === "unauthorized" || err.message === "forbidden") showTokenOverlay();
    else setStatus("加载会话列表失败：" + err.message, "err");
  }
}

boot();
