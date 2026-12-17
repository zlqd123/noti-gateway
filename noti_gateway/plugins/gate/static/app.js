/* NotiGateway: session credentials persist only in this tab's sessionStorage. */
"use strict";
(() => {
  const $ = (selector) => document.querySelector(selector);
  const API = "/gate/api";
  const SESSION_STORAGE_KEY = "noti_gate_session_v1";
  const route = location.pathname.replace(/\/+$/, "");
  const page = route.endsWith("/reminders") ? "reminders" : route.endsWith("/ai") ? "ai" : route.endsWith("/keys") ? "keys" : "overview";
  let authenticated = false;
  let sessionToken = "";
  let sessionDeadline = 0;
  let sessionTimer = null;
  function armSessionTimer() {
    clearTimeout(sessionTimer);
    sessionTimer = setTimeout(() => showLogin("验证已满 3 小时，请重新输入动态码。"), Math.max(0, sessionDeadline - Date.now()));
  }
  function tokenDeadline(token, expiresIn) {
    const issued = Number(String(token).split(".", 1)[0]);
    if (!Number.isSafeInteger(issued) || issued <= 0) throw new Error("会话令牌格式无效。");
    return Math.min(Date.now() + Math.min(Number(expiresIn), 10800) * 1000, issued * 1000 + 10800000);
  }
  function rememberSession(data) {
    if (!data.token || !(Number(data.expires_in) > 0)) throw new Error("登录响应不完整，请重试。");
    sessionToken = data.token;
    sessionDeadline = tokenDeadline(sessionToken, data.expires_in);
    if (Date.now() >= sessionDeadline) throw new Error("会话令牌已过期，请重新验证。");
    try { sessionStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify({ version: 1, token: sessionToken, expiresAt: sessionDeadline })); } catch { /* Storage may be disabled; current document remains protected in memory. */ }
    armSessionTimer();
  }
  function restoreSession() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(SESSION_STORAGE_KEY) || "null");
      if (!saved || saved.version !== 1 || typeof saved.token !== "string") return false;
      sessionToken = saved.token;
      sessionDeadline = tokenDeadline(sessionToken, 10800);
      if (Number.isFinite(saved.expiresAt)) sessionDeadline = Math.min(sessionDeadline, saved.expiresAt);
      if (Date.now() >= sessionDeadline) { sessionStorage.removeItem(SESSION_STORAGE_KEY); sessionToken = ""; sessionDeadline = 0; return false; }
      armSessionTimer();
      return true;
    } catch {
      try { sessionStorage.removeItem(SESSION_STORAGE_KEY); } catch { /* Storage may be disabled. */ }
      sessionToken = ""; sessionDeadline = 0;
      return false;
    }
  }
  function checkDeadline() {
    if (sessionToken && Date.now() >= sessionDeadline) showLogin("登录已过期，请重新输入动态码。");
  }
  let epoch = 0;
  let reminderRequest = 0;
  let remindersAvailable = null;
  let authChannel = null;
  try {
    authChannel = new BroadcastChannel("noti-gate-auth");
    authChannel.onmessage = (event) => { if (event.data?.type === "logout") showLogin("已在另一个页面退出登录。"); };
  } catch { /* 每个请求仍由服务端验证内存令牌。 */ }
  let sessions = [];
  let selected = null;
  let config = null;
  let detail = null;
  let aiLoading = false;
  let aiSending = false;
  let aiMutating = false;
  let configSaving = false;
  let configLoading = false;
  let configRequest = 0;
  let providerCatalog = null;
  let providersLoading = false;
  let providerSaving = false;
  let modelSaving = false;
  let providerRequest = 0;
  let editingProvider = null;
  let settingsTab = "general";
  let detailRequest = 0;
  let streamEpoch = 0;
  let activeTurn = null;
  let turnSerial = 0;
  let roundThinking = false;
  let roundSearch = false;
  // 聊天记录的发言人 / 时间段筛选（切换会话时重置）
  let aiSpeakerFilter = "";
  let aiTimeFrom = null;
  let aiTimeTo = null;
  const unsavedTurns = new Map();
  const sessionDrafts = new Map();
  const overrideFields = {
    temperature: "#overrideTemperature", top_p: "#overrideTopP",
    max_tokens: "#overrideMaxTokens", history_turns: "#overrideHistory", search: "#overrideSearch", system: "#overrideSystem",
  };
  const configFields = {
    system: "#configSystem",
    temperature: "#configTemperature", top_p: "#configTopP", max_tokens: "#configMaxTokens",
    history_turns: "#configHistory", timeout: "#configTimeout",
  };
  const stateNames = { active: "进行中", done: "已完成", cancelled: "已取消", missed: "已错过" };
  // Remove credentials left by older builds; keep the shared tab session only in sessionStorage.
  for (const storageName of ["localStorage", "sessionStorage"]) {
    try { window[storageName].removeItem("webchat_session"); } catch { /* Storage can be blocked. */ }
  }

  function textNode(tag, text, className = "") {
    const node = document.createElement(tag);
    node.textContent = text == null ? "" : String(text);
    if (className) node.className = className;
    return node;
  }
  function feedback(selector, message = "", kind = "") {
    const element = $(selector);
    element.textContent = message;
    element.classList.remove("success", "error");
    element.classList.add("feedback");
    if (kind) element.classList.add(kind);
    if (selector === "#aiSessionStatus") {
      const mirror = $("#aiSessionSettingsStatus");
      if (mirror) { mirror.textContent = message; mirror.className = "feedback" + (kind ? " " + kind : ""); }
    }
  }
  function safeMessage(error, extraSecrets = []) {
    if (error?.status === 401 || error?.stale) return "";
    let message = error?.message || "请求失败，请稍后重试。";
    for (const value of extraSecrets) { if (value) message = String(message).split(value).join("[已隐藏]"); }
    for (const selector of ["#providerApiKey", "#providerApiBase"]) {
      const value = $(selector)?.value;
      if (value) message = String(message).split(value).join("[已隐藏]");
    }
    return String(message).slice(0, 600);
  }
  function notify(message, error = false) {
    const node = textNode("div", message, "toast" + (error ? " error" : ""));
    $("#toasts").appendChild(node);
    setTimeout(() => node.remove(), 6000);
  }
  function empty(container, title, description = "") {
    container.replaceChildren();
    const node = textNode("div", "", "empty-state");
    node.appendChild(textNode("strong", title));
    if (description) node.appendChild(textNode("p", description));
    container.appendChild(node);
  }
  function serverMessage(data, fallback) {
    const message = data?.error || data?.detail;
    if (typeof message === "string") return message;
    if (Array.isArray(message)) return message.map((entry) => entry?.msg || "参数不正确").join("；");
    return fallback;
  }
  async function request(path, options = {}, protect = true) {
    checkDeadline();
    if (protect && !sessionToken) throw Object.assign(new Error("请重新输入动态码。"), { status: 401 });
    const ownEpoch = epoch;
    const headers = { Accept: "application/json" };
    if (sessionToken) headers["X-Webchat-Token"] = sessionToken;
    const opts = { ...options, credentials: protect ? "omit" : "same-origin", cache: "no-store", headers: { ...headers, ...(options.headers || {}) } };
    if (Object.prototype.hasOwnProperty.call(options, "body")) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(options.body);
    }
    let response;
    try { response = await fetch(API + path, opts); }
    catch { throw new Error("无法连接网关，请检查网络后重试。"); }
    if (protect && ownEpoch !== epoch) throw Object.assign(new Error("请求已失效"), { stale: true });
    if (response.status === 401 && protect) {
      showLogin("登录已过期，请重新输入动态码。");
      throw Object.assign(new Error("登录已过期"), { status: 401 });
    }
    const data = await response.json().catch(() => null);
    if (protect && ownEpoch !== epoch) throw Object.assign(new Error("请求已失效"), { stale: true });
    if (!response.ok || data?.ok === false) {
      throw Object.assign(new Error(serverMessage(data, `请求失败（${response.status}），请重试。`)), { status: response.status });
    }
    if (!data || typeof data !== "object") throw new Error("网关响应格式不正确，请刷新重试。");
    return data;
  }
  async function confirmAction(title, message, acceptText = "确认") {
    const dialog = $("#confirmDialog");
    if (dialog.open) return false;
    $("#confirmTitle").textContent = title;
    $("#confirmText").textContent = message;
    $("#confirmAccept").textContent = acceptText;
    dialog.returnValue = "cancel";
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
      dialog.showModal();
    });
  }
  function clearPrivateData() {
    cancelAIStream("离开会话", true);
    unsavedTurns.clear(); sessionDrafts.clear();
    roundThinking = false; roundSearch = false;
    sessions = []; selected = null; config = null; detail = null;
    providerCatalog = null; providersLoading = false; providerSaving = false; modelSaving = false; configSaving = false; configLoading = false;
    configRequest += 1;
    providerRequest += 1; closeProviderEditor(); closeModelPicker();
    $("#aiProviderList").replaceChildren(); $("#aiDefaultModel").replaceChildren(new Option("请选择模型", ""));
    remindersAvailable = null;
    $("#reminderForm").reset();
    $("#reminderCreate").disabled = true;
    $("#reminderAvailability").hidden = true;
    $("#aiSessionName").value = "";
    $("#aiPreset").replaceChildren(new Option("全局默认", ""));
    $("#aiEffective").textContent = "";
    $("#runtimeStats").replaceChildren();
    for (const selector of Object.values(overrideFields)) $(selector).value = "";
    aiLoading = false; aiSending = false; aiMutating = false;
    detailRequest += 1; reminderRequest += 1;
    $("#reminderList").replaceChildren();
    $("#aiSessions").replaceChildren();
    $("#aiHistory").replaceChildren();
    $("#aiSessionPanel").hidden = true;
    $("#aiNoSession").hidden = false;
    $("#aiMessage").value = "";
    $("#aiConfigForm").reset();
    $("#aiConfigFields").disabled = true;
    $("#aiSearchFields").disabled = true;
    $("#toasts").replaceChildren();
    if ($("#confirmDialog").open) $("#confirmDialog").close("cancel");
    if ($("#aiSettingsDialog").open) $("#aiSettingsDialog").close();
    $("#aiChatTitle").textContent = "新的对话";
    $("#aiChatModel").textContent = "";
    setSidebar(false);
    updateAIControls();
  }
  function showLogin(message = "") {
    epoch += 1;
    authenticated = false;
    sessionToken = ""; sessionDeadline = 0;
    clearTimeout(sessionTimer); sessionTimer = null;
    try { sessionStorage.removeItem(SESSION_STORAGE_KEY); } catch { /* Storage may be disabled. */ }
    clearPrivateData();
    $("#main").hidden = true;
    $("#logout").hidden = true;
    $("#sessionLoading").hidden = true;
    $("#sessionError").hidden = true;
    $("#loginPanel").hidden = false;
    $("#loginCode").value = "";
    feedback("#loginError", message, message ? "error" : "");
    $("#loginCode").focus();
  }
  async function enterWorkspace() {
    authenticated = true;
    $("#loginPanel").hidden = true;
    $("#sessionLoading").hidden = true;
    $("#sessionError").hidden = true;
    $("#logout").hidden = false;
    $("#main").hidden = false;
    document.querySelectorAll("[data-view]").forEach((section) => { section.hidden = section.dataset.view !== page; });
    if (page === "reminders") await Promise.all([loadReminders(), loadReminderAvailability()]);
    else if (page === "ai") await loadAI();
    else if (page === "keys") await enterKeys();
    else await loadOverview();
  }
  async function checkSession() {
    if (!sessionToken && !restoreSession()) {
      showLogin("请输入动态码；主页面与子页面在本标签页共用验证状态，刷新不会重新验证，单次最长 3 小时。");
      return;
    }
    checkDeadline();
    if (!sessionToken) return;
    const probeToken = sessionToken;
    const probeEpoch = ++epoch;
    authenticated = false;
    $("#main").hidden = true;
    $("#logout").hidden = true;
    $("#loginPanel").hidden = true;
    $("#sessionError").hidden = true;
    $("#sessionLoading").hidden = false;
    try {
      await request("/session");
      if (probeEpoch !== epoch || probeToken !== sessionToken) return;
      await enterWorkspace();
    } catch (error) {
      if (probeEpoch !== epoch || probeToken !== sessionToken || error?.status === 401 || error?.stale) return;
      $("#sessionLoading").hidden = true;
      $("#sessionError").hidden = false;
      $("#sessionErrorText").textContent = "无法连接网关确认登录状态；本标签页会话已保留，请检查网络后重试。";
    }
  }

  async function loadOverview() {
    const button = $("#overviewRefresh");
    button.disabled = true;
    $("#overviewStats").setAttribute("aria-busy", "true");
    feedback("#overviewStatus", "正在获取状态…");
    try {
      const data = await request("/overview");
      $("#healthValue").textContent = data.health?.ok ? "运行正常" : "状态异常";
      $("#healthDetail").textContent = data.health?.ok ? "网关可以响应请求" : "请检查服务运行状态";
      const qq = data.health?.qqws;
      const online = typeof qq === "object" && qq !== null ? Object.values(qq).some(Boolean) : qq;
      $("#qqValue").textContent = online === true ? "已连接" : online === false ? "未连接" : "未知";
      $("#reminderValue").textContent = data.reminders?.active ?? "—";
      $("#aiValue").textContent = data.ai?.enabled ? (data.ai?.configured ? "可用" : "待配置") : "已停用";
      $("#aiModel").textContent = data.ai?.model || "未配置模型";
      const runtime = $("#runtimeStats");
      runtime.replaceChildren();
      const labels = { pending: "待处理", queued: "排队中", size: "队列长度", total: "总数", active: "活跃", enabled: "启用", sources: "来源", source: "来源", dispatch: "分发", stats: "统计", registered: "已注册", in_flight: "处理中", count: "数量", sent: "已发送", failed: "失败", connected: "已连接" };
      function appendMetrics(prefix, values, depth = 0) {
        if (!values || typeof values !== "object" || depth > 3) return;
        for (const [key, value] of Object.entries(values)) {
          const label = `${prefix} · ${labels[key] || key}`;
          if (typeof value === "object" && value !== null) { appendMetrics(label, value, depth + 1); continue; }
          if (!["number", "boolean"].includes(typeof value)) continue;
          const node = document.createElement("div");
          node.append(textNode("dt", label), textNode("dd", typeof value === "boolean" ? (value ? "是" : "否") : value));
          runtime.appendChild(node);
        }
      }
      appendMetrics("队列", data.queue);
      appendMetrics("代理", data.agents);
      if (!runtime.childElementCount) runtime.appendChild(textNode("div", "暂无额外运行统计", "muted small"));
      feedback("#overviewStatus", "状态已更新");
    } catch (error) { feedback("#overviewStatus", safeMessage(error), "error"); }
    finally { button.disabled = false; $("#overviewStats").setAttribute("aria-busy", "false"); }
  }

  function shanghaiTime(value) {
    if (value == null || value === "") return "—";
    const numeric = typeof value === "number" || /^\d+(\.\d+)?$/.test(String(value));
    const date = numeric ? new Date(Number(value) * (Number(value) < 1e12 ? 1000 : 1)) : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(date);
  }
  async function loadReminderAvailability() {
    $("#reminderCreate").disabled = true;
    const notice = $("#reminderAvailability");
    try {
      const data = await request("/overview");
      remindersAvailable = data.features?.reminders !== false;
      notice.hidden = remindersAvailable;
      notice.textContent = remindersAvailable ? "" : "提醒功能当前已停用。可以查看历史与取消计划，暂时无法创建新提醒。";
      $("#reminderCreate").disabled = !remindersAvailable;
    } catch (error) {
      remindersAvailable = null;
      if (!authenticated) return;
      notice.hidden = false;
      notice.textContent = `无法确认提醒功能状态：${safeMessage(error)} 请点击列表的刷新按钮重试。`;
    }
  }
  async function loadReminders() {
    const version = ++reminderRequest;
    $("#remindersRefresh").disabled = true;
    $("#reminderList").setAttribute("aria-busy", "true");
    feedback("#reminderListStatus", "正在加载提醒…");
    try {
      const data = await request(`/reminders?state=${encodeURIComponent($("#reminderFilter").value)}&limit=100`);
      if (version !== reminderRequest) return;
      const items = Array.isArray(data.items) ? data.items : [];
      $("#reminderCount").textContent = `显示 ${items.length} 条`;
      renderReminders(items);
      feedback("#reminderListStatus");
    } catch (error) {
      if (version !== reminderRequest) return;
      $("#reminderList").replaceChildren();
      $("#reminderCount").textContent = "";
      feedback("#reminderListStatus", safeMessage(error), "error");
    } finally {
      if (version === reminderRequest) { $("#remindersRefresh").disabled = false; $("#reminderList").setAttribute("aria-busy", "false"); }
    }
  }
  function renderReminders(items) {
    const list = $("#reminderList");
    list.replaceChildren();
    if (!items.length) { empty(list, "此状态下暂无提醒", "可以创建新提醒，或切换状态查看历史。"); return; }
    for (const item of items) {
      const article = textNode("article", "", "reminder-item");
      const top = textNode("div", "", "reminder-top");
      const state = Object.prototype.hasOwnProperty.call(stateNames, item.state) ? item.state : "unknown";
      top.append(textNode("h3", item.title || "未命名提醒"), textNode("span", stateNames[state] || "未知状态", "badge " + state));
      article.appendChild(top);
      if (item.body) article.appendChild(textNode("p", item.body, "reminder-body"));
      article.appendChild(textNode("p", `规则：${item.human || item.rec || "单次提醒"}`, "reminder-meta"));
      article.appendChild(textNode("p", `${state === "active" ? "下次执行" : "执行时间"}：${item.next_human || shanghaiTime(item.next_at)}（北京时间）`, "reminder-meta"));
      const bottom = textNode("div", "", "reminder-bottom");
      bottom.appendChild(textNode("span", `编号 ${item.id}`, "small muted"));
      if (state === "active") {
        const cancel = textNode("button", "取消提醒", "danger compact");
        cancel.type = "button";
        cancel.dataset.reminderCancel = String(item.id);
        cancel.addEventListener("click", async () => {
          if (!await confirmAction("取消提醒", `确定取消“${item.title || "未命名提醒"}”？\n取消后不会再按此计划发送。`, "取消提醒")) return;
          cancel.disabled = true;
          try { await request(`/reminders/${encodeURIComponent(item.id)}`, { method: "DELETE" }); notify("提醒已取消"); await loadReminders(); }
          catch (error) { const message = safeMessage(error); if (message) notify(message, true); }
          finally { cancel.disabled = false; }
        });
        bottom.appendChild(cancel);
      }
      article.appendChild(bottom);
      list.appendChild(article);
    }
  }

  function aiUnavailableReason() {
    if (configLoading) return "正在读取配置，请稍候…";
    if (!config) return "配置尚未成功读取；请点击重新读取。";
    if (!config.enabled) return "AI 当前已停用。仍可管理会话、预设和配置；启用并保存后才能发送。";
    if (modelSaving) return "正在保存模型选择…";
    if (providersLoading || !providerCatalog) return "模型目录尚未读取，请在设置中刷新模型列表。";
    if (selected && detail) {
      if (!currentModelChoice().valid) return "当前供应商或模型已不可用，请选择模型；不会自动切换其他连接。";
      if (detail.effective?.configured !== true) return "当前模型连接尚未配置完成，请在模型设置中编辑该供应商。";
    }
    return "";
  }
  function updateAIControls() {
    const saving = configSaving || configLoading || providerSaving || modelSaving || providersLoading;
    const busy = aiSending || aiMutating || aiLoading || modelSaving;
    const reason = aiUnavailableReason();
    $("#aiReadiness").textContent = reason || "AI 已就绪。点击发送才会请求模型；保存设置不会请求模型。";
    $("#aiReadiness").className = "notice" + (reason ? "" : " success");
    $("#aiQQStatus").textContent = config?.qq_integration_available === false ? "仅网页端生效；QQ 端需重启或载入插件。" : config?.qq_integration_available === true ? (config.qq_enabled ? "QQ 端 AI 已启用，沿用现有准入名单；本页回答保留在网页。" : "QQ 端 AI 已停用；开启并保存可同步生效，沿用现有准入名单。") : "QQ 端集成状态尚未提供；本页会话与 QQ 会话独立。";
    // Generating a reply must not lock the next draft.
    $("#aiMessage").disabled = !authenticated || !selected || aiLoading || !detail;
    $("#aiSend").disabled = !authenticated || !!reason || !selected || !detail || busy || saving || !$("#aiMessage").value.trim();
    $("#aiSend").textContent = "↑";
    $("#aiSend").hidden = aiSending;
    $("#aiStop").hidden = !aiSending;
    $("#aiStop").disabled = !aiSending;
    $("#aiSendHint").textContent = aiSending ? "正在生成 · 可输入下一条草稿，或停止本轮" : reason || "Enter 发送 · Shift + Enter 换行 · 内容由 AI 生成";
    for (const [selector, value] of [["#aiThinking", roundThinking], ["#aiSearch", roundSearch]]) {
      $(selector).setAttribute("aria-pressed", String(value));
      $(selector).disabled = busy || !detail || saving;
    }
    $("#aiSettingsSession").hidden = !selected || !detail;
    $("#aiSessionEmpty").hidden = !!selected && !!detail;
    for (const id of ["#aiRename", "#aiClear", "#aiDelete", "#aiPresetSave", "#aiPreset", "#aiSessionName", "#aiOverrideSave", "#aiOverrideReset"]) $(id).disabled = busy || saving || !selected;
    $("#aiNewSubmit").disabled = busy || saving;
    $("#aiSessionsRefresh").disabled = busy || saving;
    $("#aiConfigSave").disabled = saving || aiSending || !config;
    $("#aiConfigRefresh").disabled = saving || aiSending;
    $("#aiConfigFields").disabled = saving || aiSending || !config;
    $("#aiSearchFields").disabled = saving || aiSending || !config;
    document.querySelectorAll(".session-button").forEach((button) => { button.disabled = aiMutating || aiLoading || saving; });
    document.querySelectorAll(".ai-retry").forEach((button) => { button.disabled = busy || !!reason || saving; });
    $("#aiModelPickerToggle").disabled = !authenticated || !selected || !detail || busy || saving || !providerCatalog;
    $("#aiProvidersRefresh").disabled = busy || saving || providersLoading || configLoading;
    $("#aiProviderAdd").disabled = busy || saving || !providerCatalog?.writable;
    $("#aiDefaultModel").disabled = busy || saving || !providerCatalog?.writable;
    $("#aiDefaultSave").disabled = busy || saving || !providerCatalog?.writable || !$("#aiDefaultModel").value;
    document.querySelectorAll("[data-provider-action], #aiProviderEditor input, #aiProviderEditor textarea, #aiProviderEditor button").forEach((element) => { element.disabled = busy || saving || !providerCatalog?.writable; });
    if ($("#providerApiKey") && $("#providerClearKey").checked) $("#providerApiKey").disabled = true;
    renderModelLabel();
    for (const [key, selector] of Object.entries(overrideFields)) {
      const check = document.querySelector(`[data-override="${key}"]`);
      check.disabled = busy || saving || !selected;
      $(selector).disabled = busy || saving || !selected || !check.checked;
    }
  }
  function renderSessions() {
    const list = $("#aiSessions");
    list.replaceChildren();
    if (!sessions.length) { empty(list, "暂无会话", "为不同主题创建独立会话。"); updateAIControls(); return; }
    for (const session of sessions) {
      const button = textNode("button", "", "session-button");
      button.type = "button";
      button.dataset.sessionId = String(session.id);
      button.setAttribute("aria-current", String(session.id) === String(selected));
      button.appendChild(textNode("strong", session.name || "未命名会话"));
      const count = Number(session.message_count);
      button.appendChild(textNode("span", `${session.preset || "全局默认"}${Number.isFinite(count) ? ` · ${count} 条消息` : ""}`));
      button.addEventListener("click", () => openSession(session.id));
      list.appendChild(button);
    }
    updateAIControls();
  }
  async function refreshSessions(preferred = selected) {
    feedback("#aiSessionsStatus", "正在加载会话…");
    try {
      const data = await request("/ai/sessions");
      sessions = Array.isArray(data.items) ? data.items : [];
      renderSessions();
      feedback("#aiSessionsStatus");
      const match = sessions.find((item) => String(item.id) === String(preferred ?? data.current_id));
      const next = match || sessions[0];
      if (next) await openSession(next.id);
      else { selected = null; detail = null; $("#aiChatTitle").textContent = "新的对话"; $("#aiChatModel").textContent = ""; $("#aiSessionPanel").hidden = true; $("#aiNoSession").hidden = false; updateAIControls(); }
    } catch (error) { feedback("#aiSessionsStatus", safeMessage(error), "error"); }
  }
  function fillPresets(value = "") {
    const select = $("#aiPreset");
    select.replaceChildren(new Option("全局默认", ""));
    for (const [name, preset] of Object.entries(config?.presets || {})) {
      select.appendChild(new Option(name, name));
    }
    if (value && !Array.from(select.options).some((option) => option.value === value)) select.appendChild(new Option(value + "（当前预设）", value));
    select.value = value || "";
    showPresetDescription();
  }
  function showPresetDescription() {
    const preset = config?.presets?.[$("#aiPreset").value];
    $("#aiPresetDescription").textContent = preset?.desc || ($("#aiPreset").value ? "自定义角色预设" : "继承全局角色设定。切换预设保留聊天历史，会话覆盖参数优先。");
  }
  function fillOverrides(item, effective) {
    const overrides = item.overrides || {};
    for (const [key, selector] of Object.entries(overrideFields)) {
      const check = document.querySelector(`[data-override="${key}"]`);
      check.checked = Object.prototype.hasOwnProperty.call(overrides, key);
      const value = check.checked ? overrides[key] : effective[key];
      $(selector).value = value == null ? "" : String(value);
    }
  }
  function safeLink(value) {
    try {
      const url = new URL(String(value));
      if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) return null;
      return url.href;
    } catch { return null; }
  }
  function appendInline(parent, source, depth = 0) {
    // Never parse provider output as HTML. Every Markdown token becomes a DOM node.
    const text = String(source);
    if (depth > 4) { parent.append(document.createTextNode(text)); return; }
    const tokens = /(`+)([^`\n]+)\1|\[([^\]\n]+)\]\(([^\s)]+)\)|\*\*([^*\n]+)\*\*|~~([^~\n]+)~~|\*([^*\n]+)\*|<(https?:\/\/[^\s<>]+)>/g;
    let position = 0;
    for (const match of text.matchAll(tokens)) {
      parent.append(document.createTextNode(text.slice(position, match.index)));
      if (match[2] != null) parent.append(textNode("code", match[2]));
      else if (match[3] != null || match[8] != null) {
        const href = safeLink(match[4] || match[8]);
        if (href) {
          const link = textNode("a", match[3] || match[8]);
          link.href = href; link.target = "_blank"; link.rel = "noopener noreferrer";
          parent.append(link);
        } else parent.append(document.createTextNode(match[0]));
      } else {
        const node = document.createElement(match[5] != null ? "strong" : match[6] != null ? "s" : "em");
        appendInline(node, match[5] ?? match[6] ?? match[7], depth + 1);
        parent.append(node);
      }
      position = match.index + match[0].length;
    }
    parent.append(document.createTextNode(text.slice(position)));
  }
  async function copyText(value, button) {
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(value);
      else {
        const focus = document.activeElement;
        const field = textNode("textarea", value, "sr-only");
        field.value = value; document.body.append(field); field.select();
        let copied = false;
        try { copied = document.execCommand("copy"); } finally { field.remove(); focus?.focus({ preventScroll: true }); }
        if (!copied) throw new Error();
      }
      if (button?.isConnected) {
        const label = button.textContent;
        button.textContent = "已复制";
        setTimeout(() => { if (button.isConnected) button.textContent = label; }, 1400);
      }
    } catch { if (authenticated) notify("复制失败，请选择文本后手动复制。", true); }
  }
  function markdownContent(source) {
    const root = textNode("div", "", "ai-message-content ai-markdown");
    const lines = String(source).replace(/\r\n?/g, "\n").split("\n");
    let index = 0;
    const inline = (tag, text) => { const node = document.createElement(tag); appendInline(node, text); return node; };
    const isBlock = (line) => /^(?:\s*```|\s*~~~|#{1,6}\s|\s*>\s?|\s*[-*+]\s+|\s*\d+[.)]\s+|\s*(?:---+|___+|\*\*\*+)\s*$)/.test(line);
    while (index < lines.length) {
      const line = lines[index];
      if (!line.trim()) { index += 1; continue; }
      const fence = line.match(/^\s*(`{3,}|~{3,})([^\s]*)\s*$/);
      if (fence) {
        const code = []; index += 1;
        while (index < lines.length && !lines[index].trim().startsWith(fence[1])) code.push(lines[index++]);
        if (index < lines.length) index += 1;
        const block = textNode("div", "", "ai-code-block");
        const bar = textNode("div", "", "ai-code-bar");
        const copy = textNode("button", "复制代码", "quiet compact ai-copy-code"); copy.type = "button";
        const value = code.join("\n"); copy.addEventListener("click", () => copyText(value, copy));
        bar.append(textNode("span", fence[2].slice(0, 40) || "代码"), copy);
        const pre = document.createElement("pre"); pre.append(textNode("code", value)); block.append(bar, pre); root.append(block); continue;
      }
      const heading = line.match(/^(#{1,6})\s+(.+)$/);
      if (heading) { root.append(inline("h" + heading[1].length, heading[2])); index += 1; continue; }
      if (/^\s*(?:---+|___+|\*\*\*+)\s*$/.test(line)) { root.append(document.createElement("hr")); index += 1; continue; }
      if (/^\s*>/.test(line)) {
        const quote = [];
        while (index < lines.length && /^\s*>/.test(lines[index])) quote.push(lines[index++].replace(/^\s*>\s?/, ""));
        root.append(inline("blockquote", quote.join("\n"))); continue;
      }
      const list = line.match(/^\s*(?:([-*+])|(\d+)[.)])\s+(.+)$/);
      if (list) {
        const node = document.createElement(list[2] ? "ol" : "ul");
        if (list[2]) node.start = Number(list[2]);
        while (index < lines.length) {
          const item = lines[index].match(/^\s*(?:([-*+])|(\d+)[.)])\s+(.+)$/);
          if (!item || !!item[2] !== !!list[2]) break;
          node.append(inline("li", item[3])); index += 1;
        }
        root.append(node); continue;
      }
      if (line.includes("|") && index + 1 < lines.length && /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(lines[index + 1])) {
        const split = (row) => row.trim().replace(/^\||\|$/g, "").split("|");
        const wrap = textNode("div", "", "ai-table-wrap"), table = document.createElement("table"), head = document.createElement("thead"), row = document.createElement("tr");
        split(line).forEach((cell) => { const th = inline("th", cell.trim()); th.scope = "col"; row.append(th); });
        head.append(row); table.append(head); index += 2;
        const body = document.createElement("tbody");
        while (index < lines.length && lines[index].includes("|") && lines[index].trim()) {
          const tr = document.createElement("tr"); split(lines[index++]).forEach((cell) => tr.append(inline("td", cell.trim()))); body.append(tr);
        }
        table.append(body); wrap.append(table); root.append(wrap); continue;
      }
      const paragraph = [line]; index += 1;
      while (index < lines.length && lines[index].trim() && !isBlock(lines[index])) {
        if (lines[index].includes("|") && index + 1 < lines.length && /^\s*\|?\s*:?-{3,}/.test(lines[index + 1])) break;
        paragraph.push(lines[index++]);
      }
      root.append(inline("p", paragraph.join("\n")));
    }
    return root;
  }
  function finiteMilliseconds(value) { return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null; }
  function cleanTool(value) {
    if (!value || typeof value !== "object" || !["running", "completed", "failed", "observed"].includes(value.status)) return null;
    return {
      id: String(value.id ?? value.name ?? "tool"), name: String(value.name || "工具"), status: value.status,
      duration_ms: finiteMilliseconds(value.duration_ms), source_count: Number.isSafeInteger(value.source_count) && value.source_count >= 0 ? value.source_count : null,
      sources: Array.isArray(value.sources) ? value.sources.map(safeLink).filter(Boolean).slice(0, 50) : [],
    };
  }
  function cleanMetadata(value) {
    const metadata = value && typeof value === "object" ? value : {};
    return {
      version: Number.isSafeInteger(metadata.version) ? metadata.version : 1,
      reasoning: typeof metadata.reasoning === "string" ? metadata.reasoning : "",
      thinking_ms: finiteMilliseconds(metadata.thinking_ms), elapsed_ms: finiteMilliseconds(metadata.elapsed_ms),
      streamed: metadata.streamed === true, tools: Array.isArray(metadata.tools) ? metadata.tools.map(cleanTool).filter(Boolean) : [],
    };
  }
  function durationLabel(value) { return (value / 1000).toFixed(value < 10000 ? 1 : 0) + " 秒"; }
  function fullTime(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "";
    const d = new Date(n * 1000), pad = (v) => String(v).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
      `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }
  function filterInputEpoch(value) {
    if (!value) return null;
    const ms = new Date(value).getTime();
    return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
  }
  function aiFilterActive() { return Boolean(aiSpeakerFilter) || aiTimeFrom !== null || aiTimeTo !== null; }
  function aiFilterMatches(speaker, ts) {
    if (aiSpeakerFilter && String(speaker || "") !== aiSpeakerFilter) return false;
    const n = Number(ts);
    if (aiTimeFrom !== null && (!Number.isFinite(n) || n < aiTimeFrom)) return false;
    if (aiTimeTo !== null && (!Number.isFinite(n) || n > aiTimeTo)) return false;
    return true;
  }
  function applyAIHistoryFilter() {
    const list = $("#aiHistory");
    if (!list) return;
    let shown = 0, total = 0;
    for (const article of list.querySelectorAll(".ai-message")) {
      total += 1;
      const visible = aiFilterMatches(article.dataset.speaker || "", article.dataset.ts);
      article.hidden = !visible;
      if (visible) shown += 1;
    }
    const count = $("#aiFilterCount");
    if (count) count.textContent = aiFilterActive() ? `已筛选 ${shown} / ${total} 条` : (total ? `${total} 条消息` : "");
  }
  function readAIHistoryFilter() {
    aiSpeakerFilter = $("#aiSpeakerFilter").value;
    aiTimeFrom = filterInputEpoch($("#aiTimeFrom").value);
    aiTimeTo = filterInputEpoch($("#aiTimeTo").value);
    applyAIHistoryFilter();
  }
  function resetAIHistoryFilter() {
    aiSpeakerFilter = ""; aiTimeFrom = null; aiTimeTo = null;
    const speaker = $("#aiSpeakerFilter"), from = $("#aiTimeFrom"), to = $("#aiTimeTo");
    if (speaker) speaker.value = "";
    if (from) from.value = "";
    if (to) to.value = "";
  }
  function nearHistoryBottom() {
    const list = $("#aiHistory");
    return list.scrollHeight - list.clientHeight - list.scrollTop < 110;
  }
  function followHistory(follow) { if (follow) $("#aiHistory").scrollTop = $("#aiHistory").scrollHeight; }
  function toolList(tools) {
    const list = textNode("div", "", "ai-tools");
    const labels = { running: "进行中", completed: "已完成", failed: "失败", observed: "已观测" };
    for (const tool of tools) {
      const row = textNode("div", "", "ai-tool " + tool.status);
      row.append(textNode("span", "◎", "ai-tool-icon"), textNode("strong", tool.name), textNode("span", labels[tool.status], "ai-tool-state"));
      if (tool.duration_ms != null) row.append(textNode("span", durationLabel(tool.duration_ms), "ai-tool-time"));
      if (tool.source_count != null) row.append(textNode("span", `${tool.source_count} 个来源`, "ai-tool-count"));
      if (tool.sources.length) {
        const sources = textNode("div", "", "ai-tool-sources");
        for (const href of tool.sources) {
          const link = textNode("a", new URL(href).hostname); link.href = href; link.title = href; link.target = "_blank"; link.rel = "noopener noreferrer"; sources.append(link);
        }
        row.append(sources);
      }
      list.append(row);
    }
    return list;
  }
  function makeMessage(role, content, metadata = null, ts = null) {
    const article = textNode("article", "", "ai-message " + role);
    article.dataset.speaker = role;
    article.dataset.ts = Number.isFinite(Number(ts)) && Number(ts) > 0 ? String(Number(ts)) : "";
    const meta = textNode("div", "", "ai-message-meta");
    meta.append(textNode("div", { user: "你", assistant: "Noti AI", system: "系统" }[role], "ai-message-label"));
    const stamp = fullTime(ts);
    if (stamp) {
      const time = textNode("time", stamp, "ai-message-time");
      time.title = stamp;
      meta.append(time);
    }
    article.append(meta);
    const reasoning = textNode("details", "", "ai-reasoning");
    const summary = textNode("summary", "思考过程");
    const reasoningText = textNode("div", "", "ai-reasoning-content");
    reasoning.append(summary, reasoningText); reasoning.hidden = true;
    const tools = textNode("div", "", "ai-tool-container");
    const answer = role === "user" ? textNode("div", content, "ai-message-content") : markdownContent(content);
    const pending = textNode("div", "", "ai-pending"); pending.hidden = true;
    pending.append(textNode("span", "", "ai-wait-dot"), textNode("span", "", "ai-wait-dot"), textNode("span", "", "ai-wait-dot"), textNode("span", "等待回应…", "ai-pending-label"));
    const bottom = textNode("div", "", "ai-message-actions");
    const copy = textNode("button", "复制", "quiet compact ai-copy"); copy.type = "button"; copy.setAttribute("aria-label", "复制" + (role === "user" ? "消息" : "回答"));
    copy.addEventListener("click", () => copyText(view.content, copy));
    const status = textNode("span", "", "ai-message-state");
    bottom.append(copy, status); article.append(reasoning, tools, answer, pending, bottom);
    const view = { article, reasoning, summary, reasoningText, tools, answer, pending, copy, status, bottom, content: String(content) };
    if (role === "assistant") {
      const saved = cleanMetadata(metadata);
      updateReasoning(view, saved);
      if (saved.elapsed_ms != null) status.textContent = `总耗时 ${durationLabel(saved.elapsed_ms)}`;
    }
    return view;
  }
  function updateReasoning(view, metadata, turn = null) {
    const reasoning = turn ? turn.reasoning : metadata.reasoning;
    view.reasoning.hidden = !reasoning;
    view.reasoningText.textContent = reasoning;
    if (reasoning) {
      if (turn?.state === "streaming" && turn.reasoningStarted != null && turn.reasoningEnded == null) view.summary.textContent = `思考中 · 已观察 ${durationLabel(performance.now() - turn.reasoningStarted)}`;
      else if (metadata.thinking_ms != null) view.summary.textContent = `思考过程 · 观测耗时 ${durationLabel(metadata.thinking_ms)}`;
      else view.summary.textContent = "思考过程 · 未提供观测耗时";
    }
    view.tools.replaceChildren(toolList(turn ? turn.tools : metadata.tools));
  }
  function appendTurnView(turn) {
    const list = $("#aiHistory");
    list.querySelector(".empty-state")?.remove();
    turn.userView = makeMessage("user", turn.text, null, turn.startedAtEpoch);
    turn.view = makeMessage("assistant", turn.answer, null, turn.startedAtEpoch);
    turn.userView.article.dataset.turnId = String(turn.id); turn.view.article.dataset.turnId = String(turn.id);
    const retry = textNode("button", "重试本条消息", "quiet compact ai-retry"); retry.type = "button"; retry.hidden = true;
    turn.view.turn = turn;
    retry.addEventListener("click", () => { void sendTurn(turn.view.turn); });
    turn.view.retry = retry; turn.view.bottom.append(retry);
    list.append(turn.userView.article, turn.view.article);
    renderTurn(turn);
    applyAIHistoryFilter();
  }
  function renderTurn(turn) {
    if (!turn.view?.article.isConnected || String(selected) !== String(turn.sid)) return;
    const follow = nearHistoryBottom();
    const view = turn.view;
    view.article.classList.toggle("streaming", turn.state === "streaming");
    view.article.classList.toggle("unsaved", ["failed", "stopped"].includes(turn.state));
    view.content = turn.answer;
    const answer = markdownContent(turn.answer);
    view.answer.replaceWith(answer); view.answer = answer;
    view.answer.hidden = !turn.answer;
    view.pending.hidden = turn.state !== "streaming" || !!turn.answer;
    view.pending.querySelector(".ai-pending-label").textContent = turn.phaseMessage || (turn.reasoning ? "正在思考…" : "等待回应…");
    view.copy.hidden = !turn.answer;
    view.status.textContent = turn.state === "saved" ? `已保存${turn.metadata.elapsed_ms != null ? ` · 总耗时 ${durationLabel(turn.metadata.elapsed_ms)}` : ""}` : turn.state === "streaming" ? "" : turn.error || "本轮未保存";
    if (turn.state === "streaming") updateTurnClock(turn);
    view.retry.hidden = !["failed", "stopped"].includes(turn.state);
    updateReasoning(view, turn.metadata, turn);
    followHistory(follow);
  }
  function updateTurnClock(turn) {
    turn.view.status.textContent = `${turn.answer ? "正在生成" : "已等待"} · ${durationLabel(performance.now() - turn.startedAt)}`;
    if (turn.reasoning && turn.reasoningStarted != null && turn.reasoningEnded == null) turn.view.summary.textContent = `思考中 · 已观察 ${durationLabel(performance.now() - turn.reasoningStarted)}`;
  }
  function renderHistory(history, forceScroll = false) {
    const list = $("#aiHistory"), follow = forceScroll || nearHistoryBottom();
    list.replaceChildren();
    for (const message of history) {
      const role = message.role === "user" ? "user" : message.role === "assistant" ? "assistant" : "system";
      const view = makeMessage(role, typeof message.content === "string" ? message.content : "[暂不支持的消息格式]", message.metadata, message.ts);
      list.append(view.article);
    }
    for (const turn of unsavedTurns.get(String(selected)) || []) appendTurnView(turn);
    if (!list.children.length) empty(list, "今天有什么可以帮你？", "发送消息，开始这段对话。");
    applyAIHistoryFilter();
    followHistory(follow);
  }
  function ownsTurn(turn) {
    return activeTurn === turn && turn.epoch === epoch && turn.streamEpoch === streamEpoch && turn.token === sessionToken && authenticated && String(selected) === String(turn.sid);
  }
  function queueTurnRender(turn) {
    if (turn.frame || !ownsTurn(turn)) return;
    turn.frame = requestAnimationFrame(() => { turn.frame = null; if (ownsTurn(turn)) renderTurn(turn); });
  }
  function cancelAIStream(reason = "已停止生成", silent = false) {
    const turn = activeTurn;
    streamEpoch += 1;
    if (!turn) return;
    activeTurn = null; aiSending = false;
    turn.controller?.abort();
    clearInterval(turn.timer); cancelAnimationFrame(turn.frame); turn.frame = null;
    turn.state = "stopped"; turn.reasoningEnded ??= performance.now();
    turn.error = `${reason} · 本轮未保存，可重试`;
    if (!silent) { renderTurn(turn); feedback("#aiSessionStatus", "已停止，本轮消息未保存。", ""); updateAIControls(); }
  }
  function applyStreamEvent(turn, event, eventName) {
    if (!ownsTurn(turn)) throw Object.assign(new Error("请求已失效"), { stale: true });
    if (!event || Array.isArray(event) || typeof event !== "object") throw new Error("流响应格式不正确，请重试。");
    const type = event.type || eventName;
    if (type === "error") {
      if (event.code === "auth_expired") {
        showLogin("会话已过期，请重新输入动态码。");
        throw Object.assign(new Error("登录已过期"), { status: 401 });
      }
      throw new Error(typeof event.message === "string" ? event.message : "生成失败，请重试。");
    }
    if (type === "start") { turn.requestId = String(event.request_id || ""); }
    else if (type === "status") {
      turn.phaseMessage = typeof event.message === "string" ? event.message : "正在生成…";
      if (turn.reasoningStarted != null && !["thinking", "reasoning"].includes(event.phase)) turn.reasoningEnded ??= performance.now();
    } else if (type === "reasoning") {
      if (typeof event.text !== "string") throw new Error("思考流格式不正确，请重试。");
      if (event.text) { turn.reasoningStarted ??= performance.now(); turn.reasoningEnded = null; turn.reasoning += event.text; }
    } else if (type === "delta") {
      if (typeof event.text !== "string") throw new Error("回答流格式不正确，请重试。");
      turn.reasoningEnded ??= performance.now(); turn.answer += event.text;
    } else if (type === "tool") {
      const tool = cleanTool(event);
      if (!tool) throw new Error("工具事件格式不正确，请重试。");
      const index = turn.tools.findIndex((entry) => entry.id === tool.id);
      if (index >= 0) {
        const observed = turn.tools[index];
        turn.tools[index] = { ...observed, ...tool, duration_ms: tool.duration_ms ?? observed.duration_ms, source_count: tool.source_count ?? observed.source_count, sources: tool.sources.length ? tool.sources : observed.sources };
      }
      else turn.tools.push(tool);
    } else if (type === "done") {
      if (typeof event.answer !== "string" || !event.metadata || typeof event.metadata !== "object" || Array.isArray(event.metadata) || !event.item || typeof event.item !== "object" || Array.isArray(event.item)) throw new Error("回答结果格式不正确，请重试。");
      turn.answer = event.answer;
      turn.metadata = cleanMetadata(event.metadata);
      turn.reasoning = turn.metadata.reasoning || turn.reasoning;
      if (Array.isArray(event.metadata?.tools)) turn.tools = turn.metadata.tools;
      turn.metadata.reasoning = turn.reasoning;
      turn.metadata.tools = turn.tools;
      turn.item = event.item; turn.done = true; turn.reasoningEnded ??= performance.now();
    } else throw new Error("事件流包含未知或格式不正确的事件，请重试。");
    queueTurnRender(turn);
  }
  async function consumeEventStream(turn, response) {
    if (!response.body?.getReader || !response.headers.get("content-type")?.toLowerCase().includes("text/event-stream")) throw new Error("网关未返回有效事件流，请重试。");
    const reader = response.body.getReader(), decoder = new TextDecoder("utf-8");
    // The terminal frame repeats answer/reasoning plus metadata; allow JSON escaping overhead.
    const frameLimit = 16 * 1024 * 1024;
    let buffer = "", dataLines = [], eventName = "", firstLine = true, frameSize = 0;
    function lineReceived(line) {
      if (firstLine) { line = line.replace(/^\uFEFF/, ""); firstLine = false; }
      if (!line) {
        if (dataLines.length) {
          let event;
          try { event = JSON.parse(dataLines.join("\n")); } catch { throw new Error("事件流包含无法解析的数据，请重试。"); }
          applyStreamEvent(turn, event, eventName);
        }
        dataLines = []; eventName = ""; frameSize = 0; return;
      }
      if (line.startsWith(":")) return;
      const separator = line.indexOf(":"), field = separator < 0 ? line : line.slice(0, separator);
      let value = separator < 0 ? "" : line.slice(separator + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "data") { dataLines.push(value); frameSize += value.length; }
      else if (field === "event") eventName = value;
      if (frameSize > frameLimit) throw new Error("事件数据过大，请重试。");
    }
    function consumeLines(final = false) {
      while (!turn.done) {
        const match = /[\r\n]/.exec(buffer);
        if (!match) break;
        const end = match.index;
        if (buffer[end] === "\r" && end + 1 === buffer.length && !final) break;
        const newline = buffer[end] === "\r" && buffer[end + 1] === "\n" ? 2 : 1;
        const line = buffer.slice(0, end); buffer = buffer.slice(end + newline); lineReceived(line);
      }
      if (buffer.length > frameLimit) throw new Error("事件数据过大，请重试。");
    }
    try {
      while (!turn.done) {
        const chunk = await reader.read();
        if (!ownsTurn(turn)) throw Object.assign(new Error("请求已失效"), { stale: true });
        if (chunk.done) { buffer += decoder.decode(); consumeLines(true); break; }
        buffer += decoder.decode(chunk.value, { stream: true }); consumeLines();
      }
      if (!turn.done) throw new Error("连接已中断，未收到完整结果；本轮未保存，请重试。");
    } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
  }
  async function sendTurn(previous = null) {
    checkDeadline();
    const id = selected, text = previous ? previous.text : $("#aiMessage").value.trim();
    if (!authenticated || !id || !detail || !text || text.length > 4000 || aiUnavailableReason() || aiSending || aiMutating || aiLoading || configSaving || providerSaving || modelSaving) return;
    closeModelPicker();
    if (previous && (String(previous.sid) !== String(id) || !["failed", "stopped"].includes(previous.state))) return;
    // A retry gets a new attempt object; late reads/finally from an aborted attempt can never own it.
    const turn = previous ? { id: previous.id, sid: previous.sid, text: previous.text, thinking: previous.thinking, search: previous.search, userView: previous.userView, view: previous.view } : { id: ++turnSerial, sid: id, text, thinking: roundThinking, search: roundSearch };
    Object.assign(turn, { answer: "", reasoning: "", tools: [], metadata: cleanMetadata(null), error: "", phaseMessage: "等待回应…", state: "streaming", done: false, startedAt: performance.now(), startedAtEpoch: previous?.startedAtEpoch ?? Date.now() / 1000, reasoningStarted: null, reasoningEnded: null, controller: new AbortController(), epoch, token: sessionToken, streamEpoch: ++streamEpoch, frame: null });
    activeTurn = turn; aiSending = true;
    const follow = nearHistoryBottom();
    if (!previous) {
      const list = unsavedTurns.get(String(id)) || []; list.push(turn); unsavedTurns.set(String(id), list);
      // Optimistic messages and clearing the input happen before the very first await.
      $("#aiMessage").value = ""; sessionDrafts.set(String(id), ""); resizeComposer(); appendTurnView(turn);
    } else {
      unsavedTurns.set(String(id), (unsavedTurns.get(String(id)) || []).map((entry) => entry === previous ? turn : entry));
      turn.view.turn = turn; renderTurn(turn);
    }
    followHistory(follow); updateAIControls(); feedback("#aiSessionStatus");
    turn.timer = setInterval(() => { if (ownsTurn(turn)) { const follow = nearHistoryBottom(); updateTurnClock(turn); followHistory(follow); } }, 250);
    try {
      const response = await fetch(`${API}/ai/sessions/${encodeURIComponent(id)}/stream`, {
        method: "POST", credentials: "omit", cache: "no-store", signal: turn.controller.signal,
        headers: { Accept: "text/event-stream", "Content-Type": "application/json", "X-Webchat-Token": turn.token },
        body: JSON.stringify({ text: turn.text, thinking: turn.thinking, search: turn.search }),
      });
      if (!ownsTurn(turn)) throw Object.assign(new Error("请求已失效"), { stale: true });
      if (response.status === 401) { showLogin("登录已过期，请重新输入动态码。"); throw Object.assign(new Error("登录已过期"), { status: 401 }); }
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        if (!ownsTurn(turn)) throw Object.assign(new Error("请求已失效"), { stale: true });
        throw new Error(serverMessage(data, `请求失败（${response.status}），请重试。`));
      }
      await consumeEventStream(turn, response);
      if (!ownsTurn(turn)) return;
      turn.state = "saved";
      detail.history = [...(Array.isArray(detail.history) ? detail.history : []), { role: "user", content: turn.text }, { role: "assistant", content: turn.answer, metadata: turn.metadata }];
      unsavedTurns.set(String(id), (unsavedTurns.get(String(id)) || []).filter((entry) => entry !== turn));
      if (turn.item && typeof turn.item === "object") {
        detail.item = turn.item;
        const index = sessions.findIndex((item) => String(item.id) === String(id));
        if (index >= 0) sessions[index] = turn.item;
        $("#aiChatTitle").textContent = turn.item.name || "当前对话";
        renderSessions();
      }
      renderTurn(turn); feedback("#aiSessionStatus");
    } catch (error) {
      if (!ownsTurn(turn)) return;
      turn.state = "failed"; turn.reasoningEnded ??= performance.now();
      turn.error = `${safeMessage(error) || "无法连接网关，请检查网络后重试。"} · 本轮未保存`;
      renderTurn(turn); feedback("#aiSessionStatus", "本轮未保存；可在回答下方重试，不会重复添加消息。", "error");
    } finally {
      clearInterval(turn.timer); cancelAnimationFrame(turn.frame); turn.frame = null;
      if (ownsTurn(turn)) { activeTurn = null; aiSending = false; updateAIControls(); }
    }
  }
  function resizeComposer() {
    const field = $("#aiMessage"); field.style.height = "auto"; field.style.height = Math.min(180, Math.max(60, field.scrollHeight)) + "px";
  }
  function setSidebar(open) {
    $("#aiPage").classList.toggle("sidebar-open", open);
    $("#aiSidebarToggle").setAttribute("aria-expanded", String(open));
    $("#aiSidebarScrim").hidden = !open;
    if (window.matchMedia("(max-width: 760px)").matches) $("#aiSidebar").inert = !open;
    else $("#aiSidebar").inert = false;
  }
  async function openSession(id, preserveDraft = false) {
    if (modelSaving || providerSaving || configSaving || providersLoading || configLoading) return;
    closeModelPicker();
    if (aiSending && String(id) === String(selected)) { setSidebar(false); return; }
    if (selected != null) sessionDrafts.set(String(selected), $("#aiMessage").value);
    cancelAIStream("已切换会话", true);
    setSidebar(false);
    const version = ++detailRequest;
    aiLoading = true;
    selected = id;
    detail = null;
    resetAIHistoryFilter();
    $("#aiSessionPanel").hidden = false;
    $("#aiNoSession").hidden = true;
    if (!preserveDraft) $("#aiMessage").value = sessionDrafts.get(String(id)) || "";
    resizeComposer();
    $("#aiChatTitle").textContent = sessions.find((item) => String(item.id) === String(id))?.name || "当前对话";
    $("#aiChatModel").textContent = "";
    $("#aiModelSaveStatus").textContent = "";
    feedback("#aiSessionStatus", "正在读取会话…");
    empty($("#aiHistory"), "正在加载聊天历史…");
    renderSessions();
    try {
      const data = await request(`/ai/sessions/${encodeURIComponent(id)}`);
      if (version !== detailRequest) return;
      detail = data;
      $("#aiSessionName").value = data.item.name || "";
      fillPresets(data.item.preset);
      fillOverrides(data.item, data.effective || {});
      const effective = data.effective || {};
      roundThinking = false; roundSearch = effective.search === true;
      $("#aiChatTitle").textContent = data.item.name || "当前对话";
      updateEffectiveSummary();
      renderHistory(Array.isArray(data.history) ? data.history : [], true);
      feedback("#aiSessionStatus");
    } catch (error) { if (version === detailRequest) { feedback("#aiSessionStatus", safeMessage(error), "error"); empty($("#aiHistory"), "聊天历史未能加载", "请刷新会话后重试。"); } }
    finally { if (version === detailRequest) { aiLoading = false; updateAIControls(); } }
  }
  function fillConfig(data) {
    // Only the documented public configuration is retained. The API never returns a key.
    config = {};
    for (const key of ["enabled", "search", "configured", "search_configured", "qq_integration_available", "qq_enabled", "presets", "search_body", ...Object.keys(configFields)]) config[key] = data[key];
    $("#configEnabled").checked = config.enabled === true;
    $("#configSearchEnabled").checked = config.search === true;
    for (const [key, selector] of Object.entries(configFields)) $(selector).value = config[key] ?? "";
    $("#configSearchBody").value = JSON.stringify(config.search_body || {}, null, 2);
    $("#configPresets").value = JSON.stringify(config.presets || {}, null, 2);
    $("#configSearchHint").textContent = config.search_configured ? "现有连接已配置联网参数，实际检索由供应商返回。其他供应商请在模型卡片中设置；会话可覆盖联网默认值。" : "现有连接尚未配置联网参数；请填写该连接支持的 JSON。其他供应商在对应卡片中编辑。";
    $("#aiConfigFields").disabled = false; $("#aiSearchFields").disabled = false;
    fillPresets(detail?.item?.preset);
    updateAIControls();
  }
  async function loadConfig() {
    // Catalog reads may run in parallel, but no configuration writes can overtake this read.
    if (configLoading) return;
    const ownEpoch = epoch, version = ++configRequest;
    configLoading = true; updateAIControls();
    feedback("#aiConfigStatus", "正在读取配置…");
    try {
      const data = await request("/ai/config");
      if (ownEpoch !== epoch || version !== configRequest) return;
      fillConfig(data); feedback("#aiConfigStatus");
    } catch (error) {
      if (ownEpoch !== epoch || version !== configRequest) return;
      config = null; $("#aiConfigFields").disabled = true; $("#aiSearchFields").disabled = true;
      feedback("#aiConfigStatus", safeMessage(error), "error"); updateAIControls();
    } finally { if (ownEpoch === epoch && version === configRequest) { configLoading = false; updateAIControls(); } }
  }
  async function loadAI() {
    const ownEpoch = epoch;
    await Promise.all([loadConfig(), loadProviders()]);
    if (authenticated && ownEpoch === epoch) await refreshSessions();
  }
  async function mutateSession(task, success) {
    if (!selected || aiSending || aiMutating || aiLoading || configSaving || providerSaving || modelSaving || providersLoading || configLoading) return;
    aiMutating = true;
    updateAIControls();
    feedback("#aiSessionStatus", "正在保存…");
    try { await task(); feedback("#aiSessionStatus", success, "success"); }
    catch (error) { feedback("#aiSessionStatus", safeMessage(error), "error"); }
    finally { aiMutating = false; updateAIControls(); }
  }
  function numericInput(selector, label, min, max = Infinity, integer = false, nullable = false) {
    const raw = $(selector).value.trim();
    if (!raw && nullable) return null;
    const value = Number(raw);
    if (!raw || !Number.isFinite(value) || value < min || value > max || (integer && !Number.isInteger(value))) throw new Error(`${label}格式不正确，请检查范围。`);
    return value;
  }
  function jsonObject(selector, label) {
    let value;
    try { value = JSON.parse($(selector).value.trim() || "{}"); }
    catch { throw new Error(`${label}必须是有效的 JSON 对象。`); }
    if (!value || Array.isArray(value) || typeof value !== "object") throw new Error(`${label}必须是 JSON 对象。`);
    return value;
  }
  function collectOverrides() {
    const values = { ...(detail?.item?.overrides || {}) };
    for (const [key, selector] of Object.entries(overrideFields)) {
      if (!document.querySelector(`[data-override="${key}"]`).checked) { values[key] = null; continue; }
      if (key === "system") {
        values[key] = $(selector).value.trim();
        if (!values[key] || values[key].length > 2000) throw new Error("覆盖角色设定需要填写 1–2000 个字符；取消勾选可恢复继承。");
      }
      else if (key === "search") values[key] = $(selector).value === "true";
      else if (key === "temperature") values[key] = numericInput(selector, "温度", 0, 2);
      else if (key === "top_p") values[key] = numericInput(selector, "top_p", 0.001, 1);
      else values[key] = numericInput(selector, key === "history_turns" ? "上下文条数" : "最大 token", 1, key === "history_turns" ? 50 : Infinity, true);
    }
    return values;
  }

  const protocolLabels = { chat: "Chat Completions", response: "OpenAI Responses", "oc-response": "Responses + OpenCode" };
  function protocolLabel(value) { return protocolLabels[value] || "未知协议（需重新选择）"; }
  function modelPair(provider, model) { return JSON.stringify([provider, model]); }
  function currentModelChoice() {
    const effective = detail?.effective || {}, overrides = detail?.item?.overrides || {};
    const providerId = typeof effective.provider === "string" ? effective.provider : typeof overrides.provider === "string" ? overrides.provider : "legacy";
    const modelId = typeof effective.model === "string" ? effective.model : typeof overrides.model === "string" ? overrides.model : "";
    const provider = providerCatalog?.items.find((item) => item.id === providerId);
    const model = provider?.models.find((item) => item.id === modelId);
    // Legacy custom overrides remain visible and usable only when the server says
    // they are configured. Never substitute another provider/model for a missing one.
    const custom = !!provider?.legacy && !Object.prototype.hasOwnProperty.call(overrides, "provider") && effective.configured === true && !!modelId;
    return { providerId, modelId, provider, model, valid: !!provider && !!modelId && (!!model || custom),
      label: model?.name || effective.model_name || modelId || "选择模型" };
  }
  function renderModelLabel() {
    const choice = currentModelChoice();
    const label = !detail ? "选择模型" : `${choice.label}${choice.valid ? "" : " · 不可用"}`;
    $("#aiModelPickerLabel").textContent = modelSaving ? "正在保存…" : label;
    $("#aiModelPickerToggle").classList.toggle("missing", !!detail && !choice.valid);
    $("#aiModelPickerToggle").title = detail ? `${choice.provider?.name || choice.providerId || "供应商不可用"} / ${choice.modelId || "未选择模型"}` : "选择会话后可切换模型";
    $("#overrideModelSummary").textContent = detail ? `${choice.provider?.name || choice.providerId} / ${choice.label}${choice.valid ? "" : "（已不可用，请在输入框上方重新选择）"}。切换模型保留其他会话覆盖。` : "先选择会话，再从输入框上方切换模型。";
  }
  function updateEffectiveSummary() {
    const effective = detail?.effective || {}, choice = currentModelChoice();
    $("#aiChatModel").textContent = detail ? `${effective.provider_name || choice.provider?.name || choice.providerId} / ${effective.model_name || choice.label}` : "";
    const searchText = effective.search ? (effective.search_configured ? "已启用该供应商联网参数；实际工具由供应商返回" : "请求搜索，但该供应商未配置联网参数；不代表已联网") : "未请求供应商搜索";
    $("#aiEffective").textContent = `生效模型：${choice.label || "未配置"} · 供应商：${effective.provider_name || choice.provider?.name || choice.providerId} · 上下文：${effective.history_turns ?? "默认"} 条 · ${searchText}`;
    renderModelLabel();
  }
  function renderModelResults() {
    const query = $("#aiModelSearch").value.trim().toLocaleLowerCase();
    const results = $("#aiModelResults"); results.replaceChildren();
    const current = currentModelChoice();
    let count = 0;
    for (const provider of providerCatalog?.items || []) {
      const models = provider.models.filter((model) => `${provider.name} ${provider.id} ${model.name} ${model.id}`.toLocaleLowerCase().includes(query));
      if (!models.length) continue;
      const group = textNode("div", "", "ai-model-group"); group.setAttribute("role", "group"); group.setAttribute("aria-label", provider.name);
      group.appendChild(textNode("div", provider.name, "ai-model-group-label"));
      for (const model of models) {
        const option = textNode("button", "", "ai-model-option"); option.type = "button";
        option.dataset.provider = provider.id; option.dataset.model = model.id;
        option.id = `model-option-${count++}`; option.setAttribute("role", "option"); option.tabIndex = -1;
        option.setAttribute("aria-selected", String(current.providerId === provider.id && current.modelId === model.id));
        const text = textNode("span", "", "ai-model-option-text"); text.append(textNode("strong", model.name || model.id), textNode("small", model.id));
        option.append(text, textNode("span", current.providerId === provider.id && current.modelId === model.id ? "✓" : "", "ai-model-check"));
        option.disabled = aiSending || aiMutating || aiLoading || modelSaving || providerSaving || configSaving || providersLoading || configLoading;
        option.addEventListener("click", () => { void saveSessionModel(provider.id, model.id); }); group.append(option);
      }
      results.append(group);
    }
    if (!count) empty(results, "没有匹配的模型", "可以尝试供应商名称、模型名称或模型 ID，或前往管理模型。");
    $("#aiModelSearch").removeAttribute("aria-activedescendant");
  }
  function closeModelPicker(restoreFocus = false) {
    const picker = $("#aiModelPicker"); if (!picker) return;
    picker.hidden = true;
    $("#aiModelPickerToggle").setAttribute("aria-expanded", "false");
    $("#aiModelSearch").setAttribute("aria-expanded", "false");
    if (restoreFocus && !$("#aiModelPickerToggle").disabled) $("#aiModelPickerToggle").focus();
  }
  function openModelPicker() {
    if ($("#aiModelPickerToggle").disabled) return;
    $("#aiModelSearch").value = ""; renderModelResults();
    $("#aiModelPicker").hidden = false;
    $("#aiModelPickerToggle").setAttribute("aria-expanded", "true");
    $("#aiModelSearch").setAttribute("aria-expanded", "true"); $("#aiModelSearch").focus();
  }
  async function reloadSelectionDetail(id) {
    const version = ++detailRequest;
    const data = await request(`/ai/sessions/${encodeURIComponent(id)}`);
    if (version !== detailRequest || String(id) !== String(selected)) return;
    detail = data;
    const index = sessions.findIndex((item) => String(item.id) === String(id));
    if (index >= 0) sessions[index] = data.item;
    fillOverrides(data.item, data.effective || {}); updateEffectiveSummary(); renderSessions();
  }
  async function saveSessionModel(provider, model) {
    if (!selected || !detail || aiSending || aiMutating || aiLoading || modelSaving || configSaving || providerSaving || providersLoading || configLoading) return;
    const current = currentModelChoice();
    if (provider === current.providerId && model === current.modelId) { closeModelPicker(true); return; }
    const id = selected, ownEpoch = epoch;
    // Copy all prior fields even though the API merges, so no unrelated override is lost.
    const overrides = { ...(detail.item.overrides || {}), provider, model };
    modelSaving = true; closeModelPicker(); updateAIControls();
    feedback("#aiModelSaveStatus", "正在保存模型…");
    try {
      await request(`/ai/sessions/${encodeURIComponent(id)}`, { method: "PATCH", body: { overrides } });
      // A successful write followed by a failed read must not leave the old choice sendable.
      detail.item.overrides = overrides;
      detail.effective = { ...detail.effective, provider, model, provider_name: providerCatalog.items.find((item) => item.id === provider)?.name || provider, model_name: providerCatalog.items.find((item) => item.id === provider)?.models.find((item) => item.id === model)?.name || model, configured: false, search_configured: false };
      updateEffectiveSummary();
      await reloadSelectionDetail(id);
      if (ownEpoch === epoch && String(id) === String(selected)) feedback("#aiModelSaveStatus", "模型已切换", "success");
    } catch (error) {
      if (ownEpoch === epoch) feedback("#aiModelSaveStatus", safeMessage(error), "error");
    } finally { if (ownEpoch === epoch) { modelSaving = false; updateAIControls(); } }
  }
  function catalogFrom(data) {
    if (!Array.isArray(data?.items) || !data.default || typeof data.default !== "object") throw new Error("模型目录响应格式不正确。");
    return { writable: data.writable === true, default: { provider: String(data.default.provider || ""), model: String(data.default.model || "") },
      items: data.items.map((item) => ({ id: String(item.id || ""), name: String(item.name || item.id || ""), api_base: String(item.api_base || ""),
        protocol: item.protocol === undefined ? "chat" : item.protocol,
        api_key_set: item.api_key_set === true, legacy: item.legacy === true || item.id === "legacy", search_body: item.search_body || {},
        models: (Array.isArray(item.models) ? item.models : []).map((model) => ({ id: String(model.id || ""), name: String(model.name || model.id || "") })) })) };
  }
  function applyCatalog(data, fromRefresh = false) {
    const catalog = catalogFrom(data);
    if (!fromRefresh) { providerRequest += 1; providersLoading = false; }
    providerCatalog = catalog; renderProviders(); renderDefaultModels(); renderModelResults(); updateAIControls();
  }
  async function loadProviders() {
    if (providersLoading || providerSaving || aiSending || aiMutating || aiLoading || modelSaving || configSaving) return;
    const version = ++providerRequest, ownEpoch = epoch;
    providersLoading = true; updateAIControls(); feedback("#aiProvidersStatus", "正在读取模型目录…");
    try {
      const data = await request("/ai/providers");
      if (version !== providerRequest || ownEpoch !== epoch) return;
      closeProviderEditor(); applyCatalog(data, true);
      feedback("#aiProvidersStatus", providerCatalog.writable ? "模型目录已就绪；仅显式保存时更新配置。" : "当前配置不可写，仅可查看现有模型。");
    } catch (error) { if (version === providerRequest && ownEpoch === epoch) feedback("#aiProvidersStatus", safeMessage(error), "error"); }
    finally { if (version === providerRequest && ownEpoch === epoch) { providersLoading = false; updateAIControls(); } }
  }
  function renderDefaultModels() {
    const select = $("#aiDefaultModel"); select.replaceChildren(new Option("请选择模型", ""));
    const current = modelPair(providerCatalog?.default.provider || "", providerCatalog?.default.model || "");
    let found = false;
    for (const provider of providerCatalog?.items || []) {
      const group = document.createElement("optgroup"); group.label = provider.name;
      for (const model of provider.models) {
        const value = modelPair(provider.id, model.id); group.append(new Option(`${model.name || model.id} · ${model.id}`, value));
        if (value === current) found = true;
      }
      select.append(group);
    }
    select.value = found ? current : "";
    if (!found && providerCatalog) select.options[0].textContent = "默认选择已不可用，请重新选择";
  }
  function providerButton(action, label, id, danger = false) {
    const button = textNode("button", label, (danger ? "danger" : "quiet") + " compact"); button.type = "button";
    button.dataset.providerAction = action; button.dataset.providerId = id; return button;
  }
  function renderProviders() {
    const list = $("#aiProviderList"); list.replaceChildren();
    for (const provider of providerCatalog?.items || []) {
      const card = textNode("article", "", "provider-card"); card.dataset.providerId = provider.id;
      const heading = textNode("div", "", "provider-card-heading"), title = textNode("div", "", "provider-card-title");
      title.append(textNode("h3", provider.name), textNode("span", provider.legacy ? "现有配置 · 兼容连接" : provider.id, "small muted"));
      const actions = textNode("div", "", "actions");
      const edit = providerButton("edit", "编辑", provider.id); edit.addEventListener("click", () => openProviderEditor(provider.id)); actions.append(edit);
      if (!provider.legacy) { const remove = providerButton("delete", "删除", provider.id, true); remove.addEventListener("click", () => { void deleteProvider(provider.id); }); actions.append(remove); }
      heading.append(title, actions); card.append(heading);
      card.append(textNode("p", `${protocolLabel(provider.protocol)} · ${provider.api_key_set ? "Key 已配置（不回显）" : "未保存 Key"} · ${provider.models.length} 个模型`, "small muted"));
      const models = textNode("div", "", "provider-model-chips");
      for (const model of provider.models) { const chip = textNode("span", model.name || model.id, "provider-model-chip"); chip.title = model.id; models.append(chip); }
      card.append(models); list.append(card);
    }
  }
  function clearUnsavedProviderKey() {
    if ($("#providerApiKey")) $("#providerApiKey").value = "";
    if ($("#providerClearKey")) $("#providerClearKey").checked = false;
  }
  function closeProviderEditor() {
    clearUnsavedProviderKey(); $("#aiProviderEditor")?.remove(); editingProvider = null;
  }
  function providerField(parent, label, id, value = "", type = "text") {
    const wrapper = textNode("div", "", "provider-field"); const text = textNode("label", label); text.htmlFor = id;
    const input = document.createElement("input"); input.id = id; input.type = type; input.value = value; input.autocomplete = type === "password" ? "new-password" : "off";
    wrapper.append(text, input); parent.append(wrapper); return input;
  }
  function addModelRow(model = { id: "", name: "" }) {
    const rows = $("#providerModels"); if (!rows) return;
    const row = textNode("div", "", "provider-model-row");
    const id = document.createElement("input"); id.dataset.modelId = ""; id.value = model.id; id.placeholder = "模型 ID"; id.maxLength = 200; id.required = true; id.setAttribute("aria-label", "模型 ID"); id.pattern = "\\S{1,200}";
    const name = document.createElement("input"); name.dataset.modelName = ""; name.value = model.name; name.placeholder = "显示名称（可选）"; name.maxLength = 80; name.setAttribute("aria-label", "模型显示名称");
    row.append(id, name);
    const actions = textNode("div", "", "provider-row-actions");
    for (const [action, label, title] of [["up", "↑", "上移模型"], ["down", "↓", "下移模型"], ["remove", "✕", "移除模型"]]) {
      const button = textNode("button", label, "quiet compact"); button.type = "button"; button.dataset.modelAction = action; button.setAttribute("aria-label", title);
      button.addEventListener("click", () => {
        if (providerSaving || aiSending || aiMutating || aiLoading || modelSaving || configSaving || providersLoading || configLoading) return;
        if (action === "remove") { row.remove(); if (!rows.children.length) addModelRow(); }
        else if (action === "up" && row.previousElementSibling) rows.insertBefore(row, row.previousElementSibling);
        else if (action === "down" && row.nextElementSibling) rows.insertBefore(row.nextElementSibling, row);
      }); actions.append(button);
    }
    row.append(actions); rows.append(row);
  }
  function openProviderEditor(id = null) {
    if (!providerCatalog?.writable || aiSending || aiMutating || aiLoading || modelSaving || providerSaving || configSaving || providersLoading || configLoading) return;
    closeProviderEditor();
    const provider = id ? providerCatalog.items.find((item) => item.id === id) : null;
    if (id && !provider) return;
    editingProvider = provider?.id || "";
    const form = document.createElement("form"); form.id = "aiProviderEditor"; form.className = "provider-editor"; form.autocomplete = "off";
    form.append(textNode("h3", provider ? `编辑 ${provider.name}` : "添加供应商"));
    const grid = textNode("div", "", "form-grid");
    const idInput = providerField(grid, "内部标识", "providerId", provider?.id || ""); idInput.maxLength = 32; idInput.required = true; idInput.pattern = "(?:[a-z0-9_]|-){1,32}"; idInput.readOnly = !!provider;
    idInput.closest(".provider-field").append(textNode("p", "用于关联会话，保存后保持不变；显示名称可随时修改。", "small muted"));
    const nameInput = providerField(grid, "显示名称", "providerName", provider?.name || ""); nameInput.maxLength = 80; nameInput.required = true;
    const protocolField = textNode("div", "", "provider-field");
    const protocolTitle = textNode("label", "接入协议"); protocolTitle.htmlFor = "providerProtocol";
    const protocolInput = document.createElement("select"); protocolInput.id = "providerProtocol"; protocolInput.required = true;
    for (const [value, label] of Object.entries(protocolLabels)) protocolInput.append(new Option(label, value));
    const selectedProtocol = provider ? provider.protocol : "chat";
    if (!Object.prototype.hasOwnProperty.call(protocolLabels, selectedProtocol)) protocolInput.prepend(new Option("未知协议，请重新选择", ""));
    protocolInput.value = Object.prototype.hasOwnProperty.call(protocolLabels, selectedProtocol) ? selectedProtocol : "";
    const protocolHint = textNode("p", "", "small muted"); protocolHint.id = "providerProtocolHint";
    protocolInput.setAttribute("aria-describedby", protocolHint.id);
    const describeProtocol = () => { protocolHint.textContent = protocolInput.value === "chat" ? "使用 /chat/completions；兼容现有连接，DeepSeek 显式搜索模式使用此协议。" : protocolInput.value === "response" ? "使用 /responses；适用于 OpenAI Responses 兼容服务。" : protocolInput.value === "oc-response" ? "使用 /responses，并携带 OpenCode 兼容请求头；同一会话保持稳定的匿名标识。" : "当前配置协议无效；请选择服务支持的协议后保存。"; };
    protocolInput.addEventListener("change", describeProtocol); describeProtocol();
    protocolField.append(protocolTitle, protocolInput, protocolHint); grid.append(protocolField);
    const baseInput = providerField(grid, "API 地址（与所选协议匹配）", "providerApiBase", provider?.api_base || "", "url"); baseInput.required = true; baseInput.closest(".provider-field").classList.add("full-span");
    const keyInput = providerField(grid, `API Key · ${provider?.api_key_set ? "已配置（不回显）" : "未配置"}`, "providerApiKey", "", "password"); keyInput.spellcheck = false; keyInput.placeholder = "留空保留已保存的 Key"; keyInput.closest(".provider-field").classList.add("full-span");
    form.append(grid);
    const clearLabel = textNode("label", "", "check key-clear"); const clear = document.createElement("input"); clear.type = "checkbox"; clear.id = "providerClearKey";
    clear.addEventListener("change", () => { if (clear.checked) keyInput.value = ""; keyInput.disabled = clear.checked; }); clearLabel.append(clear, document.createTextNode("明确清除已保存的 Key")); clearLabel.hidden = !provider; form.append(clearLabel);
    form.append(textNode("p", "Key 只随本次保存提交，不写入浏览器存储。关闭设置或取消编辑会清除未保存的 Key。", "small muted"));
    const modelsHeading = textNode("div", "", "section-heading"); modelsHeading.append(textNode("h3", "模型列表"));
    const add = textNode("button", "＋ 模型", "quiet compact"); add.id = "providerModelAdd"; add.type = "button"; add.addEventListener("click", () => { addModelRow(); $("#providerModels").lastElementChild?.querySelector("input")?.focus(); }); modelsHeading.append(add); form.append(modelsHeading);
    const rows = textNode("div", "", "provider-model-rows"); rows.id = "providerModels"; form.append(rows);
    if (!provider?.legacy) {
      const label = textNode("label", "该供应商的搜索请求体（JSON 对象）"); label.htmlFor = "providerSearchBody";
      const body = document.createElement("textarea"); body.id = "providerSearchBody"; body.rows = 4; body.className = "code-input"; body.spellcheck = false; body.value = JSON.stringify(provider?.search_body || {}, null, 2);
      form.append(label, body);
    } else form.append(textNode("p", "现有连接的搜索请求体统一在“联网与角色”中编辑。", "small muted"));
    const status = textNode("p", "", "feedback"); status.id = "providerEditorStatus"; status.setAttribute("role", "status"); form.append(status);
    const actions = textNode("div", "", "actions"); const save = textNode("button", "保存供应商", "primary compact"); save.id = "providerSave"; save.type = "submit";
    const cancel = textNode("button", "取消", "quiet compact"); cancel.id = "providerCancel"; cancel.type = "button"; cancel.addEventListener("click", closeProviderEditor); actions.append(save, cancel); form.append(actions);
    form.addEventListener("submit", saveProvider);
    const host = provider ? Array.from($("#aiProviderList").children).find((card) => card.dataset.providerId === provider.id) : $("#aiProviderCreate");
    host.append(form); for (const model of provider?.models.length ? provider.models : [{ id: "", name: "" }]) addModelRow(model);
    updateAIControls(); (provider ? nameInput : idInput).focus(); form.scrollIntoView({ block: "nearest" });
  }
  async function saveProvider(event) {
    event.preventDefault();
    if (aiSending || aiMutating || aiLoading || modelSaving || providerSaving || configSaving || providersLoading || configLoading || !providerCatalog?.writable) return;
    const ownEpoch = epoch, id = $("#providerId").value.trim(), legacy = editingProvider === "legacy";
    let payload;
    try {
      if (!/^[a-z0-9_-]{1,32}$/.test(id) || (!editingProvider && id === "legacy")) throw new Error("供应商 ID 需为 1–32 位小写字母、数字、横线或下划线，不能使用 legacy。");
      const apiBase = $("#providerApiBase").value.trim(); const url = new URL(apiBase);
      if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) throw new Error("API 地址需为不含凭据、查询参数或片段的 HTTP(S) 地址。");
      const models = Array.from($("#providerModels").children).map((row) => ({ id: row.querySelector("[data-model-id]").value.trim(), name: row.querySelector("[data-model-name]").value.trim() }));
      if (!models.length || models.some((model) => !model.id || /\s/.test(model.id) || model.id.length > 200 || model.name.length > 80)) throw new Error("至少填写一个模型；ID 最多 200 字且不含空格，名称最多 80 字。");
      if (new Set(models.map((model) => model.id)).size !== models.length) throw new Error("同一供应商内的模型 ID 不能重复。");
      for (const model of models) model.name ||= model.id.slice(0, 80);
      const protocol = $("#providerProtocol").value;
      if (!Object.prototype.hasOwnProperty.call(protocolLabels, protocol)) throw new Error("请选择支持的接入协议。");
      payload = { api_base: apiBase, protocol, models };
      payload.name = $("#providerName").value.trim(); if (!payload.name) throw new Error("请填写供应商名称。");
      if (!legacy) payload.search_body = jsonObject("#providerSearchBody", "供应商搜索请求体");
      if (!editingProvider) payload.id = id;
      if (editingProvider && $("#providerClearKey").checked) payload.clear_api_key = true;
      else if ($("#providerApiKey").value) payload.api_key = $("#providerApiKey").value;
      providerSaving = true; providerRequest += 1; updateAIControls(); feedback("#providerEditorStatus", "正在保存供应商…");
      if (payload.clear_api_key && !await confirmAction("清除 API Key", "确定删除此供应商已保存的 Key？需要认证的连接将无法发送，直到重新配置。", "清除 Key")) return;
      if (ownEpoch !== epoch) return;
      const data = await request(editingProvider ? `/ai/providers/${encodeURIComponent(editingProvider)}` : "/ai/providers", { method: editingProvider ? "PATCH" : "POST", body: payload });
      delete payload.api_key; clearUnsavedProviderKey(); closeProviderEditor(); applyCatalog(data);
      if (detail?.effective) detail.effective.configured = false;
      if (selected) await reloadSelectionDetail(selected);
      feedback("#aiProvidersStatus", "供应商已保存，未测试连接或调用模型。", "success");
    } catch (error) {
      if (ownEpoch === epoch) feedback($("#providerEditorStatus") ? "#providerEditorStatus" : "#aiProvidersStatus", safeMessage(error, [payload?.api_key, payload?.api_base]), "error");
    } finally {
      if (payload) delete payload.api_key;
      if (ownEpoch === epoch) { clearUnsavedProviderKey(); providerSaving = false; updateAIControls(); }
    }
  }
  async function deleteProvider(id) {
    if (aiSending || aiMutating || aiLoading || modelSaving || providerSaving || configSaving || providersLoading || configLoading || !providerCatalog?.writable || id === "legacy") return;
    const provider = providerCatalog.items.find((item) => item.id === id); if (!provider) return;
    if (!await confirmAction("删除供应商", `确定删除“${provider.name}”？使用它的现有会话会保留原选择并禁止发送，直到重新选择模型。`, "删除供应商")) return;
    if (aiSending || aiMutating || aiLoading || modelSaving || providerSaving || configSaving || providersLoading || configLoading) return;
    const ownEpoch = epoch; providerSaving = true; providerRequest += 1; updateAIControls();
    try {
      const data = await request(`/ai/providers/${encodeURIComponent(id)}`, { method: "DELETE" }); closeProviderEditor(); applyCatalog(data);
      if (selected) await reloadSelectionDetail(selected);
      feedback("#aiProvidersStatus", "供应商已删除，原会话不会自动改用其他连接。", "success");
    } catch (error) { if (ownEpoch === epoch) feedback("#aiProvidersStatus", safeMessage(error), "error"); }
    finally { if (ownEpoch === epoch) { providerSaving = false; updateAIControls(); } }
  }
  function setSettingsTab(tab, focus = false) {
    if (!["general", "models", "search", "session"].includes(tab)) tab = "general";
    settingsTab = tab;
    document.querySelectorAll("[data-settings-tab]").forEach((button) => {
      const current = button.dataset.settingsTab === tab; button.setAttribute("aria-selected", String(current)); button.tabIndex = current ? 0 : -1;
      $("#" + button.getAttribute("aria-controls")).hidden = !current;
      if (current && focus) button.focus();
    });
    $("#aiConfigActions").hidden = !["general", "search"].includes(tab);
  }
  function openSettings(tab = "general") {
    closeModelPicker(); setSettingsTab(tab);
    const dialog = $("#aiSettingsDialog"); if (!dialog.open) dialog.showModal();
    document.querySelector(`[data-settings-tab="${settingsTab}"]`).focus();
  }

  function bindEvents() {
    $("#sessionRetry").addEventListener("click", checkSession);
    let autoLoginAttempt = "";
    let autoLoginEpoch = -1;
    let loginAttempt = null;
    function resetLoginButton() {
      $("#loginSubmit").disabled = false; $("#loginSubmit").textContent = "验证并进入";
    }
    async function submitLogin(code, silent = false) {
      if (!/^\d{6}$/.test(code)) {
        if (!silent) feedback("#loginError", "请输入 6 位数字动态码。", "error");
        return;
      }
      if (loginAttempt?.code === code && loginAttempt.epoch === epoch) {
        if (!silent) {
          loginAttempt.manual = true;
          $("#loginSubmit").disabled = true; $("#loginSubmit").textContent = "正在验证…";
          feedback("#loginError");
        }
        return;
      }
      loginAttempt?.controller.abort();
      const attempt = { code, manual: !silent, epoch, controller: new AbortController() };
      loginAttempt = attempt;
      if (attempt.manual) {
        $("#loginSubmit").disabled = true; $("#loginSubmit").textContent = "正在验证…";
        feedback("#loginError");
      }
      try {
        const data = await request("/login", { method: "POST", body: { code }, signal: attempt.controller.signal }, false);
        if (loginAttempt !== attempt || attempt.epoch !== epoch || $("#loginCode").value.trim() !== code) return;
        if (!data.ok) {
          if (attempt.manual) feedback("#loginError", data.error || "验证失败，请重试。", "error");
          return;
        }
        rememberSession(data); $("#loginCode").value = ""; await enterWorkspace();
      } catch (error) {
        if (loginAttempt === attempt && attempt.epoch === epoch && attempt.manual) {
          feedback("#loginError", safeMessage(error) || "验证失败，请重试。", "error");
        }
      } finally {
        if (loginAttempt === attempt) { loginAttempt = null; resetLoginButton(); }
      }
    }
    function onCodeInput() {
      const code = $("#loginCode").value.trim();
      if (loginAttempt && loginAttempt.code !== code) {
        loginAttempt.controller.abort(); loginAttempt = null; resetLoginButton();
      }
      if (!/^\d{6}$/.test(code)) { autoLoginAttempt = ""; return; }
      if (code === autoLoginAttempt && autoLoginEpoch === epoch) return;
      autoLoginAttempt = code;
      autoLoginEpoch = epoch;
      void submitLogin(code, true);
    }
    $("#loginCode").addEventListener("input", onCodeInput);
    $("#loginCode").addEventListener("change", onCodeInput);
    $("#loginForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      await submitLogin($("#loginCode").value.trim(), false);
    });
    $("#logout").addEventListener("click", () => {
      const oldToken = sessionToken;
      showLogin("已退出登录。");
      authChannel?.postMessage({ type: "logout" });
      // Local logout must complete even offline; the response cannot affect a later login.
      void fetch(API + "/logout", {
        method: "POST", credentials: "same-origin", headers: { "X-Webchat-Token": oldToken },
      }).catch(() => {});
    });
    $("#overviewRefresh").addEventListener("click", loadOverview);
    $("#remindersRefresh").addEventListener("click", () => Promise.all([loadReminders(), loadReminderAvailability()]));
    $("#reminderFilter").addEventListener("change", loadReminders);
    $("#reminderForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = $("#reminderCreate"); if (button.disabled || remindersAvailable !== true) return;
      const when = $("#reminderWhen").value.trim(), title = $("#reminderTitle").value.trim(), body = $("#reminderBody").value.trim();
      if (!when || !title || when.length > 120 || title.length > 200 || body.length > 8000) { feedback("#reminderCreateStatus", "请填写有效的时间与标题；时间最多 120 字、标题 200 字、内容 8000 字。", "error"); return; }
      button.disabled = true; button.textContent = "正在创建…"; feedback("#reminderCreateStatus");
      try {
        const data = await request("/reminders", { method: "POST", body: { when, title, body } });
        $("#reminderForm").reset();
        $("#reminderFilter").value = "active";
        feedback("#reminderCreateStatus", `已创建提醒${data.item?.next_human ? `，下次：${data.item.next_human}（北京时间）` : ""}。`, "success");
        await loadReminders();
      } catch (error) { feedback("#reminderCreateStatus", safeMessage(error), "error"); }
      finally { button.disabled = remindersAvailable !== true; button.textContent = "创建提醒"; }
    });
    $("#aiSessionsRefresh").addEventListener("click", () => refreshSessions());
    $("#aiSpeakerFilter").addEventListener("change", readAIHistoryFilter);
    $("#aiTimeFrom").addEventListener("change", readAIHistoryFilter);
    $("#aiTimeTo").addEventListener("change", readAIHistoryFilter);
    $("#aiFilterClear").addEventListener("click", () => { resetAIHistoryFilter(); applyAIHistoryFilter(); });
    $("#aiNewForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (aiSending || aiMutating || aiLoading || configSaving || providerSaving || modelSaving || providersLoading || configLoading) return;
      const name = $("#aiNewName").value.trim();      if (!name) return;
      if (name.length > 20 || /\s/.test(name) || /^\d+$/.test(name)) { feedback("#aiSessionsStatus", "会话名需为 1–20 个字符，不含空格且不能为纯数字。", "error"); return; }
      aiMutating = true; updateAIControls(); feedback("#aiSessionsStatus", "正在新建…");
      try { const data = await request("/ai/sessions", { method: "POST", body: { name } }); $("#aiNewName").value = ""; await refreshSessions(data.item.id); }
      catch (error) { feedback("#aiSessionsStatus", safeMessage(error), "error"); }
      finally { aiMutating = false; updateAIControls(); }
    });
    $("#aiRenameForm").addEventListener("submit", (event) => {
      event.preventDefault();
      const id = selected, name = $("#aiSessionName").value.trim();
      if (!name || name.length > 20 || /\s/.test(name) || /^\d+$/.test(name)) { feedback("#aiSessionStatus", "会话名需为 1–20 个字符，不含空格且不能为纯数字。", "error"); return; }
      mutateSession(async () => { await request(`/ai/sessions/${encodeURIComponent(id)}`, { method: "PATCH", body: { name } }); await refreshSessions(id); }, "会话已重命名。");
    });
    $("#aiDelete").addEventListener("click", async () => {
      const id = selected;
      if (!id || !await confirmAction("删除 AI 会话", `确定删除“${detail?.item?.name || "当前会话"}”及全部聊天记录？\n此操作无法撤销。`, "删除会话")) return;
      mutateSession(async () => { await request(`/ai/sessions/${encodeURIComponent(id)}`, { method: "DELETE" }); unsavedTurns.delete(String(id)); sessionDrafts.delete(String(id)); selected = null; $("#aiMessage").value = ""; await refreshSessions(); }, "会话已删除。");
    });
    $("#aiClear").addEventListener("click", async () => {
      const id = selected;
      if (!id || !await confirmAction("清空聊天历史", "确定清空当前会话全部聊天记录？\n角色预设和覆盖参数会保留。", "清空历史")) return;
      mutateSession(async () => { await request(`/ai/sessions/${encodeURIComponent(id)}/clear`, { method: "POST", body: {} }); unsavedTurns.delete(String(id)); await refreshSessions(id); }, "聊天历史已清空。");
    });
    $("#aiPreset").addEventListener("change", showPresetDescription);
    $("#aiPresetSave").addEventListener("click", () => {
      const id = selected, preset = $("#aiPreset").value;
      mutateSession(async () => { await request(`/ai/sessions/${encodeURIComponent(id)}`, { method: "PATCH", body: { preset } }); await refreshSessions(id); }, "角色预设已应用；会话覆盖仍优先。");
    });
    document.querySelectorAll("[data-override]").forEach((check) => check.addEventListener("change", updateAIControls));
    $("#aiOverrideForm").addEventListener("submit", (event) => {
      event.preventDefault(); const id = selected;
      mutateSession(async () => { const overrides = collectOverrides(); await request(`/ai/sessions/${encodeURIComponent(id)}`, { method: "PATCH", body: { overrides } }); await openSession(id, true); }, "会话参数已保存。");
    });
    $("#aiOverrideReset").addEventListener("click", () => {
      const id = selected;
      mutateSession(async () => { const overrides = { ...(detail?.item?.overrides || {}), ...Object.fromEntries(Object.keys(overrideFields).map((key) => [key, null])) }; await request(`/ai/sessions/${encodeURIComponent(id)}`, { method: "PATCH", body: { overrides } }); await openSession(id, true); }, "生成参数已恢复继承；当前模型选择保留。");
    });
    $("#aiMessage").addEventListener("input", () => { resizeComposer(); if (selected != null) sessionDrafts.set(String(selected), $("#aiMessage").value); updateAIControls(); });
    $("#aiMessage").addEventListener("keydown", (event) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Enter" && !event.altKey && (!event.shiftKey || event.ctrlKey || event.metaKey)) {
        event.preventDefault(); if (!$("#aiSend").disabled) $("#aiMessageForm").requestSubmit();
      }
    });
    // Sending and explicit retry are the only paths that invoke the model endpoint.
    $("#aiMessageForm").addEventListener("submit", (event) => { event.preventDefault(); void sendTurn(); });
    $("#aiThinking").addEventListener("click", () => { roundThinking = !roundThinking; updateAIControls(); });
    $("#aiSearch").addEventListener("click", () => { roundSearch = !roundSearch; updateAIControls(); });
    $("#aiStop").addEventListener("click", () => cancelAIStream());
    $("#aiSettingsOpen").addEventListener("click", () => openSettings());
    $("#aiSettingsClose").addEventListener("click", () => $("#aiSettingsDialog").close());
    $("#aiSettingsDialog").addEventListener("close", () => { clearUnsavedProviderKey(); if (!providerSaving) updateAIControls(); });
    $("#aiManageModels").addEventListener("click", () => openSettings("models"));
    $("#aiSessionModelManage").addEventListener("click", () => setSettingsTab("models", true));
    document.querySelectorAll("[data-settings-tab]").forEach((tab) => {
      tab.addEventListener("click", () => setSettingsTab(tab.dataset.settingsTab));
      tab.addEventListener("keydown", (event) => {
        const tabs = Array.from(document.querySelectorAll("[data-settings-tab]")), index = tabs.indexOf(tab);
        let next;
        if (["ArrowRight", "ArrowDown"].includes(event.key)) next = (index + 1) % tabs.length;
        else if (["ArrowLeft", "ArrowUp"].includes(event.key)) next = (index - 1 + tabs.length) % tabs.length;
        else if (event.key === "Home") next = 0;
        else if (event.key === "End") next = tabs.length - 1;
        if (next !== undefined) { event.preventDefault(); setSettingsTab(tabs[next].dataset.settingsTab, true); }
      });
    });
    $("#aiModelPickerToggle").addEventListener("click", () => $("#aiModelPicker").hidden ? openModelPicker() : closeModelPicker(true));
    $("#aiModelPickerClose").addEventListener("click", () => closeModelPicker(true));
    $("#aiModelSearch").addEventListener("input", renderModelResults);
    $("#aiModelPicker").addEventListener("keydown", (event) => {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeModelPicker(true); return; }
      if (event.isComposing || event.keyCode === 229) return;
      const options = Array.from(document.querySelectorAll("#aiModelResults .ai-model-option:not(:disabled)"));
      const index = options.indexOf(document.activeElement); let next;
      if (event.key === "ArrowDown") next = (index + 1) % options.length;
      else if (event.key === "ArrowUp") next = (index - 1 + options.length) % options.length;
      else if (event.key === "Home" && index >= 0) next = 0;
      else if (event.key === "End" && index >= 0) next = options.length - 1;
      else if (event.key === "Enter" && event.target === $("#aiModelSearch")) { event.preventDefault(); options[0]?.click(); return; }
      if (next !== undefined && options.length) { event.preventDefault(); options[next].focus(); options[next].scrollIntoView({ block: "nearest" }); $("#aiModelSearch").setAttribute("aria-activedescendant", options[next].id); }
    });
    document.addEventListener("pointerdown", (event) => { if (!$("#aiModelPicker").hidden && !$("#aiModelPicker").contains(event.target) && !$("#aiModelPickerToggle").contains(event.target)) closeModelPicker(); });
    $("#aiProviderAdd").addEventListener("click", () => openProviderEditor());
    $("#aiProvidersRefresh").addEventListener("click", async () => {
      const ownEpoch = epoch;
      if (editingProvider !== null && !await confirmAction("刷新模型目录", "刷新会丢弃当前供应商未保存的编辑（含 Key）。继续刷新？", "刷新")) return;
      if (ownEpoch !== epoch || !authenticated || aiSending || aiMutating || aiLoading || providerSaving || modelSaving || configSaving || providersLoading || configLoading) return;
      await loadProviders();
      if (ownEpoch !== epoch || !authenticated) return;
      if (selected) { try { await reloadSelectionDetail(selected); } catch (error) { if (ownEpoch === epoch) feedback("#aiProvidersStatus", safeMessage(error), "error"); } }
      if (ownEpoch === epoch) updateAIControls();
    });
    $("#aiDefaultModel").addEventListener("change", updateAIControls);
    $("#aiDefaultModelForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!providerCatalog?.writable || aiSending || aiMutating || aiLoading || modelSaving || providerSaving || configSaving || providersLoading || configLoading || !$("#aiDefaultModel").value) return;
      const [provider, model] = JSON.parse($("#aiDefaultModel").value), ownEpoch = epoch;
      providerSaving = true; providerRequest += 1; updateAIControls(); feedback("#aiDefaultStatus", "正在保存默认选择…");
      try { applyCatalog(await request("/ai/model-default", { method: "PATCH", body: { provider, model } })); feedback("#aiDefaultStatus", "默认模型已保存；仅影响新建网页会话。", "success"); }
      catch (error) { if (ownEpoch === epoch) feedback("#aiDefaultStatus", safeMessage(error), "error"); }
      finally { if (ownEpoch === epoch) { providerSaving = false; updateAIControls(); } }
    });
    $("#aiSidebarToggle").addEventListener("click", () => setSidebar(!$("#aiPage").classList.contains("sidebar-open")));
    $("#aiSidebarScrim").addEventListener("click", () => { setSidebar(false); $("#aiSidebarToggle").focus(); });
    $("#aiWelcomeNew").addEventListener("click", () => { setSidebar(true); $("#aiNewName").focus(); });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && $("#aiPage").classList.contains("sidebar-open") && !$("#aiSettingsDialog").open && !$("#confirmDialog").open) { setSidebar(false); $("#aiSidebarToggle").focus(); }
    });
    window.matchMedia("(max-width: 760px)").addEventListener("change", (event) => { setSidebar(false); $(".ai-settings-nav").setAttribute("aria-orientation", event.matches ? "horizontal" : "vertical"); });
    $(".ai-settings-nav").setAttribute("aria-orientation", window.matchMedia("(max-width: 760px)").matches ? "horizontal" : "vertical");
    $("#aiConfigRefresh").addEventListener("click", async () => {
      const ownEpoch = epoch;
      if (aiSending || aiMutating || aiLoading || providerSaving || modelSaving || configSaving || providersLoading || configLoading) return;
      if (!await confirmAction("重新读取配置", "重新读取会丢弃通用及联网与角色中尚未保存的表单修改。", "重新读取")) return;
      if (ownEpoch !== epoch || !authenticated || aiSending || aiMutating || aiLoading || providerSaving || modelSaving || configSaving || providersLoading || configLoading) return;
      await loadConfig();
      if (ownEpoch !== epoch || !authenticated) return;
      if (selected) await openSession(selected, true);
    });
    $("#aiConfigForm").addEventListener("invalid", (event) => {
      const panel = event.target.closest(".ai-settings-panel"); if (panel) setSettingsTab(panel.id === "aiSettingsPanelSearch" ? "search" : "general");
    }, true);
    $("#aiConfigForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!config || configSaving || aiSending || aiMutating || aiLoading || modelSaving || providerSaving || providersLoading || configLoading) return;
      const ownEpoch = epoch;
      let payload;
      try {
        payload = {
          enabled: $("#configEnabled").checked, search: $("#configSearchEnabled").checked, system: $("#configSystem").value,
          temperature: numericInput("#configTemperature", "温度", 0, 2, false, true), top_p: numericInput("#configTopP", "top_p", 0.001, 1, false, true),
          max_tokens: numericInput("#configMaxTokens", "最大 token", 1, Infinity, true, true), history_turns: numericInput("#configHistory", "上下文条数", 1, 50, true),
          timeout: numericInput("#configTimeout", "超时", 1, 300), search_body: jsonObject("#configSearchBody", "现有连接搜索请求体"), presets: jsonObject("#configPresets", "角色预设"),
        };
        configSaving = true; providerRequest += 1; updateAIControls(); feedback("#aiConfigStatus", "正在保存配置…");
        await request("/ai/config", { method: "PATCH", body: payload });
        if (ownEpoch !== epoch || !authenticated) return;
        await loadConfig();
        if (ownEpoch !== epoch || !authenticated) return;
        // Refresh catalog/effective metadata only; no connection or model probes.
        const data = await request("/ai/providers");
        if (ownEpoch !== epoch || !authenticated) return;
        closeProviderEditor(); applyCatalog(data);
        if (selected) await reloadSelectionDetail(selected);
        if (ownEpoch !== epoch || !authenticated) return;
        feedback("#aiConfigStatus", "配置已保存并生效，未调用模型。", "success");
      } catch (error) {
        if (ownEpoch === epoch) { if (/JSON|搜索请求体|角色预设/.test(error.message || "")) setSettingsTab("search"); feedback("#aiConfigStatus", safeMessage(error), "error"); }
      } finally { if (ownEpoch === epoch) { configSaving = false; updateAIControls(); } }
    });
  }
  // ---------------- HMAC 密钥管理 ----------------
  const KEYS_TOKEN_STORAGE = "noti_keys_token_v1";
  let keysToken = "";
  let keysBusy = false;
  let keysEntries = [];

  function keysRestore() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(KEYS_TOKEN_STORAGE) || "null");
      if (saved && typeof saved.token === "string" && Number(saved.expiresAt) > Date.now()) keysToken = saved.token;
    } catch { keysToken = ""; }
  }
  function keysRemember(token, expiresIn) {
    keysToken = token;
    try { sessionStorage.setItem(KEYS_TOKEN_STORAGE, JSON.stringify({ token, expiresAt: Date.now() + Number(expiresIn) * 1000 })); } catch { /* Storage may be disabled. */ }
  }
  const keysHeaders = () => (keysToken ? { "X-Keys-Token": keysToken } : {});
  const keysScopeLabel = (scopes) => (scopes || []).map((s) => (s === "push" ? "推送" : s === "receive" ? "接收" : s)).join(" + ");
  function showKeysLocked() { $("#keysLocked").hidden = false; $("#keysPanel").hidden = true; }
  function showKeysPanel() { $("#keysLocked").hidden = true; $("#keysPanel").hidden = false; }

  async function enterKeys() {
    keysRestore();
    $("#keysUnlockForm").addEventListener("submit", keysUnlock);
    $("#keysCreateForm").addEventListener("submit", keysCreate);
    $("#keysFilterSave").addEventListener("click", saveKeysFilter);
    $("#keysFilterCancel").addEventListener("click", () => $("#keysFilterDialog").close());
    $("#qqEditSave").addEventListener("click", saveQqEdit);
    $("#qqEditCancel").addEventListener("click", () => $("#qqEditDialog").close());
    $("#keysReload").addEventListener("click", () => keysLoad());
    if (keysToken) await keysLoad();
    else showKeysLocked();
  }

  async function keysLoad() {
    try {
      const data = await request("/keys", { headers: keysHeaders() });
      keysEntries = data.keys || [];
      renderKeys();
      showKeysPanel();
      await loadQq();
    } catch (error) {
      if (error.status === 401) {
        keysToken = "";
        showKeysLocked();
        feedback("#keysUnlockStatus", "已过期，请重新输入固定密码。", "error");
        return;
      }
      if (error.status === 503) { $("#keysNotConfigured").hidden = false; showKeysLocked(); return; }
      feedback("#keysListStatus", safeMessage(error), "error");
    }
  }

  function renderKeys() {
    const box = $("#keysList");
    box.replaceChildren();
    if (!keysEntries.length) { empty(box, "还没有密钥", "生成第一条密钥后会立即生效。"); return; }
    const wrap = textNode("div", "", "keys-columns");
    for (const col of [
      { scope: "push", title: "推送 push", hint: "发送 / 入站" },
      { scope: "receive", title: "接收 receive", hint: "设备订阅 / 收件箱" },
    ]) {
      const column = textNode("section", "", "keys-column");
      column.dataset.scope = col.scope;
      const head = textNode("div", "", "keys-column-head");
      head.appendChild(textNode("strong", col.title));
      head.appendChild(textNode("span", col.hint, "small muted"));
      column.appendChild(head);
      const entries = keysEntries.filter((e) => (e.scopes || []).includes(col.scope));
      if (!entries.length) column.appendChild(textNode("p", "暂无密钥（可把卡片拖到这里）", "small muted keys-empty"));
      for (const entry of entries) column.appendChild(keyCard(entry, col.scope));
      column.addEventListener("dragover", (event) => { event.preventDefault(); column.classList.add("drop-hint"); });
      column.addEventListener("dragleave", (event) => { if (!column.contains(event.relatedTarget)) column.classList.remove("drop-hint"); });
      column.addEventListener("drop", (event) => {
        event.preventDefault();
        column.classList.remove("drop-hint");
        const id = event.dataTransfer.getData("text/plain");
        const entry = keysEntries.find((e) => e.id === id);
        if (entry) keysMove(entry, col.scope);
      });
      wrap.appendChild(column);
    }
    box.appendChild(wrap);
  }

  function keyCard(entry, columnScope) {
    const card = textNode("div", "", "key-card");
    card.draggable = true;
    card.addEventListener("dragstart", (event) => {
      event.dataTransfer.setData("text/plain", entry.id);
      event.dataTransfer.effectAllowed = "move";
    });
    const head = textNode("div", "", "key-card-head");
    head.appendChild(textNode("strong", entry.name || entry.id));
    head.appendChild(textNode("span", (entry.scopes || []).length > 1 ? "双用途" : keysScopeLabel(entry.scopes), "scope-badge"));
    card.appendChild(head);
    card.appendChild(textNode("div", `${entry.id} · 来源 ${entry.source} · ${entry.secret_hint}${entry.created ? " · " + entry.created : ""}`, "small muted"));
    const f = entry.filters || {};
    if (Object.keys(f).length) {
      const bits = [];
      if (f.min_level) bits.push("级别 ≥ " + f.min_level);
      if ((f.categories || []).length) bits.push("分类 " + f.categories.join("/"));
      if ((f.muted_sources || []).length) bits.push("屏蔽 " + f.muted_sources.join("/"));
      if (f.enabled === false) bits.push("已关闭");
      card.appendChild(textNode("div", "过滤：" + bits.join(" · "), "small muted"));
    }
    if (!entry.enabled) card.appendChild(textNode("div", "已停用", "small error"));
    const actions = textNode("div", "", "key-actions");
    const other = columnScope === "push" ? "receive" : "push";
    const move = textNode("button", columnScope === "push" ? "移到接收 →" : "← 移到推送", "compact");
    move.type = "button";
    move.addEventListener("click", () => keysMove(entry, other));
    actions.appendChild(move);
    if ((entry.scopes || []).length === 1) {
      const dual = textNode("button", "设为双用途", "compact");
      dual.type = "button";
      dual.addEventListener("click", () => keysMutate(entry.id, { scopes: ["push", "receive"] }));
      actions.appendChild(dual);
    }
    const toggle = textNode("button", entry.enabled ? "停用" : "启用", "compact");
    toggle.type = "button";
    toggle.addEventListener("click", () => keysMutate(entry.id, { enabled: !entry.enabled }));
    const filter = textNode("button", "过滤", "compact");
    filter.type = "button";
    filter.addEventListener("click", () => openKeysFilter(entry));
    actions.appendChild(filter);
    actions.appendChild(toggle);
    const del = textNode("button", "删除", "compact danger");
    del.type = "button";
    del.addEventListener("click", async () => {
      if (await confirmAction("删除密钥", `确定删除 ${entry.id}？使用它的客户端会立即失效。`, "删除")) keysMutate(entry.id, null);
    });
    actions.appendChild(del);
    card.appendChild(actions);
    return card;
  }

  function keysMove(entry, targetScope) {
    const scopes = entry.scopes || [];
    if (scopes.length === 1 && scopes[0] === targetScope) return;
    keysMutate(entry.id, { scopes: [targetScope] });
  }

  let keysFilterEntry = null;
  let keysFilterPath = "";

  function openKeysFilter(entry, path) {
    keysFilterEntry = entry;
    keysFilterPath = path || `/keys/${encodeURIComponent(entry.id)}/filters`;
    const f = entry.filters || {};
    $("#keysFilterTarget").textContent = `${entry.name || entry.id} · ${entry.source || entry.id}`;
    $("#keysFilterLevel").value = f.min_level || "debug";
    fillChecks($("#keysFilterCategories"), knownCategories(f.categories || []), f.categories || []);
    fillChecks($("#keysFilterMuted"), knownSources(f.muted_sources || []), f.muted_sources || []);
    $("#keysFilterEnabled").checked = f.enabled !== false;
    feedback("#keysFilterStatus", "");
    $("#keysFilterDialog").showModal();
  }

  async function saveKeysFilter() {
    if (!keysFilterEntry) return;
    const body = {
      min_level: $("#keysFilterLevel").value,
      categories: checkedValues($("#keysFilterCategories")),
      muted_sources: checkedValues($("#keysFilterMuted")),
      enabled: $("#keysFilterEnabled").checked,
    };
    try {
      await request(keysFilterPath, { method: "PATCH", headers: keysHeaders(), body });
      $("#keysFilterDialog").close();
      await keysLoad();
      feedback("#keysListStatus", "过滤配置已保存，立即生效。", "success");
    } catch (error) {
      feedback("#keysFilterStatus", safeMessage(error), "error");
    }
  }

  function fillChecks(box, values, checked) {
    box.replaceChildren();
    for (const value of values) {
      const label = textNode("label", "", "check-item");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = value;
      cb.checked = checked.includes(value);
      label.appendChild(cb);
      label.appendChild(textNode("span", value));
      box.appendChild(label);
    }
  }

  function checkedValues(box) {
    return [...box.querySelectorAll("input:checked")].map((input) => input.value);
  }

  function knownCategories(extra) {
    const list = new Set([
      "agent/*", "agent/dsh", "agent/zcode", "agent/opencode", "agent/workbuddy",
      "qq", "ci", "alarm", "reminder", "system", "other",
    ]);
    (extra || []).forEach((v) => list.add(v));
    return [...list];
  }

  function knownSources(extra) {
    const list = new Set(["dsh", "zcode", "opencode", "workbuddy", "watch", "watchdog", "remind", "ci"]);
    for (const entry of keysEntries) list.add(entry.source);
    for (const bot of qqBots) {
      list.add(bot.id);
      for (const target of bot.targets || []) list.add(target.id);
    }
    (extra || []).forEach((v) => list.add(v));
    list.delete("");
    return [...list].sort();
  }

  async function keysMutate(id, patch) {
    if (keysBusy) return;
    keysBusy = true;
    try {
      if (patch === null) await request(`/keys/${encodeURIComponent(id)}`, { method: "DELETE", headers: keysHeaders() });
      else await request(`/keys/${encodeURIComponent(id)}`, { method: "PATCH", headers: keysHeaders(), body: patch });
      await keysLoad();
      feedback("#keysListStatus", "已保存，立即生效。", "success");
    } catch (error) {
      feedback("#keysListStatus", safeMessage(error), "error");
    } finally { keysBusy = false; }
  }

  async function keysUnlock(event) {
    event.preventDefault();
    const password = $("#keysPassword").value;
    if (!password) return;
    $("#keysUnlockSubmit").disabled = true;
    try {
      const data = await request("/keys/unlock", { method: "POST", body: { password } });
      keysRemember(data.token, data.expires_in);
      $("#keysPassword").value = "";
      feedback("#keysUnlockStatus", "");
      await keysLoad();
    } catch (error) {
      feedback("#keysUnlockStatus", safeMessage(error), "error");
    } finally { $("#keysUnlockSubmit").disabled = false; }
  }

  async function keysCreate(event) {
    event.preventDefault();
    const name = $("#keysName").value.trim();
    const passphrase = $("#keysPassphrase").value;
    const scopes = $("#keysScope").value.split(",").filter(Boolean);
    if (!name) { feedback("#keysCreateStatus", "请输入名称", "error"); $("#keysName").focus(); return; }
    if (passphrase.length < 6 || !/^[A-Za-z0-9]+$/.test(passphrase)) {
      feedback("#keysCreateStatus", "口令至少 6 位，且只允许字母和数字", "error");
      $("#keysPassphrase").focus();
      return;
    }
    $("#keysCreateSubmit").disabled = true;
    try {
      const data = await request("/keys", { method: "POST", headers: keysHeaders(), body: { name, scopes, passphrase } });
      $("#keysPassphrase").value = "";
      $("#keysName").value = "";
      const box = $("#keysNewSecret");
      box.hidden = false;
      box.textContent = `新密钥 ${data.key.id}（只显示一次）：${data.secret}`;
      feedback("#keysCreateStatus", "已写入并立即生效。", "success");
      await keysLoad();
    } catch (error) {
      feedback("#keysCreateStatus", safeMessage(error), "error");
    } finally { $("#keysCreateSubmit").disabled = false; }
  }

  // ---------------- QQ 机器人（双端） ----------------
  let qqBots = [];
  let qqEditContext = null;

  async function loadQq() {
    try {
      const data = await request("/qq", { headers: keysHeaders() });
      qqBots = data.bots || [];
      renderQq();
    } catch (error) {
      feedback("#qqStatus", safeMessage(error), "error");
    }
  }

  function filterSummary(f) {
    const bits = [];
    if (f.min_level) bits.push("级别 ≥ " + f.min_level);
    if ((f.categories || []).length) bits.push("分类 " + f.categories.join("/"));
    if ((f.muted_sources || []).length) bits.push("屏蔽 " + f.muted_sources.join("/"));
    if (f.enabled === false) bits.push("已关闭");
    return bits.join(" · ");
  }

  function renderQq() {
    const box = $("#qqBots");
    box.replaceChildren();
    const addBot = textNode("button", "新建机器人", "compact primary");
    addBot.type = "button";
    addBot.addEventListener("click", () => openQqEdit("new-bot", { id: "", remark: "" }, null));
    if (!qqBots.length) {
      empty(box, "还没有 QQ 机器人", "点下方「新建机器人」写入 config.yaml。");
      box.appendChild(addBot);
      return;
    }
    for (const bot of qqBots) {
      const card = textNode("div", "", "key-card");
      const head = textNode("div", "", "key-card-head");
      head.appendChild(textNode("strong", bot.remark || bot.id));
      head.appendChild(textNode("span", "双端", "scope-badge"));
      card.appendChild(head);
      card.appendChild(textNode("div", `${bot.id} · app_id ${bot.app_id || "未配置"} · ${bot.has_secret ? "secret 已配置" : "无 secret"} · ${bot.api_base}`, "small muted"));
      for (const target of bot.targets) {
        const row = textNode("div", "", "qq-target");
        row.appendChild(textNode("div", `${target.remark || target.id} · ${target.id} · msg_type ${target.msg_type}${target.enabled ? "" : " · 已停用"}`, "small"));
        row.appendChild(textNode("div", `openid ${target.user_openid || target.group_openid || target.channel_id || "未配置"} · 限速 ${target.rate_per_minute ?? "默认"} 条/分`, "small muted"));
        if (Object.keys(target.filters || {}).length) row.appendChild(textNode("div", "过滤：" + filterSummary(target.filters), "small muted"));
        const actions = textNode("div", "", "key-actions");
        const edit = textNode("button", "编辑", "compact");
        edit.type = "button";
        edit.addEventListener("click", () => openQqEdit("target", bot, target));
        actions.appendChild(edit);
        const filter = textNode("button", "过滤", "compact");
        filter.type = "button";
        filter.addEventListener("click", () => openKeysFilter(
          { id: target.id, name: target.remark || target.id, source: "target:" + target.id, filters: target.filters || {} },
          `/qq/targets/${encodeURIComponent(target.id)}/filters`,
        ));
        actions.appendChild(filter);
        const del = textNode("button", "删除", "compact danger");
        del.type = "button";
        del.addEventListener("click", async () => {
          if (await confirmAction("删除目标", `确定从 config.yaml 删除 ${target.id}？`, "删除")) {
            qqDelete(`/qq/targets/${encodeURIComponent(target.id)}`);
          }
        });
        actions.appendChild(del);
        row.appendChild(actions);
        card.appendChild(row);
      }
      const botActions = textNode("div", "", "key-actions");
      const editBot = textNode("button", "编辑机器人配置", "compact");
      editBot.type = "button";
      editBot.addEventListener("click", () => openQqEdit("bot", bot, null));
      botActions.appendChild(editBot);
      const addTarget = textNode("button", "新建目标", "compact");
      addTarget.type = "button";
      addTarget.addEventListener("click", () => openQqEdit("new-target", bot, { id: "", remark: "" }));
      botActions.appendChild(addTarget);
      const delBot = textNode("button", "删除机器人", "compact danger");
      delBot.type = "button";
      delBot.addEventListener("click", async () => {
        if (await confirmAction("删除机器人", `确定从 config.yaml 删除 ${bot.id}？其目标一并删除。`, "删除")) {
          qqDelete(`/qq/bots/${encodeURIComponent(bot.id)}`);
        }
      });
      botActions.appendChild(delBot);
      card.appendChild(botActions);
      box.appendChild(card);
    }
    box.appendChild(addBot);
  }

  async function qqDelete(path) {
    try {
      await request(path, { method: "DELETE", headers: keysHeaders() });
      feedback("#qqStatus", "已删除，重启网关后生效。", "success");
      await loadQq();
    } catch (error) {
      feedback("#qqStatus", safeMessage(error), "error");
    }
  }

  function openQqEdit(kind, bot, target) {
    qqEditContext = { kind, bot, target };
    const isBot = kind === "bot" || kind === "new-bot";
    const isNew = kind === "new-bot" || kind === "new-target";
    $("#qqEditTitle").textContent = isNew ? (isBot ? "新建机器人" : "新建目标") : (isBot ? "编辑机器人" : "编辑目标");
    $("#qqEditTarget").textContent = isNew
      ? "写入 config.yaml 后需重启网关"
      : (isBot ? bot.id : `${bot.id} / ${target.id}`);
    const box = $("#qqEditFields");
    box.replaceChildren();
    const add = (key, label, value, type = "text") => {
      const wrap = textNode("div", "", "field");
      const lab = textNode("label", label);
      lab.htmlFor = "qqf-" + key;
      const input = document.createElement("input");
      input.id = "qqf-" + key;
      input.type = type;
      if (value !== undefined && value !== null) input.value = String(value);
      wrap.appendChild(lab);
      wrap.appendChild(input);
      box.appendChild(wrap);
    };
    if (isBot) {
      if (isNew) add("id", "机器人 id", "");
      add("remark", "备注", bot.remark);
      add("app_id", isNew ? "App ID" : "App ID（留空保留）", "");
      add("client_secret", isNew ? "Client Secret" : "Client Secret（留空保留）", "", "password");
      add("api_base", "API Base", bot.api_base || "https://api.bot.qq.com");
    } else {
      if (isNew) add("id", "目标 id（如 qq:phone）", "");
      add("remark", "备注", target.remark);
      add("user_openid", "用户 openid（单聊）", "");
      add("group_openid", "群 openid", "");
      add("msg_type", "消息类型", target.msg_type ?? 0, "number");
      add("rate_per_minute", "每分钟上限", target.rate_per_minute, "number");
    }
    feedback("#qqEditStatus", "");
    $("#qqEditDialog").showModal();
  }

  async function saveQqEdit() {
    const ctx = qqEditContext;
    if (!ctx) return;
    const body = {};
    $("#qqEditFields").querySelectorAll("input").forEach((input) => {
      if (input.value === "") return;
      const key = input.id.replace("qqf-", "");
      body[key] = input.type === "number" ? Number(input.value) : input.value;
    });
    let path;
    let method = "PATCH";
    if (ctx.kind === "new-bot") { path = "/qq/bots"; method = "POST"; }
    else if (ctx.kind === "new-target") { path = `/qq/bots/${encodeURIComponent(ctx.bot.id)}/targets`; method = "POST"; }
    else if (ctx.kind === "bot") path = `/qq/bots/${encodeURIComponent(ctx.bot.id)}`;
    else path = `/qq/targets/${encodeURIComponent(ctx.target.id)}`;
    if (method === "POST" && !body.id) { feedback("#qqEditStatus", "请填写 id", "error"); return; }
    if (ctx.kind === "new-bot" && (!body.app_id || !body.client_secret)) {
      feedback("#qqEditStatus", "新建机器人需要 App ID 与 Client Secret", "error");
      return;
    }
    try {
      const data = await request(path, { method, headers: keysHeaders(), body });
      $("#qqEditDialog").close();
      feedback("#qqStatus", data.restart_required ? "已写入 config.yaml，重启网关后生效。" : "已保存。", "success");
      await loadQq();
    } catch (error) {
      feedback("#qqEditStatus", safeMessage(error), "error");
    }
  }

  document.body.classList.add("page-" + page);
  $("#aiSettingsSession").append($("#aiSessionSettings"));
  $("#aiSessionSettings").hidden = false;
  setSidebar(false);
  document.querySelectorAll(".gate-nav [data-page]").forEach((link) => { if (link.dataset.page === page) link.setAttribute("aria-current", "page"); });
  document.title = `${{ overview: "总览", reminders: "提醒管理", ai: "AI 工作区", keys: "密钥管理" }[page]} · NotiGateway`;
  window.addEventListener("pagehide", () => {
    epoch += 1;
    authenticated = false;
    sessionToken = ""; sessionDeadline = 0;
    clearTimeout(sessionTimer); sessionTimer = null;
    clearPrivateData();
    $("#main").hidden = true;
    $("#logout").hidden = true;
    $("#loginPanel").hidden = true;
    $("#sessionError").hidden = true;
    $("#sessionLoading").hidden = false;
  });
  window.addEventListener("pageshow", (event) => { if (event.persisted) void checkSession(); });
  document.addEventListener("visibilitychange", checkDeadline);
  window.addEventListener("focus", checkDeadline);
  bindEvents();
  checkSession();
})();
