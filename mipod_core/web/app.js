(() => {
  "use strict";

  const API = Object.freeze({
    login: "/api/login",
    session: "/api/session",
    logout: "/api/logout",
    devices: "/api/devices",
  });
  const MAX_DEVICES = 500;
  const NAME_MAX = 80;
  const MAX_TIMEOUT_MS = 2147483647;
  const TYPE_LABELS = Object.freeze({ speaker: "喇叭", light: "燈光", other: "其他" });
  const STATUS_LABELS = Object.freeze({ unconfigured: "未設定" });

  // The server is authoritative; this only gives earlier feedback. Without
  // Unicode property escapes, fall back to explicit code point ranges (written
  // as numbers so no raw line-separator characters appear in this source).
  const FALLBACK_FORBIDDEN_RANGES = [
    [0x0000, 0x001f],
    [0x007f, 0x009f],
    [0x200b, 0x200f],
    [0x2028, 0x202e],
    [0x2060, 0x2064],
    [0xfeff, 0xfeff],
  ];
  let forbiddenNameChars;
  try {
    forbiddenNameChars = new RegExp("[\\p{Cc}\\p{Cf}\\p{Cs}\\p{Cn}]", "u");
  } catch (_error) {
    forbiddenNameChars = {
      test(text) {
        for (const ch of String(text)) {
          const code = ch.codePointAt(0);
          if (FALLBACK_FORBIDDEN_RANGES.some(([low, high]) => code >= low && code <= high)) {
            return true;
          }
        }
        return false;
      },
    };
  }

  let timeFormat = null;
  try {
    timeFormat = new Intl.DateTimeFormat("zh-TW", { dateStyle: "medium", timeStyle: "short" });
  } catch (_error) {
    timeFormat = null;
  }
  let collator = null;
  try {
    collator = new Intl.Collator("zh-Hant");
  } catch (_error) {
    collator = null;
  }

  const $ = (id) => document.getElementById(id);
  const els = {
    views: {
      loading: $("view-loading"),
      error: $("view-error"),
      login: $("view-login"),
      app: $("view-app"),
    },
    sessionBar: $("session-bar"),
    sessionInfo: $("session-info"),
    logoutButton: $("logout-button"),
    errorTitle: $("error-title"),
    bootErrorText: $("boot-error-text"),
    bootRetry: $("boot-retry"),
    loginTitle: $("login-title"),
    loginNotice: $("login-notice"),
    loginForm: $("login-form"),
    loginPassword: $("login-password"),
    loginShow: $("login-show"),
    loginError: $("login-error"),
    loginSubmit: $("login-submit"),
    appAlert: $("app-alert"),
    appStatus: $("app-status"),
    createTitle: $("create-title"),
    createForm: $("create-form"),
    createName: $("create-name"),
    createType: $("create-type"),
    createError: $("create-error"),
    createSubmit: $("create-submit"),
    listTitle: $("list-title"),
    deviceCount: $("device-count"),
    refreshButton: $("refresh-button"),
    listStatus: $("list-status"),
    deviceList: $("device-list"),
    editDialog: $("edit-dialog"),
    editForm: $("edit-form"),
    editId: $("edit-id"),
    editName: $("edit-name"),
    editType: $("edit-type"),
    editError: $("edit-error"),
    editCancel: $("edit-cancel"),
    editSave: $("edit-save"),
    editGoneClose: $("edit-gone-close"),
    editConflictRetry: $("edit-conflict-retry"),
    editConflictAdopt: $("edit-conflict-adopt"),
    deleteDialog: $("delete-dialog"),
    deleteText: $("delete-text"),
    deleteError: $("delete-error"),
    deleteCancel: $("delete-cancel"),
    deleteConfirm: $("delete-confirm"),
  };
  const editPanel = {
    root: $("edit-conflict"),
    title: $("edit-conflict-title"),
    text: $("edit-conflict-text"),
    data: $("edit-conflict-data"),
  };
  const deletePanel = {
    root: $("delete-conflict"),
    title: $("delete-conflict-title"),
    text: $("delete-conflict-text"),
    data: $("delete-conflict-data"),
  };

  const state = {
    view: "loading",
    csrf: null,
    expiresAtMs: null,
    devices: [],
    loadSeq: 0,
    expiryTimer: null,
    statusTimer: null,
    lockoutTimer: null,
    loginBusy: false,
    loginLocked: false,
    createBusy: false,
    logoutBusy: false,
  };
  const edit = { device: null, latest: null, gone: false, busy: false };
  const del = { device: null, conflict: false, busy: false, label: "刪除" };

  class ApiError extends Error {
    constructor(status, code, retryAfter) {
      super(code || "error");
      this.name = "ApiError";
      this.status = status;
      this.code = code || "";
      this.retryAfter = retryAfter || null;
      this.sessionLost = false;
    }
  }

  // ---------------------------------------------------------------- helpers

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined) {
      node.textContent = text;
    }
    return node;
  }

  function setMessage(node, text) {
    node.textContent = text || "";
  }

  function isKnownType(type) {
    return Object.prototype.hasOwnProperty.call(TYPE_LABELS, type);
  }

  function typeLabel(type) {
    return isKnownType(type) ? TYPE_LABELS[type] : "未知";
  }

  function statusLabel(status) {
    return Object.prototype.hasOwnProperty.call(STATUS_LABELS, status) ? STATUS_LABELS[status] : "未知";
  }

  function formatTime(ms) {
    try {
      return timeFormat ? timeFormat.format(new Date(ms)) : new Date(ms).toLocaleString();
    } catch (_error) {
      return "";
    }
  }

  function devicePath(id) {
    return `${API.devices}/${encodeURIComponent(id)}`;
  }

  function setBusy(button, busy, label) {
    button.textContent = label;
    if (busy) {
      button.setAttribute("aria-disabled", "true");
    } else {
      button.removeAttribute("aria-disabled");
    }
  }

  function isDisabled(button) {
    return button.getAttribute("aria-disabled") === "true";
  }

  function openDialog(dialog) {
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else {
      dialog.setAttribute("open", "");
    }
  }

  function closeDialog(dialog) {
    if (typeof dialog.close === "function") {
      if (dialog.open) {
        dialog.close();
      }
    } else {
      dialog.removeAttribute("open");
    }
  }

  function announce(text) {
    clearTimeout(state.statusTimer);
    setMessage(els.appStatus, text);
    state.statusTimer = setTimeout(() => setMessage(els.appStatus, ""), 8000);
  }

  function setFieldError(input, node, message) {
    setMessage(node, message);
    if (message) {
      input.setAttribute("aria-invalid", "true");
    } else {
      input.removeAttribute("aria-invalid");
    }
  }

  // ---------------------------------------------------------------- API

  async function request(method, path, options = {}) {
    const headers = { Accept: "application/json" };
    const init = {
      method,
      headers,
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error",
      referrerPolicy: "no-referrer",
    };
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.json);
    }
    if (options.csrf) {
      headers["X-CSRF-Token"] = state.csrf || "";
    }
    if (options.version !== undefined) {
      headers["If-Match"] = `"${options.version}"`;
    }

    let response;
    try {
      response = await fetch(path, init);
    } catch (_error) {
      throw new ApiError(0, "network");
    }

    let data = null;
    if (response.status !== 204) {
      try {
        data = await response.json();
      } catch (_error) {
        data = null;
      }
    }
    if (!response.ok) {
      const code = data && typeof data === "object" && typeof data.error === "string" ? data.error : "";
      const retry = Number.parseInt(response.headers.get("Retry-After") || "", 10);
      throw new ApiError(response.status, code, Number.isFinite(retry) && retry > 0 ? retry : null);
    }
    return { status: response.status, data };
  }

  // Authenticated call: a 401 ends the session; a 403 on a write refreshes the
  // CSRF token so the user can try again.
  async function authed(method, path, options = {}) {
    const write = method !== "GET";
    try {
      return await request(method, path, { ...options, csrf: write });
    } catch (error) {
      if (error instanceof ApiError) {
        if (error.status === 401) {
          error.sessionLost = true;
          sessionLost();
        } else if (error.status === 403 && write) {
          refreshSession().catch((refreshError) => {
            if (refreshError instanceof ApiError && refreshError.status === 401) {
              sessionLost();
            }
          });
        }
      }
      throw error;
    }
  }

  function errorMessage(error, context) {
    if (!(error instanceof ApiError)) {
      return "發生未預期的錯誤，請重新整理頁面後再試。";
    }
    const { status, code } = error;
    if (status === 0) {
      return "無法連線到 Core。請確認服務正在執行、網路正常後再試。";
    }
    if (code === "invalid_credentials") {
      return "密碼不正確。";
    }
    if (status === 429 || code === "rate_limited") {
      const seconds = Math.min(error.retryAfter || 60, 3600);
      return `登入嘗試次數過多，請等待約 ${seconds} 秒後再試。`;
    }
    if (status === 403) {
      if (context === "login") {
        return "伺服器拒絕了登入請求。請使用管理者設定的網址（Host 與 Origin 必須相符）開啟此頁面。";
      }
      if (context === "boot") {
        return "伺服器拒絕了這個網址（Host 不符）。請使用管理者設定的網址開啟此頁面。";
      }
      return "伺服器拒絕了這個操作（安全驗證或來源不符）。已重新取得驗證資料，請再試一次；若持續發生，請重新整理頁面。";
    }
    if (status === 401) {
      return "工作階段已到期或已失效，請重新登入。";
    }
    if (code === "capacity_reached") {
      return `設備紀錄已達上限 ${MAX_DEVICES} 筆，請先刪除不需要的紀錄。`;
    }
    if (status === 404 || code === "not_found") {
      return "找不到這筆設備，可能已被刪除。";
    }
    if (status === 413 || code === "request_too_large") {
      return "送出的資料太大。";
    }
    if (status === 415 || code === "unsupported_media_type" || code === "invalid_json") {
      return "送出的資料格式不正確，請重新整理頁面後再試。";
    }
    if (code === "invalid_if_match" || status === 428 || code === "precondition_required") {
      return "版本資訊缺失或無效，請重新整理清單後再試。";
    }
    if (status === 400 || code === "invalid_request") {
      return "伺服器拒絕了這筆資料，請檢查名稱與類型後再試。";
    }
    if (status >= 500) {
      return "伺服器發生錯誤，請稍後再試。";
    }
    return `操作失敗（HTTP ${status}）。`;
  }

  // ---------------------------------------------------------------- device data

  function normalizeDevice(raw) {
    if (!raw || typeof raw !== "object") {
      return null;
    }
    const { id, name, type, version, status } = raw;
    if (
      typeof id !== "string" ||
      !id ||
      typeof name !== "string" ||
      typeof type !== "string" ||
      !Number.isSafeInteger(version) ||
      version < 1
    ) {
      return null;
    }
    return {
      id,
      name,
      type,
      version,
      status: typeof status === "string" ? status : "",
      observed: raw.observation_source != null || raw.observed_at != null,
    };
  }

  function replaceDevice(device) {
    const index = state.devices.findIndex((item) => item.id === device.id);
    if (index >= 0) {
      state.devices[index] = device;
    } else {
      state.devices.push(device);
    }
  }

  function removeDevice(id) {
    state.devices = state.devices.filter((item) => item.id !== id);
  }

  function compareDevices(a, b) {
    const byName = collator ? collator.compare(a.name, b.name) : a.name.localeCompare(b.name);
    if (byName !== 0) {
      return byName;
    }
    return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
  }

  function normalizeNameLoose(raw) {
    return raw.normalize("NFC").trim();
  }

  function validateName(raw) {
    const text = String(raw);
    if (forbiddenNameChars.test(text) || forbiddenNameChars.test(text.normalize("NFC"))) {
      return { ok: false, message: "名稱不可包含控制字元、格式字元或未定義字元。" };
    }
    const value = normalizeNameLoose(text);
    if (forbiddenNameChars.test(value)) {
      return { ok: false, message: "名稱不可包含控制字元、格式字元或未定義字元。" };
    }
    if (value.length === 0) {
      return { ok: false, message: "請輸入設備名稱。" };
    }
    const length = Array.from(value).length;
    if (length > NAME_MAX) {
      return { ok: false, message: `名稱最多 ${NAME_MAX} 個字元（目前 ${length} 個）。` };
    }
    return { ok: true, value };
  }

  // ---------------------------------------------------------------- rendering

  function showView(name) {
    state.view = name;
    for (const [key, node] of Object.entries(els.views)) {
      node.hidden = key !== name;
    }
    els.sessionBar.hidden = name !== "app";
  }

  function addMeta(list, label, value, className) {
    list.append(el("dt", "", label));
    const dd = el("dd", className || "");
    if (typeof value === "string") {
      dd.textContent = value;
    } else {
      dd.append(value);
    }
    list.append(dd);
  }

  function actionButton(action, label, accessibleName) {
    const button = el("button", "btn btn-small", label);
    button.type = "button";
    button.dataset.action = action;
    button.setAttribute("aria-label", accessibleName);
    return button;
  }

  function createCard(device) {
    const item = el("li", "device-card");
    item.dataset.id = device.id;
    item.append(el("h3", "device-name", device.name));

    const meta = el("dl", "meta");
    addMeta(meta, "類型", typeLabel(device.type));
    addMeta(meta, "狀態", el("span", "badge", statusLabel(device.status)));
    addMeta(meta, "觀測", device.observed ? "未知" : "無");
    addMeta(meta, "版本", String(device.version));
    addMeta(meta, "ID", el("code", "", device.id));
    item.append(meta);

    const actions = el("div", "card-actions");
    actions.append(
      actionButton("edit", "編輯", `編輯「${device.name}」`),
      actionButton("delete", "刪除", `刪除「${device.name}」`)
    );
    item.append(actions);
    return item;
  }

  function renderDevices() {
    const sorted = [...state.devices].sort(compareDevices);
    els.deviceList.replaceChildren(...sorted.map(createCard));
    els.deviceCount.textContent = `備註 ${sorted.length} / ${MAX_DEVICES} 筆`;
    setMessage(els.listStatus, sorted.length ? "" : "尚無其他設備備註；不影響上方兩台音響。");
  }

  function clearDeviceView() {
    els.deviceList.replaceChildren();
    els.deviceCount.textContent = "";
    setMessage(els.listStatus, "");
  }

  function focusDevice(id, action) {
    const item = Array.from(els.deviceList.children).find((node) => node.dataset.id === id);
    const target = item ? item.querySelector(`button[data-action="${action}"]`) : null;
    (target || els.listTitle).focus();
  }

  function fillData(list, device) {
    list.replaceChildren();
    const rows = [
      ["名稱", device.name],
      ["類型", typeLabel(device.type)],
      ["版本", String(device.version)],
    ];
    for (const [label, value] of rows) {
      list.append(el("dt", "", label), el("dd", "", value));
    }
  }

  function showPanel(panel, { title, text, device }) {
    if (title !== undefined) {
      panel.title.textContent = title;
    }
    panel.text.textContent = text;
    if (device) {
      fillData(panel.data, device);
      panel.data.hidden = false;
    } else {
      panel.data.replaceChildren();
      panel.data.hidden = true;
    }
    panel.root.hidden = false;
    panel.root.focus();
  }

  // ---------------------------------------------------------------- session

  function applySession(data) {
    if (
      !data ||
      typeof data.csrf_token !== "string" ||
      !data.csrf_token ||
      typeof data.expires_at !== "number" ||
      !Number.isFinite(data.expires_at)
    ) {
      throw new ApiError(502, "bad_response");
    }
    state.csrf = data.csrf_token;
    // expires_at is a Unix timestamp; accept seconds or milliseconds.
    state.expiresAtMs = data.expires_at < 1e11 ? data.expires_at * 1000 : data.expires_at;
    const formatted = formatTime(state.expiresAtMs);
    els.sessionInfo.textContent = formatted ? `工作階段到期：${formatted}` : "";
    scheduleExpiryCheck();
  }

  async function refreshSession() {
    const { data } = await request("GET", API.session);
    applySession(data);
  }

  function scheduleExpiryCheck() {
    clearTimeout(state.expiryTimer);
    if (state.expiresAtMs === null) {
      return;
    }
    const delay = Math.min(Math.max(state.expiresAtMs - Date.now(), 0) + 1000, MAX_TIMEOUT_MS);
    state.expiryTimer = setTimeout(checkSession, delay);
  }

  // The device clock may be skewed, so the server decides whether the session
  // really ended; a still-valid answer is not re-armed to avoid a polling loop.
  async function checkSession() {
    if (state.view !== "app") {
      return;
    }
    try {
      await request("GET", API.session);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        sessionLost();
      }
    }
  }

  function enterLogin(notice, options = {}) {
    clearTimeout(state.expiryTimer);
    state.csrf = null;
    state.expiresAtMs = null;
    state.devices = [];
    state.loadSeq += 1;
    closeDialog(els.editDialog);
    closeDialog(els.deleteDialog);
    clearDeviceView();
    setMessage(els.appAlert, "");
    setMessage(els.appStatus, "");
    if (options.clearDrafts) {
      els.createName.value = "";
      setFieldError(els.createName, els.createError, "");
    }
    state.recordsEpoch = (state.recordsEpoch || 0) + 1;
    lightsAt = 0;
    $("native-stereo-notice").hidden = true;
    $("native-stereo-notice").textContent = "";
    $("stereo-notice").hidden = true;
    $("stereo-notice").textContent = "";
    document.querySelectorAll('[data-light]').forEach(button => { button.disabled = true; delete button.dataset.on; });
    $('light-calibration').hidden = true;
    $('light-calibration-actions').replaceChildren();
    resetMusic();
    nightReset();
    resetFeatures();
    volumeAvailable = false; volumeDirty = false; volumeNeedsRefresh = false;
    $("volume-input").value = ""; $("volume-status").textContent = "正在讀取音量…";
    $("volume-message").textContent = ""; volumeControls();
    for (const card of document.querySelectorAll('mipod-ledger,mipod-conversations')) {
      card._available = false;
      card.shadowRoot?.querySelectorAll('dialog[open]').forEach(dialog => dialog.close());
      if (card._controls) card._controls();
    }
    document.title = "登入 · MiSound";
    showView("login");
    setMessage(els.loginNotice, notice || "");
    setMessage(els.loginError, "");
    els.loginPassword.removeAttribute("aria-invalid");
    els.loginPassword.value = "";
    els.loginPassword.type = "password";
    els.loginShow.checked = false;
    updateLoginButton();
    els.loginPassword.focus();
  }

  function sessionLost() {
    if (state.view === "login") {
      return;
    }
    const lostEdit = els.editDialog.open && !edit.gone;
    enterLogin(
      lostEdit
        ? "工作階段已到期或已失效，請重新登入。尚未儲存的編輯內容需要重新輸入。"
        : "工作階段已到期或已失效，請重新登入。"
    );
  }

  function updateLoginButton() {
    const disabled = state.loginBusy || state.loginLocked;
    setBusy(els.loginSubmit, disabled, state.loginBusy ? "登入中…" : "登入");
  }

  function startLockout(seconds) {
    clearTimeout(state.lockoutTimer);
    state.loginLocked = true;
    state.lockoutTimer = setTimeout(() => {
      state.loginLocked = false;
      updateLoginButton();
      setMessage(els.loginError, "");
      setMessage(els.loginNotice, "現在可以再試一次了。");
    }, Math.min(seconds, 3600) * 1000);
  }

  async function onLogin(event) {
    event.preventDefault();
    if (state.loginBusy || state.loginLocked) {
      return;
    }
    setMessage(els.loginError, "");
    setMessage(els.loginNotice, "");
    els.loginPassword.removeAttribute("aria-invalid");

    const password = els.loginPassword.value;
    if (!password) {
      setMessage(els.loginError, "請輸入密碼。");
      els.loginPassword.setAttribute("aria-invalid", "true");
      els.loginPassword.focus();
      return;
    }

    state.loginBusy = true;
    updateLoginButton();
    try {
      const { data } = await request("POST", API.login, { json: { password } });
      applySession(data);
      els.loginPassword.value = "";
      showApp(true);
      await loadDevices();
    } catch (error) {
      if (error instanceof ApiError && error.status === 429) {
        startLockout(error.retryAfter || 60);
      }
      setMessage(els.loginError, errorMessage(error, "login"));
      els.loginPassword.setAttribute("aria-invalid", "true");
      els.loginPassword.focus();
      els.loginPassword.select();
    } finally {
      state.loginBusy = false;
      updateLoginButton();
    }
  }

  async function onLogout() {
    if (state.logoutBusy) {
      return;
    }
    state.logoutBusy = true;
    setBusy(els.logoutButton, true, "登出中…");
    try {
      await request("POST", API.logout, { csrf: true });
      enterLogin("您已登出。", { clearDrafts: true });
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        enterLogin("您已登出。", { clearDrafts: true });
      } else {
        setMessage(els.appAlert, `登出失敗：${errorMessage(error)}`);
        if (error instanceof ApiError && error.status === 403) {
          refreshSession().catch(() => {});
        }
      }
    } finally {
      state.logoutBusy = false;
      setBusy(els.logoutButton, false, "登出");
    }
  }

  // Stable page containers preserve unsent forms while links provide history
  // and bookmarkable routes. No control commands are issued by navigation.
  function selectPage(moveFocus = false) {
    const requested = location.hash.slice(2);
    const pages = [...document.querySelectorAll('[data-page]')];
    const page = pages.find(item => location.hash.startsWith('#/') && item.dataset.page === requested) || pages[0];
    const key = page.dataset.page;
    if (location.hash !== `#/${key}`) history.replaceState(null, '', `#/${key}`);
    for (const item of pages) item.hidden = item !== page;
    for (const link of document.querySelectorAll('[data-page-link]')) {
      if (link.dataset.pageLink === key) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    document.title = `${page.querySelector('.page-title').textContent} · MiSound`;
    if (moveFocus && state.view === 'app') {
      page.querySelector('.page-title').focus();
      window.scrollTo(0, 0);
    }
  }
  window.addEventListener('hashchange', () => {
    if (state.view === 'app') selectPage(true);
  });

  function showApp(moveFocus) {
    showView("app");
    selectPage(moveFocus);
    void loadStereo();
    void loadNativeStereo();
    void loadPlayer();
    void loadMusicQueue();
    loadAlarms();
    loadAutomation();
    setMessage(els.appAlert, "");

  }

  // ---------------------------------------------------------------- device list

  async function loadDevices() {
    const seq = ++state.loadSeq;
    setMessage(els.appAlert, "");
    setMessage(els.listStatus, "正在載入設備清單…");
    els.deviceList.setAttribute("aria-busy", "true");
    setBusy(els.refreshButton, true, "重新整理");
    try {
      const { data } = await authed("GET", API.devices);
      if (seq !== state.loadSeq) {
        return;
      }
      if (!Array.isArray(data)) {
        throw new ApiError(502, "bad_response");
      }
      state.devices = data.map(normalizeDevice).filter(Boolean);
      renderDevices();
    } catch (error) {
      if (seq !== state.loadSeq || (error && error.sessionLost)) {
        return;
      }
      setMessage(
        els.listStatus,
        `無法載入設備清單：${errorMessage(error)} 請按「重新整理」再試。` +
          (state.devices.length ? "目前顯示的是先前載入的資料。" : "")
      );
    } finally {
      if (seq === state.loadSeq) {
        els.deviceList.removeAttribute("aria-busy");
        setBusy(els.refreshButton, false, "重新整理");
      }
    }
  }

  function onListClick(event) {
    const target = event.target instanceof Element ? event.target : null;
    const button = target ? target.closest("button[data-action]") : null;
    const item = button ? button.closest("li[data-id]") : null;
    if (!button || !item) {
      return;
    }
    const device = state.devices.find((entry) => entry.id === item.dataset.id);
    if (!device) {
      return;
    }
    if (button.dataset.action === "edit") {
      openEdit(device);
    } else if (button.dataset.action === "delete") {
      openDelete(device);
    }
  }

  async function onCreate(event) {
    event.preventDefault();
    if (state.createBusy) {
      return;
    }
    setFieldError(els.createName, els.createError, "");
    setMessage(els.appAlert, "");

    const check = validateName(els.createName.value);
    if (!check.ok) {
      setFieldError(els.createName, els.createError, check.message);
      els.createName.focus();
      return;
    }
    if (state.devices.length >= MAX_DEVICES) {
      setMessage(els.createError, errorMessage(new ApiError(409, "capacity_reached")));
      return;
    }
    const type = els.createType.value;
    if (!isKnownType(type)) {
      setMessage(els.createError, "請選擇設備類型。");
      els.createType.focus();
      return;
    }

    state.createBusy = true;
    setBusy(els.createSubmit, true, "新增中…");
    try {
      const { data } = await authed("POST", API.devices, { json: { name: check.value, type } });
      const device = normalizeDevice(data);
      els.createName.value = "";
      if (device) {
        replaceDevice(device);
        renderDevices();
        announce(`已新增「${device.name}」。`);
      } else {
        announce("已新增設備，正在重新載入清單。");
        await loadDevices();
      }
      els.createName.focus();
    } catch (error) {
      if (error && error.sessionLost) {
        return;
      }
      setMessage(els.createError, errorMessage(error));
    } finally {
      state.createBusy = false;
      setBusy(els.createSubmit, false, "新增");
    }
  }

  // ---------------------------------------------------------------- edit

  function openEdit(device) {
    edit.device = device;
    edit.latest = null;
    edit.gone = false;
    edit.busy = false;
    els.editId.textContent = device.id;
    els.editName.value = device.name;
    els.editType.value = device.type;
    setFieldError(els.editName, els.editError, "");
    resetEditPanel();
    openDialog(els.editDialog);
    els.editName.focus();
  }

  function resetEditPanel() {
    editPanel.root.hidden = true;
    els.editSave.hidden = false;
    els.editConflictRetry.hidden = false;
    els.editConflictAdopt.hidden = false;
    els.editGoneClose.hidden = true;
  }

  async function saveEdit() {
    if (edit.busy || !edit.device) {
      return;
    }
    setFieldError(els.editName, els.editError, "");

    const check = validateName(els.editName.value);
    if (!check.ok) {
      setFieldError(els.editName, els.editError, check.message);
      els.editName.focus();
      return;
    }
    const type = els.editType.value;
    if (!isKnownType(type)) {
      setMessage(els.editError, "請選擇設備類型。");
      els.editType.focus();
      return;
    }

    // Only fields the person actually changed are sent, so a concurrent edit to
    // another field is not overwritten with stale form contents.
    const base = edit.latest || edit.device;
    const changes = {};
    if (check.value !== base.name) {
      changes.name = check.value;
    }
    if (type !== base.type) {
      changes.type = type;
    }
    if (Object.keys(changes).length === 0) {
      if (edit.latest) {
        const latest = edit.latest;
        replaceDevice(latest);
        renderDevices();
        closeDialog(els.editDialog);
        announce(`「${latest.name}」在伺服器上的內容已與您的修改相同，不需要再儲存。`);
        focusDevice(latest.id, "edit");
      } else {
        setMessage(els.editError, "沒有任何變更需要儲存。");
      }
      return;
    }

    edit.busy = true;
    setBusy(els.editSave, true, "儲存中…");
    setBusy(els.editConflictRetry, true, "儲存中…");
    try {
      const { data } = await authed("PATCH", devicePath(base.id), {
        json: changes,
        version: base.version,
      });
      const updated = normalizeDevice(data);
      if (!updated) {
        throw new ApiError(502, "bad_response");
      }
      replaceDevice(updated);
      renderDevices();
      closeDialog(els.editDialog);
      announce(`已儲存「${updated.name}」（版本 ${updated.version}）。`);
      focusDevice(updated.id, "edit");
    } catch (error) {
      if (error && error.sessionLost) {
        return;
      }
      await handleEditFailure(error);
    } finally {
      edit.busy = false;
      setBusy(els.editSave, false, "儲存");
      setBusy(els.editConflictRetry, false, "以最新版本重試儲存");
    }
  }

  async function handleEditFailure(error) {
    if (error instanceof ApiError && error.status === 409 && error.code === "version_conflict") {
      await showEditConflict();
    } else if (error instanceof ApiError && error.status === 404) {
      showEditGone();
    } else {
      setMessage(els.editError, errorMessage(error));
    }
  }

  async function showEditConflict() {
    const current = edit.device;
    if (!current) {
      return;
    }
    let latest;
    try {
      const { data } = await authed("GET", devicePath(current.id));
      latest = normalizeDevice(data);
      if (!latest) {
        throw new ApiError(502, "bad_response");
      }
    } catch (error) {
      if (error && error.sessionLost) {
        return;
      }
      if (error instanceof ApiError && error.status === 404) {
        showEditGone();
        return;
      }
      setMessage(
        els.editError,
        `這筆設備已被其他人修改，但無法載入最新資料：${errorMessage(error)} 您的修改仍保留在欄位中，可再按一次「儲存」重試。`
      );
      return;
    }
    if (!edit.device) {
      return;
    }

    // Fields the person did not touch follow the server; touched fields stay.
    const base = edit.latest || edit.device;
    if (normalizeNameLoose(els.editName.value) === base.name) {
      els.editName.value = latest.name;
    }
    if (els.editType.value === base.type) {
      els.editType.value = latest.type;
    }
    edit.latest = latest;
    replaceDevice(latest);
    renderDevices();
    els.editSave.hidden = true;
    els.editConflictRetry.hidden = false;
    els.editConflictAdopt.hidden = false;
    els.editGoneClose.hidden = true;
    showPanel(editPanel, {
      title: "此設備已被其他人修改",
      text:
        "您開啟編輯後，伺服器上的資料已經變動，所以尚未儲存。以下是最新資料；您輸入的修改仍保留在上方欄位，您沒有修改的欄位已同步為最新內容。請確認後再選擇要重試或改用最新資料。",
      device: latest,
    });
  }

  function showEditGone() {
    edit.gone = true;
    edit.latest = null;
    els.editSave.hidden = true;
    els.editConflictRetry.hidden = true;
    els.editConflictAdopt.hidden = true;
    els.editGoneClose.hidden = false;
    showPanel(editPanel, {
      title: "此設備已不存在",
      text: "這筆設備可能已被其他人刪除，您的修改無法儲存。",
      device: null,
    });
  }

  function adoptLatestEdit() {
    const latest = edit.latest;
    if (!latest || edit.busy) {
      return;
    }
    edit.device = latest;
    edit.latest = null;
    els.editName.value = latest.name;
    els.editType.value = latest.type;
    setFieldError(els.editName, els.editError, "");
    resetEditPanel();
    els.editName.focus();
  }

  function closeGoneEdit() {
    const id = edit.device ? edit.device.id : null;
    closeDialog(els.editDialog);
    if (id) {
      removeDevice(id);
      renderDevices();
    }
    announce("該設備已不存在，正在更新清單。");
    els.listTitle.focus();
    void loadDevices();
  }

  // ---------------------------------------------------------------- delete

  function describeDelete(device) {
    els.deleteText.textContent = `將永久刪除設備紀錄「${device.name}」（版本 ${device.version}）。此操作無法復原。`;
  }

  function setDeleteLabel(label) {
    del.label = label;
    setBusy(els.deleteConfirm, del.busy, del.busy ? "刪除中…" : label);
  }

  function openDelete(device) {
    del.device = device;
    del.conflict = false;
    del.busy = false;
    describeDelete(device);
    setMessage(els.deleteError, "");
    deletePanel.root.hidden = true;
    setDeleteLabel("刪除");
    openDialog(els.deleteDialog);
    els.deleteCancel.focus();
  }

  async function confirmDelete() {
    if (del.busy || !del.device) {
      return;
    }
    setMessage(els.deleteError, "");
    const target = del.device;
    del.busy = true;
    setDeleteLabel(del.label);
    try {
      await authed("DELETE", devicePath(target.id), { version: target.version });
      removeDevice(target.id);
      renderDevices();
      closeDialog(els.deleteDialog);
      announce(`已刪除「${target.name}」。`);
      els.listTitle.focus();
    } catch (error) {
      if (error && error.sessionLost) {
        return;
      }
      if (error instanceof ApiError && error.status === 404) {
        removeDevice(target.id);
        renderDevices();
        closeDialog(els.deleteDialog);
        announce(`「${target.name}」已不存在（可能已被刪除），清單已更新。`);
        els.listTitle.focus();
      } else if (error instanceof ApiError && error.status === 409 && error.code === "version_conflict") {
        await showDeleteConflict(target);
      } else {
        setMessage(els.deleteError, errorMessage(error));
      }
    } finally {
      del.busy = false;
      setDeleteLabel(del.label);
    }
  }

  async function showDeleteConflict(target) {
    let latest;
    try {
      const { data } = await authed("GET", devicePath(target.id));
      latest = normalizeDevice(data);
      if (!latest) {
        throw new ApiError(502, "bad_response");
      }
    } catch (error) {
      if (error && error.sessionLost) {
        return;
      }
      if (error instanceof ApiError && error.status === 404) {
        removeDevice(target.id);
        renderDevices();
        closeDialog(els.deleteDialog);
        announce(`「${target.name}」已不存在（可能已被刪除），清單已更新。`);
        els.listTitle.focus();
        return;
      }
      setMessage(
        els.deleteError,
        `這筆設備已被其他人修改，但無法載入最新資料：${errorMessage(error)} 尚未刪除，可再按一次「刪除」重試。`
      );
      return;
    }
    if (!del.device) {
      return;
    }
    del.device = latest;
    del.conflict = true;
    replaceDevice(latest);
    renderDevices();
    describeDelete(latest);
    setDeleteLabel("仍要刪除最新版本");
    showPanel(deletePanel, {
      text: "您確認刪除前，伺服器上的資料已經變動，所以尚未刪除。以下是最新資料；若確定仍要刪除，請再按一次「仍要刪除最新版本」。",
      device: latest,
    });
  }

  // ---------------------------------------------------------------- startup

  async function init() {
    showView("loading");
    try {
      const { data } = await request("GET", API.session);
      applySession(data);
      showApp(false);
      await loadDevices();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        enterLogin("");
        return;
      }
      showView("error");
      setMessage(els.bootErrorText, errorMessage(error, "boot"));
      els.errorTitle.focus();
    }
  }

  els.loginForm.addEventListener("submit", onLogin);
  els.loginPassword.addEventListener("input", () => els.loginPassword.removeAttribute("aria-invalid"));
  els.loginShow.addEventListener("change", () => {
    els.loginPassword.type = els.loginShow.checked ? "text" : "password";
  });
  els.logoutButton.addEventListener("click", () => {
    void onLogout();
  });
  els.bootRetry.addEventListener("click", () => { void init(); });

  els.createForm.addEventListener("submit", onCreate);
  els.createName.addEventListener("input", () => els.createName.removeAttribute("aria-invalid"));
  els.refreshButton.addEventListener("click", () => {
    if (!isDisabled(els.refreshButton)) {
      void loadDevices();
    }
  });
  els.deviceList.addEventListener("click", onListClick);

  els.editForm.addEventListener("submit", (event) => {
    event.preventDefault();
    // While a conflict is shown, saving again must be an explicit button choice.
    if (edit.latest || edit.gone) {
      return;
    }
    void saveEdit();
  });
  els.editName.addEventListener("input", () => els.editName.removeAttribute("aria-invalid"));
  els.editConflictRetry.addEventListener("click", () => {
    void saveEdit();
  });
  els.editConflictAdopt.addEventListener("click", adoptLatestEdit);
  els.editGoneClose.addEventListener("click", closeGoneEdit);
  els.editCancel.addEventListener("click", () => {
    if (!edit.busy) {
      closeDialog(els.editDialog);
    }
  });
  els.editDialog.addEventListener("cancel", (event) => {
    if (edit.busy) {
      event.preventDefault();
    }
  });
  els.editDialog.addEventListener("close", () => {
    const id = edit.device ? edit.device.id : null;
    edit.device = null;
    edit.latest = null;
    edit.gone = false;
    if (id && state.view === "app" && document.activeElement === document.body) {
      focusDevice(id, "edit");
    }
  });

  els.deleteConfirm.addEventListener("click", () => {
    void confirmDelete();
  });
  els.deleteCancel.addEventListener("click", () => {
    if (!del.busy) {
      closeDialog(els.deleteDialog);
    }
  });
  els.deleteDialog.addEventListener("cancel", (event) => {
    if (del.busy) {
      event.preventDefault();
    }
  });
  els.deleteDialog.addEventListener("close", () => {
    const id = del.device ? del.device.id : null;
    del.device = null;
    del.conflict = false;
    if (id && state.view === "app" && document.activeElement === document.body) {
      focusDevice(id, "delete");
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (
      document.visibilityState === "visible" &&
      state.view === "app" &&
      state.expiresAtMs !== null &&
      Date.now() >= state.expiresAtMs
    ) {
      void checkSession();
    }
  });

  let stereoBusy = false;
  let stereoReading = false;
  let nativeStereoSequence = 0;
  let nativeStereoBusy = false;
  async function loadNativeStereo() {
    const epoch = state.recordsEpoch;
    const sequence = ++nativeStereoSequence;
    try {
      const { data } = await authed("GET", "/api/native-stereo");
      if (state.view !== "app" || epoch !== state.recordsEpoch || sequence !== nativeStereoSequence) return;
      const age = Date.now() - Date.parse(data.observed_at);
      const valid = data.state === "reported" && Number.isFinite(age) && age >= 0 && age < 90000 &&
        ["pod-1", "pod-2"].includes(data.left) && ["pod-1", "pod-2"].includes(data.right) &&
        data.left !== data.right && ["pod-1", "pod-2"].includes(data.server) && Number.isInteger(data.stereo_status);
      const fresh = Number.isFinite(age) && age >= 0 && age < 90000;
      document.querySelector('[data-native-stereo="disconnect"]').disabled = nativeStereoBusy || Boolean(data.operation) || !valid;
      document.querySelector('[data-native-stereo="reconnect"]').disabled = nativeStereoBusy || Boolean(data.operation) || !data.recovery_available || (fresh && valid);
      $("native-stereo-status").textContent = data.operation ? "正在處理藍牙雙機，請稍候…" : data.last_result === "unconfirmed" ? "操作結果未確認，請更新狀態；可嘗試恢復原組態。" : data.state === "ungrouped" && fresh ? "兩台音響回報目前沒有原廠雙機組態。" : valid
        ? `原廠雙機回報：左 ${data.left}、右 ${data.right}、主機 ${data.server}（狀態碼 ${data.stereo_status}）。此資訊不代表播放同步。`
        : "目前無法確認原廠藍牙雙機狀態。";
    } catch (error) {
      if (!error.sessionLost && state.view === "app" && epoch === state.recordsEpoch && sequence === nativeStereoSequence) {
        $("native-stereo-status").textContent = "目前無法確認原廠藍牙雙機狀態。";
        document.querySelectorAll("[data-native-stereo]").forEach(button => { button.disabled = true; });
      }
    }
  }
  $("native-stereo-actions").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-native-stereo]");
    if (!button || button.disabled || nativeStereoBusy) return;
    const epoch = state.recordsEpoch;
    nativeStereoBusy = true;
    ++nativeStereoSequence;
    $("native-stereo-notice").hidden = true;
    $("native-stereo-notice").textContent = "";
    document.querySelectorAll("[data-native-stereo]").forEach(item => { item.disabled = true; });
    try {
      await authed("POST", "/api/native-stereo", { json: { action: button.dataset.nativeStereo } });
      if (state.view === "app" && epoch === state.recordsEpoch) $("native-stereo-status").textContent = "正在處理藍牙雙機，請稍候…";
    } catch (error) {
      if (!error.sessionLost && state.view === "app" && epoch === state.recordsEpoch) {
        const notice = $("native-stereo-notice");
        notice.textContent = error instanceof ApiError && error.status === 409 && error.code === "stereo_busy"
          ? "音響服務忙碌，這次指令未執行；請稍候再試。"
          : "操作結果未確認，請先更新狀態；不會自動重送。";
        notice.hidden = false;
      }
    } finally {
      nativeStereoBusy = false;
      setTimeout(() => { if (state.view === "app") void loadNativeStereo(); }, 1500);
    }
  });
  function renderSpeakers(data, fresh) {
    $("stereo-devices").replaceChildren();
    for (const name of ["pod-1", "pod-2"]) {
      const device = data.devices?.[name];
      const item = el("li", "device-card");
      item.dataset.speaker = name;
      item.append(el("h3", "device-name", name));
      const meta = el("dl", "meta");
      addMeta(meta, "連線", fresh && device ? "最近查詢成功" : "目前未確認");
      if (device) {
        const channel = device.channel === "0" ? "左聲道" : device.channel === "1" ? "右聲道" : "聲道未知";
        addMeta(meta, "Spotify", device.enabled ? `立體聲 · ${channel}` : "單機模式");
        addMeta(meta, "播放服務", device.processes?.snapclient ? "雙機接收服務執行中" : device.processes?.librespot ? "單機服務執行中" : "未觀測到服務");
        addMeta(meta, "藍牙路徑", device.bluetooth_mode === "native" ? "原廠系統" : device.bluetooth_mode === "snapcast" ? "MiSound 轉送" : "未知");
        if (!fresh) item.append(el("p", "hint", "以下為上次觀測資料，尚未確認目前狀態。"));
      }
      item.append(meta);
      $("stereo-devices").append(item);
    }
  }
  async function loadStereo() {
    if (state.view !== "app" || stereoBusy || stereoReading) return;
    stereoReading = true;
    $("speaker-refresh").disabled = true;
    try {
      const { data } = await authed("GET", "/api/stereo");
      if (state.view !== "app") return;
      const observed = Date.parse(data.observed_at);
      const fresh = data.status === "observed" && Number.isFinite(observed) && Date.now() - observed < 90000;
      const updated = Number.isFinite(observed) ? new Date(observed).toLocaleTimeString("zh-TW") : "尚無資料";
      $("stereo-status").textContent = data.operation ? "正在處理，請稍候…" :
        !fresh ? `目前無法確認音響狀態；上次查詢：${updated}` : `最近查詢：${updated}。連線狀態不代表正在出聲。`;
      renderSpeakers(data, fresh);
      document.querySelectorAll("[data-stereo]").forEach(button => { button.disabled = stereoBusy || Boolean(data.operation) || !fresh; });
    } catch (error) {
      if (!error.sessionLost && state.view === "app") {
        $("stereo-status").textContent = "目前無法取得音響狀態，稍後會重新查詢。";
        renderSpeakers({}, false);
      }
      document.querySelectorAll("[data-stereo]").forEach(button => { button.disabled = true; });
    } finally {
      stereoReading = false;
      $("speaker-refresh").disabled = false;
    }
  }
  $("speaker-refresh").addEventListener("click", () => { void loadStereo(); void loadNativeStereo(); void loadPlayer(); });
  $("stereo-actions").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-stereo]");
    if (!button || button.disabled || stereoBusy) return;
    const epoch = state.recordsEpoch;
    stereoBusy = true;
    $("stereo-notice").hidden = true;
    $("stereo-notice").textContent = "";
    document.querySelectorAll("[data-stereo]").forEach(item => { item.disabled = true; });
    try {
      await authed("POST", "/api/stereo", { json: { action: button.dataset.stereo } });
      if (state.view === "app" && epoch === state.recordsEpoch) $("stereo-status").textContent = "已送出操作，正在處理…";
    } catch (error) {
      if (!error.sessionLost && state.view === "app" && epoch === state.recordsEpoch) {
        const notice = $("stereo-notice");
        notice.textContent = error instanceof ApiError && error.status === 409 && error.code === "stereo_busy"
          ? "音響服務忙碌，這次指令未執行；請稍候再試。"
          : "操作結果未確認，請先更新狀態；不會自動重送。";
        notice.hidden = false;
      }
    } finally {
      stereoBusy = false;
      void loadStereo();
    }
  });
  setInterval(() => { if (document.visibilityState === "visible") { void loadStereo(); void loadNativeStereo(); } }, 15000);

  let playerBusy = false;
  function playerTime(milliseconds) {
    const seconds = Math.floor(milliseconds / 1000);
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  }
  function clearPlayerProgress() {
    $("player-progress").hidden = true;
    $("player-progress").removeAttribute("value");
    $("player-time").textContent = "播放進度未知";
  }

  async function loadPlayer() {
    if (state.view !== "app" || playerBusy) return;
    playerBusy = true;
    const epoch = state.recordsEpoch;
    try {
      const { data } = await authed("GET", "/api/player");
      if (state.view !== "app" || epoch !== state.recordsEpoch) return;
      if (typeof data.playing !== "boolean" || typeof data.paused !== "boolean") throw Error("invalid player state");
      clearPlayerProgress();
      const duration = data.current?.duration_ms, position = data.position_ms;
      if (data.current && Number.isInteger(duration) && duration > 0 && Number.isInteger(position) && position >= 0) {
        $("player-progress").max = duration;
        $("player-progress").value = Math.min(position, duration);
        $("player-progress").hidden = false;
        $("player-time").textContent = `${playerTime(Math.min(position, duration))} / ${playerTime(duration)}`;
      }
      $("player-status").textContent = `${data.current?.name || "尚未選擇歌曲"} · ${data.paused ? "已暫停" : data.playing ? "播放中" : "待機"}`;
      document.querySelectorAll("[data-player]").forEach(button => { button.disabled = false; });
    } catch (error) {
      if (epoch !== state.recordsEpoch) return;
      clearPlayerProgress();
      if (!error.sessionLost && state.view === "app") $("player-status").textContent = "目前無法取得播放狀態，稍後會重新查詢。";
      document.querySelectorAll("[data-player]").forEach(button => { button.disabled = true; });
    } finally { playerBusy = false; }
  }
  $("player-actions").addEventListener("click", async event => {
    const button = event.target.closest("[data-player]");
    if (!button || button.disabled || playerBusy) return;
    playerBusy = true;
    document.querySelectorAll("[data-player]").forEach(item => { item.disabled = true; });
    try {
      await authed("POST", "/api/player", { json: { action: button.dataset.player } });
    } catch (error) {
      if (!error.sessionLost && state.view === "app") $("player-status").textContent = "播放操作未完成，請稍後重試。";
    } finally { playerBusy = false; void loadPlayer(); }
  });
  setInterval(() => { if (document.visibilityState === "visible") void loadPlayer(); }, 10000);

  // Existing speaker-owned alarm UI, using Core session and CSRF protection.
/* HA authenticated controls; no credentials or alarm schedules live in this resource. */
class MiPodAlarmCard extends HTMLElement {
  constructor() { super(); this.attachShadow({mode:"open"}); this._data={schedules:[],available:false}; }
  setConfig(config) { this._config=config; }
  set client(client) { this._hass=client; if(!this._ready) this._init(); }
  getCardSize() { return 7; }
  connectedCallback() { if(this._hass&&!this._ready)this._init(); this._timer=setInterval(()=>{if(document.visibilityState==="visible")this._load();},15000); }
  disconnectedCallback() { clearInterval(this._timer); }
  _init() {
    this._ready=true;
    this.shadowRoot.innerHTML=`<link rel="stylesheet" href="/assets/alarms.css?v=20261031-13"><ha-card><div class="kicker">POD-1</div><h2>我的鬧鐘</h2><p class="small muted">由第一台音響保存與執行，時間使用臺北時區。</p><div id="status" class="status"></div><div class="actions"><button id="stop" class="primary">停止本次響鈴</button><button id="snooze">五分鐘後再提醒</button></div><p class="small muted">停止本次響鈴會保留固定排程。各時段的停用開關會關閉該筆排程。</p><div class="actions"><button id="add">新增鬧鐘</button><button id="preview">試響十秒</button><button id="refresh">重新同步</button></div><div id="error" class="error" role="alert"></div><div id="list"></div><details><summary>最近事件</summary><div id="history" class="small muted"></div></details></ha-card>
    <dialog id="dialog"><form id="form"><h2 id="formtitle">新增鬧鐘</h2><label>名稱<input id="name" maxlength="40" required placeholder="例如：喝水提醒"></label><div class="columns"><label>時間<input id="time" type="time" required></label><label>重複方式<select id="repeat"><option value="weekly">每週固定</option><option value="once">指定日期一次</option></select></label></div><div id="days" class="days"></div><label id="datebox" hidden>單次日期<input id="date" type="date"></label><label class="toggle"><input id="enabled" type="checkbox">啟用這筆鬧鐘</label><label>Spotify 音樂<select id="musicmode"><option value="auto">依偏好自動選曲</option><option value="playlist">指定歌單與相似推薦</option></select></label><label id="querybox">選曲偏好<input id="query" maxlength="120" placeholder="例如：柔和鋼琴、動漫歌曲"></label><label id="playlistbox" hidden>歌單<select id="playlist"></select></label><div class="columns"><label>起始音量（%）<input id="start" type="number" min="1" max="85" required></label><label>最高音量（%）<input id="maximum" type="number" min="1" max="85" required></label></div><label>幾秒漸升至上限<input id="fade" type="number" min="30" max="900" step="5" required></label><p class="small muted">到上限後維持播放，直到停止本次響鈴。時間均使用臺北時區。</p><div id="formerror" class="error"></div><div class="actions"><button class="primary" type="submit">儲存</button><button id="cancel" type="button">取消</button></div></form></dialog>`;
    const $=id=>this.shadowRoot.getElementById(id);this.$=$;
    ["一","二","三","四","五","六","日"].forEach((name,i)=>{const label=document.createElement("label");const input=document.createElement("input");input.type="checkbox";input.value=String(i+1);label.append(input,document.createTextNode(name));$("days").append(label);});
    $("stop").onclick=()=>this._act("ack");$("snooze").onclick=()=>this._act("snooze",{seconds:300});$("add").onclick=()=>this._edit();$("preview").onclick=()=>this._act("test");$("refresh").onclick=()=>this._load();$("cancel").onclick=()=>$("dialog").close();
    $("repeat").onchange=()=>this._fields();$("musicmode").onchange=()=>this._fields();
    $("form").onsubmit=async event=>{event.preventDefault();$("formerror").textContent="";const [hour,minute]=$("time").value.split(":").map(Number);const schedule={id:this._editing?.id||"",name:$("name").value.trim(),hour,minute,weekdays:[...$("days").querySelectorAll("input:checked")].map(x=>Number(x.value)),date:$("repeat").value==="once"?$("date").value:null,enabled:$("enabled").checked,music_mode:$("musicmode").value,music_query:$("query").value.trim(),playlist_uri:$("playlist").value||"",start_volume:Number($("start").value),max_volume:Number($("maximum").value),fade_seconds:Number($("fade").value),skip_dates:this._editing?.skip_dates||[]};
      if(!schedule.date&&!schedule.weekdays.length){$("formerror").textContent="請至少選擇一天。";return;}if(schedule.music_mode==="playlist"&&!schedule.playlist_uri){$("formerror").textContent="請選擇歌單。";return;}
      if(await this._act("upsert",{schedule},true))$("dialog").close();
    };
    this._load();
  }
  _fields(){this.$("days").hidden=this.$("repeat").value==="once";this.$("datebox").hidden=this.$("repeat").value!=="once";this.$("date").required=this.$("repeat").value==="once";this.$("playlistbox").hidden=this.$("musicmode").value!=="playlist";this.$("querybox").hidden=this.$("musicmode").value!=="auto";}
  async _load(){if(state.view!=="app"||!this._hass||this._loading||this._busy)return;this._loading=true;try{const data=await this._hass.callApi("GET","mipod_voice/alarms");if(state.view!=="app")return;this._data=data;this.$("error").textContent="";this._render();}catch{if(this.$&&state.view==="app"){this._data={available:false,schedules:[]};this._render();this.$("error").textContent="目前無法讀取第一台音響的鬧鐘，稍後會重新查詢。";}}finally{this._loading=false;}}
  async _act(action,data={},form=false){if(this._busy||state.view!=="app")return false;this._busy=true;const error=this.$(form?"formerror":"error");error.textContent="";this._render();try{const result=await this._hass.callApi("POST","mipod_voice/alarms",{action,...data});if(!result.ok)throw new Error(result.text||result.error||"操作未完成");const latest=await this._hass.callApi("GET","mipod_voice/alarms");if(state.view==="app"){this._data=latest;this._render();}return true;}catch(e){error.textContent=e.message||"音響目前無法同步，尚未確認操作成功。";return false;}finally{this._busy=false;this._render();}}
  _when(at){return at?new Date(at*1000).toLocaleString("zh-TW",{timeZone:"Asia/Taipei",month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false}):"尚未設定";}
  _render(){if(!this.$)return;this.$("form").querySelectorAll("button").forEach(b=>b.disabled=!!this._busy);const d=this._data||{},available=!!d.available,active=d.active;const phases={idle:"待命",ringing:"響鈴中",fallback:"使用本機備援音效",preparing:"準備音樂",snoozed:"稍後提醒",stopping:"正在停止",restoring_volume:"正在還原音量",waiting_clock:"等待校時",offline:"音響無法同步"};let status=available?(phases[d.phase]||d.phase||"待命"):"音響無法同步";if(active)status+=" · "+(active.preview_until?"試響":(active.schedule_ids||[]).map(id=>(d.schedules||[]).find(s=>s.id===id)?.name).filter(Boolean).join("、")||active.profile?.name||"鬧鐘");if(d.current_volume!==null&&d.current_volume!==undefined)status+=" · 音量 "+d.current_volume+"%";status+="\n下次："+this._when(d.next_at);this.$("status").textContent=status;this.$("status").style.whiteSpace="pre-line";
    ["stop","snooze"].forEach(id=>this.$(id).disabled=!available||!active||this._busy);["add","preview"].forEach(id=>this.$(id).disabled=!available||this._busy||(id==="preview"&&!!active));
    const list=this.$("list");list.replaceChildren();if(!(d.schedules||[]).length){const p=document.createElement("p");p.className="muted";p.textContent=available?"尚未新增鬧鐘。設定後會保存在音響上。":"目前無法讀取排程。";list.append(p);}
    const days=["一","二","三","四","五","六","日"];
    for(const s of d.schedules||[]){const row=document.createElement("div");row.className="row";const head=document.createElement("div");head.className="rowhead";const title=document.createElement("div");const t=document.createElement("span");t.className="time";t.textContent=String(s.hour).padStart(2,"0")+":"+String(s.minute).padStart(2,"0");const n=document.createElement("span");n.className="name";n.textContent=s.name;title.append(t,n);const toggle=document.createElement("label");toggle.className="toggle";const check=document.createElement("input");check.type="checkbox";check.checked=!!s.enabled;check.disabled=!available||this._busy;check.onchange=()=>this._act(check.checked?"enable":"disable",{id:s.id});toggle.append(check,document.createTextNode(s.enabled?"已啟用":"已停用"));head.append(title,toggle);const sub=document.createElement("p");sub.className="small muted";sub.textContent=(s.date?s.date:(s.weekdays||[]).map(x=>"週"+days[x-1]).join("、"))+" · "+(s.music_mode==="playlist"?"歌單與相似推薦":s.music_query||"自動選曲")+" · "+s.start_volume+"% → "+s.max_volume+"% · 下次 "+this._when(s.next_at);const buttons=document.createElement("div");buttons.className="actions";for(const [text,fn]of[["編輯",()=>this._edit(s)],["跳過今天",()=>this._act("skip",{id:s.id})],["刪除",()=>{if(confirm("刪除「"+s.name+"」的固定排程？"))this._act("delete",{id:s.id});}]]){const b=document.createElement("button");b.textContent=text;b.disabled=!available||this._busy;b.onclick=fn;buttons.append(b);}row.append(head,sub,buttons);list.append(row);}
    const history=this.$("history");history.replaceChildren();for(const e of(d.history||[]).slice(0,10)){const p=document.createElement("p");p.textContent=this._when(e.at)+" · "+e.detail;history.append(p);}
  }
  async _edit(schedule){this._editing=schedule||null;const s=schedule||{name:"",hour:7,minute:0,weekdays:[1,2,3,4,5,6,7],enabled:true,music_mode:"auto",music_query:"gentle instrumental music",playlist_uri:"",start_volume:15,max_volume:70,fade_seconds:180};this.$("formtitle").textContent=schedule?"編輯鬧鐘":"新增鬧鐘";this.$("name").value=s.name;this.$("time").value=String(s.hour).padStart(2,"0")+":"+String(s.minute).padStart(2,"0");this.$("repeat").value=s.date?"once":"weekly";this.$("date").value=s.date||"";this.$("days").querySelectorAll("input").forEach(x=>x.checked=(s.weekdays||[]).includes(Number(x.value)));this.$("enabled").checked=s.enabled;this.$("musicmode").value=s.music_mode;this.$("query").value=s.music_query;this.$("start").value=s.start_volume;this.$("maximum").value=s.max_volume;this.$("fade").value=s.fade_seconds;this.$("formerror").textContent="";this._fields();this.$("playlist").replaceChildren();const add=(id,name)=>{const o=document.createElement("option");o.value=id;o.textContent=name;this.$("playlist").append(o);};add("","請選擇歌單");if(s.playlist_uri)add(s.playlist_uri,"目前儲存的歌單");this.$("playlist").value=s.playlist_uri;this.$("dialog").showModal();
    try{const d=await this._hass.callApi("GET","mipod_voice/alarm_playlists");for(const p of d.playlists||[])if(p.id!==s.playlist_uri)add(p.id,p.name);}catch{this.$("formerror").textContent="Spotify 歌單暫時無法讀取；仍可使用自動選曲。";}
  }
}
if(!customElements.get("mipod-alarm-card"))customElements.define("mipod-alarm-card",MiPodAlarmCard);

  function loadAlarms() {
    const card = document.querySelector('mipod-alarm-card');
    if (!card._ready) card.client = {callApi: async (method, path, payload) => {
      if (state.view !== 'app') throw new Error('請先登入。');
      const endpoint = path.endsWith('alarm_playlists') ? '/api/alarm-playlists' : '/api/alarms';
      try {
        const {data} = await authed(method, endpoint, payload ? {json:payload} : {});
        return data;
      } catch (error) {
        if (error.status === 409) throw new Error('音響正在處理其他操作，請稍後再試。');
        throw new Error('尚未確認操作結果，請重新同步後再確認。');
      }
    }};
    else void card._load();
  }

const SCHEDULE_VERSION='20261031-13';
const SCHEDULE_CHARTS=[
 {name:'華語熱門榜',uri:'spotify:playlist:37i9dQZF1DWWqC43bGTcPc'},
 {name:'全球前 50',uri:'spotify:playlist:37i9dQZEVXbMDoHDwVN2tF'},
 {name:'日本前 50',uri:'spotify:playlist:37i9dQZEVXbKXQ4mDTEBXq'}
];
const SCHEDULE_DAYS=[['1','週一'],['2','週二'],['3','週三'],['4','週四'],['5','週五'],['6','週六'],['7','週日']];
function scheduleNode(tag,cls,text){const node=document.createElement(tag);if(cls)node.className=cls;if(text!==undefined)node.textContent=text;return node;}
function scheduleToday(){const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(new Date());const part=type=>parts.find(item=>item.type===type)?.value||'';return `${part('year')}-${part('month')}-${part('day')}`;}
function scheduleDateTime(date,time){return new Intl.DateTimeFormat('zh-TW',{timeZone:'Asia/Taipei',month:'numeric',day:'numeric',weekday:'short',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(`${date}T${time}:00+08:00`));}
function scheduleInstant(value){const ms=Date.parse(value);return Number.isFinite(ms)?new Date(ms):null;}
function scheduleNextText(value){const date=scheduleInstant(value);return date?new Intl.DateTimeFormat('zh-TW',{timeZone:'Asia/Taipei',month:'numeric',day:'numeric',weekday:'short',hour:'2-digit',minute:'2-digit',hour12:false}).format(date):'等待同步';}
function scheduleIsFinished(item){if(item?.kind!=='once'||!/^\d{4}-\d{2}-\d{2}$/.test(item.date||'')||!/^\d{2}:\d{2}$/.test(item.time||''))return false;const today=scheduleToday();return item.date<today||(item.date===today&&item.time<=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Taipei',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date()));}
function scheduleStatusLabel(value){return({success:'完成',failed:'失敗',missed:'已錯過',unknown:'結果未確認'})[value]||'結果未確認';}
function scheduleResultText(value){if(typeof value==='string')return({success:'完成',failed:'失敗',missed:'已錯過',unknown:'結果未確認'})[value]||value;if(value&&typeof value==='object')return [value.status?scheduleStatusLabel(value.status):'',value.text,value.message].filter(v=>typeof v==='string'&&v.trim()).join(' · ');return '';}
function scheduleEventText(event){if(!event||typeof event!=='object')return '動作資料尚未同步';switch(event.type){case'music_play':return '播放音樂 · '+(event.uri||'未指定音樂');case'music_stop':return '停止目前播放';case'volume':return `音量調整至 ${event.volume}%`;case'lights':return `${event.light==='dadeng'?'大燈':'玄關燈'} · ${event.on?'開啟':'關閉'}`;case'tts':return '朗讀 · '+String(event.text||'').slice(0,48);default:return '未知動作';}}
function scheduleMessage(error,fallback){const raw=typeof error?.message==='string'?error.message.trim():'';return (raw||fallback||'同步失敗，請稍後再試。').slice(0,240);}

class MiPodSchedules extends HTMLElement{
 constructor(){super();this.attachShadow({mode:'open'});this._schedules=[];this._history=[];this._playlists=[];this._busy=false;this._loading=false;this._hass=null;this._editingId=null;}
 set client(value){this._hass=value;if(!this._ready)this._init();if(this.isConnected){this._load();if(this instanceof MiPodSchedules)this._loadPlaylists();}}
 get hass(){return this._hass;}
 connectedCallback(){this._init();clearInterval(this._pollTimer);this._pollTimer=setInterval(()=>{if(this.isConnected&&!document.hidden)this._load();},15000);if(this._hass)this._load();}
 disconnectedCallback(){clearInterval(this._pollTimer);this._pollTimer=null;}
 _init(){if(this._ready)return;this._ready=true;const link=document.createElement('link');link.rel='stylesheet';link.href=`/assets/alarms.css?v=${SCHEDULE_VERSION}`;this.shadowRoot.append(link);
  const main=scheduleNode('section','schedule-page card');const head=scheduleNode('div','schedule-page-head');const titles=scheduleNode('div');titles.append(scheduleNode('div','kicker','臺北時間'),scheduleNode('h2','section-title','我的排程'),scheduleNode('p','subtle','由既有排程服務保存與執行，MiSound 負責管理；每筆排程執行一個動作。鬧鐘請在上方管理。'));const actions=scheduleNode('div','row-actions');const refresh=scheduleNode('button','action-button','重新同步');refresh.type='button';refresh.addEventListener('click',()=>this._load(true));const add=scheduleNode('button','action-button filled','新增排程');add.type='button';add.addEventListener('click',()=>this.openNew());actions.append(refresh,add);head.append(titles,actions);this._status=scheduleNode('p','schedule-status subtle','正在讀取排程…');this._list=scheduleNode('div','schedule-list');const history=scheduleNode('details','schedule-history');const summary=scheduleNode('summary','','最近執行紀錄');this._historyList=scheduleNode('div','schedule-history-list');history.append(summary,this._historyList);main.append(head,this._status,this._list,history);this.shadowRoot.append(main);this._buildDialog();this._render();this._loadPlaylists();
 }
 _buildDialog(){const dialog=document.createElement('dialog');dialog.className='schedule-dialog';dialog.setAttribute('aria-labelledby','schedule-dialog-title');const form=document.createElement('form');form.className='schedule-form';form.noValidate=true;form.innerHTML='<div class="schedule-dialog-head"><div><div class="kicker">每筆排程執行一個動作</div><h2 id="schedule-dialog-title">新增排程</h2></div><button type="button" class="text-button" id="schedule-close" aria-label="關閉排程編輯器">關閉</button></div><label class="schedule-field">排程名稱<input id="schedule-name" maxlength="80" required autocomplete="off" placeholder="例如：出門前播新聞"></label><label class="schedule-check"><input id="schedule-enabled" type="checkbox"> 建立後啟用</label><div class="schedule-fields-two"><label class="schedule-field">重複方式<select id="schedule-kind"><option value="once">單次</option><option value="weekly">每週</option></select></label><label class="schedule-field">時間（臺北）<input id="schedule-time" type="time" required></label></div><label class="schedule-field" id="schedule-date-field">日期（臺北）<input id="schedule-date" type="date" required></label><fieldset class="schedule-weekdays" id="schedule-weekdays"><legend>每週執行日</legend><div id="schedule-day-options"></div></fieldset><label class="schedule-field">執行動作<select id="schedule-event"><option value="music_play">播放歌單</option><option value="music_stop">停止音樂</option><option value="volume">調整音量</option><option value="lights">控制燈光</option><option value="tts">朗讀文字</option></select></label><div class="schedule-event-fields" id="schedule-play-fields"><label class="schedule-field">歌單<select id="schedule-playlist"></select></label><label class="schedule-field" id="schedule-uri-field" hidden>Spotify URI<input id="schedule-uri" maxlength="180" autocomplete="off" placeholder="spotify:playlist:…"></label><p class="subtle">可選擇 Spotify 歌單或輸入有效的 Spotify URI。</p></div><div class="schedule-event-fields" id="schedule-volume-fields" hidden><label class="schedule-field">音量 <output id="schedule-volume-value">50%</output><input id="schedule-volume" type="range" min="0" max="100" step="1" value="50"></label></div><div class="schedule-event-fields" id="schedule-lights-fields" hidden><label class="schedule-field">燈光<select id="schedule-light"><option value="dadeng">大燈</option><option value="xuanguan">玄關燈</option></select></label><label class="schedule-check"><input id="schedule-light-on" type="checkbox" checked> 開啟燈光</label></div><div class="schedule-event-fields" id="schedule-tts-fields" hidden><label class="schedule-field">朗讀內容<textarea id="schedule-tts" rows="4" maxlength="800" placeholder="輸入要朗讀的內容"></textarea></label><p class="subtle" id="schedule-tts-count">0 / 800 字</p></div><p class="schedule-dialog-error" id="schedule-dialog-error" role="alert" hidden></p><div class="row-actions"><button class="action-button" type="button" id="schedule-cancel">取消</button><button class="action-button filled" type="submit" id="schedule-save">儲存排程</button></div></form></dialog>';this._dialog=dialog;this._form=form;dialog.append(form);this.shadowRoot.append(dialog);
  const q=id=>form.querySelector('#'+id);q('schedule-close').addEventListener('click',()=>dialog.close());q('schedule-cancel').addEventListener('click',()=>dialog.close());form.addEventListener('submit',event=>{event.preventDefault();this._save();});q('schedule-kind').addEventListener('change',()=>this._syncKindFields());q('schedule-event').addEventListener('change',()=>this._syncEventFields());q('schedule-playlist').addEventListener('change',()=>this._syncPlaylistField());q('schedule-volume').addEventListener('input',event=>{q('schedule-volume-value').textContent=event.target.value+'%';});q('schedule-tts').addEventListener('input',event=>{q('schedule-tts-count').textContent=event.target.value.length+' / 800 字';});this._buildDays();this._refreshPlaylists();
 }
 _buildDays(){const box=this._form.querySelector('#schedule-day-options');for(const [value,label] of SCHEDULE_DAYS){const item=document.createElement('label');item.className='schedule-day';const input=document.createElement('input');input.type='checkbox';input.value=value;input.checked=['1','2','3','4','5'].includes(value);item.append(input,document.createTextNode(label));box.append(item);}}
 _refreshPlaylists(selected=''){const select=this._form?.querySelector('#schedule-playlist');if(!select)return;select.replaceChildren();const choices=[...SCHEDULE_CHARTS,...this._playlists.filter(p=>typeof p?.id==='string'&&!SCHEDULE_CHARTS.some(c=>c.uri===p.id)).map(p=>({name:String(p.name||'未命名歌單'),uri:p.id}))];for(const item of choices){const option=document.createElement('option');option.value=item.uri;option.textContent=item.name;select.append(option);}const manual=document.createElement('option');manual.value='__manual__';manual.textContent='手動輸入 Spotify URI';select.append(manual);if(selected&&[...select.options].some(option=>option.value===selected))select.value=selected;else if(selected){select.value='__manual__';this._form.querySelector('#schedule-uri').value=selected;}this._syncPlaylistField();}
 _syncKindFields(){const once=this._form.querySelector('#schedule-kind').value==='once';this._form.querySelector('#schedule-date-field').hidden=!once;this._form.querySelector('#schedule-date').required=once;this._form.querySelector('#schedule-weekdays').hidden=once;}
 _syncEventFields(){const type=this._form.querySelector('#schedule-event').value;for(const [event,id] of [['music_play','schedule-play-fields'],['volume','schedule-volume-fields'],['lights','schedule-lights-fields'],['tts','schedule-tts-fields']])this._form.querySelector('#'+id).hidden=type!==event;this._form.querySelector('#schedule-tts').required=type==='tts';}
 _syncPlaylistField(){const manual=this._form.querySelector('#schedule-playlist').value==='__manual__';this._form.querySelector('#schedule-uri-field').hidden=!manual;this._form.querySelector('#schedule-uri').required=manual;}
 async _loadPlaylists(){if(!this._hass||this._playlistsLoading||Date.now()-(this._playlistsAt||0)<15000)return;this._playlistsLoading=true;this._playlistsAt=Date.now();try{const data=await this._hass.callApi('GET','mipod_voice/alarm_playlists');if(Array.isArray(data?.playlists)){this._playlists=data.playlists;this._refreshPlaylists(this._form?.querySelector('#schedule-playlist')?.value);}}catch{this._playlistsError=true;}finally{this._playlistsLoading=false;}}
 async _load(showStatus=false){if(!this._hass||state.view!=='app'||!this.isConnected||document.hidden||this._loading||this._busy||(!showStatus&&Date.now()-(this._readAt||0)<15000))return;this._loading=true;this._readAt=Date.now();try{const data=await this._hass.callApi('GET','mipod_voice/schedules');this._available=true;this._adopt(data);if(showStatus)this._status.textContent='已同步 · 時區 Asia/Taipei';}catch(error){this._available=false;this._status.textContent='無法讀取排程，已停用操作；請重新同步。';this._render();}finally{this._loading=false;}}
 _adopt(data){if(!data||data.ok!==true||!Array.isArray(data.schedules))throw new Error('排程資料格式不正確。');this._schedules=data.schedules;this._history=Array.isArray(data.history)?data.history:[];this._status.textContent=`已同步 · 時區 ${typeof data.timezone==='string'?data.timezone:'Asia/Taipei'}`;this._render();}
 _render(){if(!this._list)return;this.shadowRoot.querySelector('.filled').disabled=this._busy||!this._available;if(this._form)this._form.querySelector('#schedule-save').disabled=this._busy||!this._available;this._list.replaceChildren();if(!this._schedules.length){this._list.append(scheduleNode('p','schedule-empty','目前沒有排程。新增一筆單次或每週排程，讓音響執行一個動作。'));}else for(const item of this._schedules)this._list.append(this._scheduleCard(item));this._renderHistory();}
 _scheduleCard(item){const card=scheduleNode('article','schedule-item card');const header=scheduleNode('div','schedule-item-head');const name=scheduleNode('h3','',String(item?.name||'未命名排程'));const badges=scheduleNode('div','schedule-badges');badges.append(scheduleNode('span','chip',item?.kind==='weekly'?'每週':'單次'));const finished=scheduleIsFinished(item);badges.append(scheduleNode('span','chip',finished?'已結束':item?.enabled?'已啟用':'已停用'));header.append(name,badges);const when=scheduleNode('p','schedule-when',item?.kind==='weekly'?`${(Array.isArray(item.weekdays)?item.weekdays:[]).map(day=>SCHEDULE_DAYS.find(([value])=>Number(value)===day)?.[1]).filter(Boolean).join('、')||'未指定日期'} · ${item.time||'時間未設定'}`:`${item?.date||'日期未設定'} · ${item?.time||'時間未設定'}`);const next=scheduleNode('p','schedule-next',finished?'已結束':`下次執行 · ${scheduleNextText(item?.next_at)}`);const event=scheduleNode('p','schedule-action',scheduleEventText(item?.event));card.append(header,when,next,event);const result=scheduleResultText(item?.last_result);if(result)card.append(scheduleNode('p','schedule-last-result','最近結果 · '+result));const actions=scheduleNode('div','row-actions schedule-card-actions');const edit=scheduleNode('button','action-button','編輯');edit.type='button';edit.disabled=this._busy||!this._available;edit.addEventListener('click',()=>this.openEdit(item));const toggle=scheduleNode('button','action-button',finished?'已結束':item?.enabled?'停用':'啟用');toggle.type='button';toggle.disabled=this._busy||!this._available||finished;toggle.setAttribute('aria-pressed',String(!!item?.enabled&&!finished));toggle.addEventListener('click',()=>this._setEnabled(item,!item.enabled));const remove=scheduleNode('button','action-button','刪除');remove.type='button';remove.disabled=this._busy||!this._available;remove.addEventListener('click',()=>this._delete(item));actions.append(edit,toggle,remove);card.append(actions);return card;}
 _renderHistory(){if(!this._historyList)return;this._historyList.replaceChildren();const rows=[...this._history].slice(0,20);if(!rows.length){this._historyList.append(scheduleNode('p','subtle','目前沒有執行紀錄。'));return;}for(const item of rows){const row=scheduleNode('article','schedule-history-item');const when=scheduleInstant(item?.at);const at=when?new Intl.DateTimeFormat('zh-TW',{timeZone:'Asia/Taipei',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}).format(when):'時間未記錄';row.append(scheduleNode('strong','',String(item?.name||'排程')),scheduleNode('time','',at),scheduleNode('span','chip',scheduleStatusLabel(item?.status)),scheduleNode('p','subtle',String(item?.text||'')));this._historyList.append(row);}}
 openNew(){if(!this._available||this._busy)return;if(!this._ready)this._init();this._editingId=null;this._fillForm(null);this._dialog.showModal();this._form.querySelector('#schedule-name').focus();}
 openEdit(item){if(!this._available||this._busy)return;this._editingId=item.id;this._fillForm(item);this._dialog.showModal();this._form.querySelector('#schedule-name').focus();}
 _fillForm(item){const q=id=>this._form.querySelector('#'+id);q('schedule-dialog-title').textContent=item?'編輯排程':'新增排程';q('schedule-name').value=String(item?.name||'');q('schedule-enabled').checked=item?!!item.enabled:true;q('schedule-kind').value=item?.kind==='weekly'?'weekly':'once';q('schedule-time').value=/^\d{2}:\d{2}$/.test(item?.time||'')?item.time:'08:00';q('schedule-date').value=/^\d{4}-\d{2}-\d{2}$/.test(item?.date||'')?item.date:scheduleToday();for(const checkbox of this._form.querySelectorAll('#schedule-day-options input'))checkbox.checked=Array.isArray(item?.weekdays)?item.weekdays.includes(Number(checkbox.value)):['1','2','3','4','5'].includes(checkbox.value);const event=item?.event||{};q('schedule-event').value=['music_play','music_stop','volume','lights','tts'].includes(event.type)?event.type:'music_play';this._refreshPlaylists(event.type==='music_play'?event.uri:'');q('schedule-volume').value=Number.isInteger(event.volume)?String(event.volume):'50';q('schedule-volume-value').textContent=q('schedule-volume').value+'%';q('schedule-light').value=event.light==='xuanguan'?'xuanguan':'dadeng';q('schedule-light-on').checked=event.on!==false;q('schedule-tts').value=typeof event.text==='string'?event.text:'';q('schedule-tts-count').textContent=q('schedule-tts').value.length+' / 800 字';q('schedule-dialog-error').hidden=true;this._syncKindFields();this._syncEventFields();}
 _eventFromForm(){const q=id=>this._form.querySelector('#'+id);const type=q('schedule-event').value;if(type==='music_play'){const uri=q('schedule-playlist').value==='__manual__'?q('schedule-uri').value.trim():q('schedule-playlist').value;if(!/^spotify:(?:track|playlist|album|artist):[A-Za-z0-9]{22}$/.test(uri))throw new Error('請選擇歌單或輸入有效的 Spotify URI。');return{type,uri};}if(type==='music_stop')return{type};if(type==='volume')return{type,volume:Number(q('schedule-volume').value)};if(type==='lights')return{type,light:q('schedule-light').value,on:q('schedule-light-on').checked};const text=q('schedule-tts').value.trim();if(!text||text.length>800)throw new Error('朗讀內容需為 1 至 800 字。');return{type:'tts',text};}
 async _save(){if(this._busy||!this._available)return;const q=id=>this._form.querySelector('#'+id);const error=q('schedule-dialog-error');error.hidden=true;let schedule;try{const name=q('schedule-name').value.trim();if(!name)throw new Error('請輸入排程名稱。');const kind=q('schedule-kind').value;const time=q('schedule-time').value;if(!/^\d{2}:\d{2}$/.test(time))throw new Error('請設定執行時間。');const weekdays=[...this._form.querySelectorAll('#schedule-day-options input:checked')].map(input=>Number(input.value));if(kind==='weekly'&&!weekdays.length)throw new Error('每週排程至少選擇一天。');if(kind==='once'&&!/^\d{4}-\d{2}-\d{2}$/.test(q('schedule-date').value))throw new Error('請設定單次排程日期。');schedule={...(this._editingId!==null&&this._editingId!==undefined?{id:this._editingId}:{}),name,enabled:q('schedule-enabled').checked,kind,date:kind==='once'?q('schedule-date').value:null,time,weekdays:kind==='weekly'?weekdays:[],event:this._eventFromForm()};}catch(e){error.textContent=scheduleMessage(e,'請檢查排程欄位。');error.hidden=false;return;}this._busy=true;this._render();q('schedule-save').disabled=true;error.hidden=true;try{const data=await this._hass.callApi('POST','mipod_voice/schedules',{action:'upsert',schedule});this._adopt(data);this._dialog.close();}catch(e){this._available=false;error.textContent=scheduleMessage(e,'操作結果尚未確認，請先重新同步；請勿立即重送。');error.hidden=false;}finally{this._busy=false;this._render();}}
 async _setEnabled(item,enabled){if(this._busy||!this._available)return;if(enabled&&scheduleIsFinished(item))return;this._busy=true;this._render();try{const data=await this._hass.callApi('POST','mipod_voice/schedules',{action:'enable',id:item.id,enabled});this._adopt(data);}catch{this._available=false;this._status.textContent='操作結果尚未確認，請重新同步後確認狀態。';}finally{this._busy=false;this._render();}}
 async _delete(item){if(this._busy||!window.confirm(`確定刪除「${String(item?.name||'未命名排程')}」？`))return;this._busy=true;this._render();try{const data=await this._hass.callApi('POST','mipod_voice/schedules',{action:'delete',id:item.id});this._adopt(data);}catch{this._available=false;this._status.textContent='刪除結果尚未確認，請重新同步後確認狀態。';}finally{this._busy=false;this._render();}}
}

if(!customElements.get('mipod-schedules'))customElements.define('mipod-schedules',MiPodSchedules);

/* Household ledger: integer cents, explicit drafts, monthly reports and revision history. */
function ledgerEl(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e;}
function ledgerAmount(cents){return new Intl.NumberFormat('zh-TW',{style:'currency',currency:'TWD',minimumFractionDigits:0,maximumFractionDigits:2}).format(cents/100);}
function ledgerCents(text){if(!/^\d+(?:\.\d{1,2})?$/.test(text))throw Error('請輸入最多兩位小數的正數金額。');const[a,b='']=text.split('.');const n=Number(a)*100+Number(b.padEnd(2,'0'));if(!Number.isSafeInteger(n)||n<=0||n>100000000)throw Error('金額需介於 0.01 與 1,000,000 元。');return n;}
const ledgerToday=()=>new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Taipei'});
const ledgerOptions=(values,selected='')=>values.map(v=>{const e=ledgerEl('option','',v);e.value=v;e.selected=v===selected;return e;});
class MiPodLedger extends HTMLElement{
 constructor(){super();this.attachShadow({mode:'open'});this._data={entries:[],pending:[],expense_cents:0,income_cents:0};}
 set client(h){this._hass=h;if(!this._ready)this._init();}
 connectedCallback(){clearInterval(this._timer);this._timer=setInterval(()=>{if(!document.hidden&&state.view==='app'&&!this._loading&&!this._busy&&!this.$('editor')?.open&&!this.$('budget-editor')?.open)this._load();},10000);}
 disconnectedCallback(){clearInterval(this._timer);}
 $(id){return this.shadowRoot.getElementById(id);}
 _init(){this._ready=true;this.shadowRoot.innerHTML=`<link rel="stylesheet" href="/assets/alarms.css?v=20261031-13">
 <div class="ledger-commandbar"><div><h2>收支帳本</h2><p class="subtle">新臺幣收支 · 音響與介面共用同一本帳</p></div><div class="row-actions"><label class="month-label">查看月份<input type="month" id="month" aria-label="記帳月份"></label><button class="action-button filled" id="add">新增收支 ＋</button></div></div>
 <div id="error" class="error-banner" role="alert" hidden></div><div id="pending"></div>
 <section class="ledger-summary"><article class="card green"><h2>本期支出</h2><div id="expense" class="ledger-total">—</div><p class="subtle" id="expense-count"></p></article><article class="card"><h2>本期收入</h2><div id="income" class="ledger-total">—</div><p class="subtle">已確認入帳的收入</p></article><article class="card"><h2>收支差額</h2><div id="balance" class="ledger-total">—</div><p class="subtle">所選條件的收入減支出</p></article></section>
 <section class="ledger-insights"><article class="card"><div class="card-head"><div><h2>每月預算</h2></div><button class="text-button" id="edit-budget">設定預算</button></div><div id="budget-value" class="budget-value">尚未設定</div><progress id="budget-progress" class="budget-progress" max="100" value="0" aria-label="每月支出預算使用比例"></progress><p id="budget-note" class="subtle"></p><p class="fine-print">依所選月份全部支出計算，不受下方搜尋篩選影響。</p></article><article class="card"><h2>支出分類</h2><div id="categories" class="category-bars"></div></article></section>
 <section class="card ledger-trend"><div class="card-head"><div><h2>每日收支</h2></div><span class="subtle">收入與支出趨勢</span></div><div id="trend" class="trend-bars" role="group" aria-label="每日收支，點選日期可篩選明細"></div></section>
 <section class="ledger-records"><div class="section-bar"><div><h2 class="section-title">收支明細 <span id="entry-count" class="count-label"></span></h2></div><div class="row-actions"><button class="text-button" id="refresh">重新同步</button><button class="text-button" id="export">匯出全部 CSV</button><button class="text-button" id="backup">下載帳本備份</button></div></div>
 <div class="ledger-filters"><label class="filter-query">搜尋用途或備註<input id="query" type="search" placeholder="例如：午餐、捷運" aria-label="搜尋帳目"></label><label>收支<select id="filter-kind"><option value="">全部收支</option><option value="expense">支出</option><option value="income">收入</option></select></label><label>類別<select id="filter-category"><option value="">全部類別</option></select></label><label>來源<select id="filter-source"><option value="">所有來源</option><option value="voice">音響語音</option><option value="ha">介面新增</option></select></label><label>付款方式<select id="filter-payment"><option value="">全部方式</option></select></label><label>開始日期<input id="start" type="date"></label><label>結束日期<input id="end" type="date"></label><button id="filter" class="action-button">套用篩選</button><button id="reset" class="text-button">重設</button></div><p id="scope" class="fine-print"></p><div id="entries" class="history-list"></div><button id="more" class="action-button load-more" hidden>載入更多明細</button></section>
 <section class="card voice-guide"><div><h2>語音記帳</h2><p>說完收支，小愛會先覆誦；再說「確認記帳」才入帳。</p><p class="subtle">草稿兩分鐘內有效，也會出現在這個頁面。說「取消記帳」即可取消。</p></div><div class="voice-examples"><p>「小愛同學，記帳午餐一百二十元」</p><p>「記帳收入薪資三萬元」</p><p>「今天花多少」 · 「這個月花多少」</p><p>「上一筆改成九十元」 · 「撤銷上一筆」</p><p class="fine-print">金額請說完整；「一百二」會要求補充。語音草稿的分類與付款方式可在入帳後更正。</p></div></section>
 <dialog id="editor" class="sheet"><form id="form"><h2 id="form-title">新增收支</h2><div class="columns"><label>收支<select id="kind"><option value="expense">支出</option><option value="income">收入</option></select></label><label>金額（新臺幣）<input id="amount" inputmode="decimal" required placeholder="例如 120"></label></div><label>用途<input id="note" required maxlength="120" placeholder="例如：午餐"></label><div class="columns"><label>日期<input id="date" type="date" required></label><label>類別<input id="category" list="category-options" maxlength="40" required></label></div><datalist id="category-options"></datalist><label>付款方式<input id="payment" list="payment-options" maxlength="40" required></label><datalist id="payment-options"></datalist><label>備註<textarea id="memo" maxlength="240" placeholder="補充店家、用途或其他資訊（選填）"></textarea></label><div id="form-error" class="error" role="alert"></div><div class="row-actions"><button id="save" class="action-button filled" type="submit">確認儲存</button><button class="action-button" id="cancel" type="button">取消</button></div></form></dialog>
 <dialog id="budget-editor" class="sheet"><form id="budget-form"><h2>設定每月支出預算</h2><p id="budget-month" class="subtle"></p><label>預算金額（新臺幣）<input id="budget-amount" inputmode="decimal" required placeholder="例如 15000"></label><p class="fine-print">輸入 0 取消這個月的預算，不會修改任何收支。</p><div id="budget-error" class="error" role="alert"></div><div class="row-actions"><button class="action-button filled" type="submit">儲存預算</button><button id="budget-cancel" class="action-button" type="button">取消</button></div></form></dialog>
 <dialog id="audit-dialog" class="sheet"><h2>異動紀錄</h2><div id="audit-list" class="history-list"></div><button id="audit-close" class="action-button">關閉</button></dialog>`;
 this.$('month').value=ledgerToday().slice(0,7);this._setMonth();this.$('month').onchange=()=>{this._setMonth();this._load();};
 this.$('add').onclick=()=>this._edit();this.$('cancel').onclick=()=>this.$('editor').close();this.$('filter').onclick=()=>this._load();this.$('reset').onclick=()=>{for(const id of ['query','filter-kind','filter-category','filter-source','filter-payment'])this.$(id).value='';this._setMonth();this._load();};this.$('query').onkeydown=e=>{if(e.key==='Enter')this._load();};this.$('more').onclick=()=>this._load(true);this.$('refresh').onclick=()=>this._load();this.$('export').onclick=()=>this._download('export','mipod-ledger.csv');this.$('backup').onclick=()=>this._download('backup','mipod-ledger.sqlite3');
 this.$('form').onsubmit=async e=>{e.preventDefault();this.$('form-error').textContent='';try{const entry={kind:this.$('kind').value,amount_cents:ledgerCents(this.$('amount').value.trim()),note:this.$('note').value.trim(),entry_date:this.$('date').value,category:this.$('category').value.trim(),payment_method:this.$('payment').value.trim(),memo:this.$('memo').value.trim(),...(this._editing?{operation:'amend',target_id:this._editing.id,target_revision:this._editing.revision}:{})};if(await this._act({action:'save',request_id:this._request,entry},'form-error'))this.$('editor').close();}catch(e){this.$('form-error').textContent=e.message;}};
 this.$('edit-budget').onclick=()=>{if(this._data.budget?.month!==this.$('month').value){this.$('error').textContent='請先完成這個月份的資料同步，再設定預算。';this.$('error').hidden=false;return;}this._budgetEditingMonth=this._data.budget.month;this.$('budget-month').textContent=this.$('month').value+' 的全部支出預算';this.$('budget-amount').value=String((this._data.budget?.amount_cents||0)/100);this.$('budget-error').textContent='';this.$('budget-editor').showModal();};this.$('budget-cancel').onclick=()=>this.$('budget-editor').close();this.$('budget-form').onsubmit=async e=>{e.preventDefault();try{const text=this.$('budget-amount').value.trim();const amount=/^0(?:\.0{1,2})?$/.test(text)?0:ledgerCents(text);if(await this._act({action:'set_budget',month:this._budgetEditingMonth,amount_cents:amount},'budget-error'))this.$('budget-editor').close();}catch(e){this.$('budget-error').textContent=e.message;}};this.$('audit-close').onclick=()=>this.$('audit-dialog').close();this._controls();this._load();}
 _setMonth(){const month=this.$('month').value||ledgerToday().slice(0,7);this.$('start').value=month+'-01';const[y,m]=month.split('-').map(Number);this.$('end').value=month+'-'+new Date(y,m,0).getDate();if(month===ledgerToday().slice(0,7))this.$('end').value=ledgerToday();}
 async _load(append=false){if(!this._hass)return;if(this._loading){this._reloadPending=true;return;}this._loading=true;this._controls();try{const offset=append?this._data.next_offset:0;if(append&&offset==null)return;const query=new URLSearchParams({start:this.$('start').value,end:this.$('end').value,month:this.$('month').value,q:this.$('query').value.trim(),kind:this.$('filter-kind').value,category:this.$('filter-category').value,source:this.$('filter-source').value,payment_method:this.$('filter-payment').value,offset:String(offset),limit:'100'});const next=await this._hass.callApi('GET','mipod_voice/ledger?'+query);if(this._reloadPending)return;if(append)next.entries=[...(this._data.entries||[]),...next.entries];this._data=next;this._available=true;this.$('error').hidden=true;this._render();}catch(e){this._available=false;this.$('error').textContent='帳本暫時無法讀取，畫面可能是上次資料；請重新同步。';this.$('error').hidden=false;}finally{this._loading=false;this._controls();if(this._reloadPending){this._reloadPending=false;queueMicrotask(()=>this._load());}}}
 async _act(data,errorId='error'){if(this._busy||!this._available||this._loading)return false;this._busy=true;this._controls();try{const d=await this._hass.callApi('POST','mipod_voice/ledger',data);if(!d.ok)throw Error(d.error||'帳本操作尚未完成。');await this._load();return true;}catch(e){this._available=false;this.$(errorId).textContent='操作結果尚未確認，請重新同步並核對資料後再操作。';this.$(errorId).hidden=false;return false;}finally{this._busy=false;this._controls();}}
 _controls(){for(const button of this.shadowRoot.querySelectorAll('button')){if(['refresh','cancel','budget-cancel','audit-close'].includes(button.id))continue;button.disabled=this._busy||this._loading||!this._available;}}
 _edit(entry){if(!this._available||this._busy||this._loading)return;this._editing=entry||null;this._request=crypto.randomUUID();this.$('form-title').textContent=entry?'更正收支':'新增收支';this.$('kind').value=entry?.kind||'expense';this.$('amount').value=entry?String(entry.amount_cents/100):'';this.$('note').value=entry?.note||'';this.$('date').value=entry?.entry_date||ledgerToday();this.$('date').max=ledgerToday();this.$('category').value=entry?.category||'其他';this.$('payment').value=entry?.payment_method||'未指定';this.$('memo').value=entry?.memo||'';this.$('form-error').textContent='';this.$('editor').showModal();}
 _choices(id,values){const select=this.$(id),selected=select.value;select.replaceChildren(select.options[0],...ledgerOptions([...new Set(values)]));select.value=selected;}
 _render(){const d=this._data;this.$('expense').textContent=ledgerAmount(d.expense_cents||0);this.$('income').textContent=ledgerAmount(d.income_cents||0);this.$('balance').textContent=ledgerAmount((d.income_cents||0)-(d.expense_cents||0));this.$('expense-count').textContent='目前篩選共 '+(d.total_count??d.entries?.length??0)+' 筆收支';
 const categories=[...new Set(['餐飲','交通','購物','居住','娛樂','醫療','學習','薪資','其他',...(d.choices?.category||[])])];const payments=[...new Set(['現金','信用卡','轉帳','電子支付','未指定',...(d.choices?.payment_method||[])])];this._choices('filter-category',categories);this._choices('filter-payment',payments);this.$('category-options').replaceChildren(...ledgerOptions(categories));this.$('payment-options').replaceChildren(...ledgerOptions(payments));
 const b=d.budget||{};const budget=b.amount_cents||0,spent=b.expense_cents||0;this.$('budget-value').textContent=budget?ledgerAmount(Math.abs(budget-spent))+(spent>budget?' 已超支':' 可運用'):'為這個月留點餘裕';this.$('budget-progress').value=budget?Math.min(100,spent/budget*100):0;this.$('budget-progress').classList.toggle('over-budget',!!budget&&spent>budget);this.$('budget-note').textContent=budget?`${b.month} · 已用 ${ledgerAmount(spent)}／預算 ${ledgerAmount(budget)}`:'設定每月預算，就能看見剩餘額度與超支提醒。';
 this._renderPending();this._renderCategories();this._renderTrend();this._renderEntries();this._controls();}
 _renderPending(){const box=this.$('pending');box.replaceChildren();for(const draft of this._data.pending||[]){const card=ledgerEl('article','card draft');card.append(ledgerEl('div','kicker','WAITING FOR YOUR CONFIRMATION'),ledgerEl('h2','','音響送來一筆待確認帳目'),ledgerEl('p','',draft.text),ledgerEl('p','subtle','尚未計入收支統計 · '+new Date(draft.expires_at*1000).toLocaleTimeString('zh-TW',{hour:'2-digit',minute:'2-digit',second:'2-digit'})+' 前有效'));const actions=ledgerEl('div','row-actions');for(const[label,action]of[['確認記帳','confirm'],['取消這筆','cancel']]){const button=ledgerEl('button','action-button'+(action==='confirm'?' filled':''),label);button.onclick=()=>this._act({action,draft_id:draft.draft_id});actions.append(button);}card.append(actions);box.append(card);}}
 _renderCategories(){const box=this.$('categories');box.replaceChildren();const rows=this._data.categories||[],total=this._data.expense_cents||0;for(const row of rows){const item=ledgerEl('button','category-row');item.type='button';const head=ledgerEl('span','category-label');head.append(ledgerEl('span','',row.category),ledgerEl('strong','',ledgerAmount(row.amount_cents)));const rail=ledgerEl('span','category-rail'),fill=ledgerEl('span','category-fill');fill.style.width=(total?row.amount_cents/total*100:0)+'%';rail.append(fill);item.append(head,rail);item.onclick=()=>{this.$('filter-category').value=row.category;this._load();};box.append(item);}if(!rows.length)box.append(ledgerEl('p','subtle','還沒有支出紀錄，新增後會顯示分類分布。'));}
 _renderTrend(){const box=this.$('trend');box.replaceChildren();const rows=this._data.daily||[],max=Math.max(1,...rows.flatMap(r=>[r.expense_cents,r.income_cents]));for(const row of rows){const button=ledgerEl('button','trend-day');button.type='button';button.setAttribute('aria-label',row.date+' 支出 '+ledgerAmount(row.expense_cents)+'，收入 '+ledgerAmount(row.income_cents));button.title=button.getAttribute('aria-label');const bars=ledgerEl('span','trend-pair');for(const kind of ['expense','income']){const bar=ledgerEl('i','trend-bar '+kind);bar.style.height=Math.max(row[kind+'_cents']?3:0,row[kind+'_cents']/max*80)+'px';bars.append(bar);}button.append(bars,ledgerEl('span','',row.date.slice(5)));button.onclick=()=>{this.$('start').value=row.date;this.$('end').value=row.date;this._load();};box.append(button);}if(!rows.length)box.append(ledgerEl('p','subtle','開始記帳後，這裡會顯示每天的收支變化。'));}
 _renderEntries(){const d=this._data,box=this.$('entries');box.replaceChildren();this.$('entry-count').textContent=(d.total_count??d.entries?.length??0)+' 筆';this.$('scope').textContent=d.start&&d.end?`${d.start} 至 ${d.end} · 顯示 ${d.entries?.length||0} 筆 · 統計涵蓋全部符合條件的帳目`:'';this.$('more').hidden=d.next_offset==null;let previous='';for(const row of d.entries||[]){if(row.entry_date!==previous){box.append(ledgerEl('h3','ledger-day-heading',row.entry_date));previous=row.entry_date;}const item=ledgerEl('article','ledger-entry ledger-entry-v2'),label=ledgerEl('div','ledger-entry-label');label.append(ledgerEl('strong','',row.note),ledgerEl('div','subtle',row.category+' · '+(row.payment_method||'未指定')+' · '+(row.source==='voice'?'音響語音':'介面')));if(row.memo)label.append(ledgerEl('p','ledger-memo',row.memo));const value=ledgerEl('strong','ledger-value'+(row.kind==='income'?' income':''),(row.kind==='income'?'+':'−')+ledgerAmount(row.amount_cents));const actions=ledgerEl('div','row-actions');for(const[name,fn]of[['更正',()=>this._edit(row)],['紀錄',()=>this._audit(row)],['撤銷',()=>{if(confirm('撤銷「'+row.note+'」'+ledgerAmount(row.amount_cents)+'？會保留異動紀錄。'))this._act({action:'save',request_id:crypto.randomUUID(),entry:{operation:'void',target_id:row.id,target_revision:row.revision}});}]]){const button=ledgerEl('button','text-button',name);button.onclick=fn;actions.append(button);}item.append(label,value,actions);box.append(item);}if(!d.entries?.length)box.append(ledgerEl('div','empty-state','這段時間沒有符合條件的帳目。\n新增一筆收支、用音響記帳，或調整篩選條件。'));}
 async _audit(row){const box=this.$('audit-list');box.replaceChildren(ledgerEl('p','subtle','正在讀取…'));this.$('audit-dialog').showModal();try{const d=await this._hass.callApi('POST','mipod_voice/ledger',{action:'audit',entry_id:row.id});box.replaceChildren();for(const event of d.audit||[]){const item=ledgerEl('article','audit-item'),before=event.before_json,after=event.after_json;item.append(ledgerEl('strong','',({create:'新增帳目',amend:'更正帳目',void:'撤銷帳目'})[event.operation]||'帳目異動'),ledgerEl('p','subtle',new Date(event.at*1000).toLocaleString('zh-TW')));if(before)item.append(ledgerEl('p','',`變更前：${before.note} · ${ledgerAmount(before.amount_cents)} · ${before.category} · ${before.payment_method||'未指定'}${before.memo?' · '+before.memo:''}`));if(after)item.append(ledgerEl('p','',`變更後：${after.note} · ${ledgerAmount(after.amount_cents)} · ${after.category} · ${after.payment_method||'未指定'}${after.memo?' · '+after.memo:''} · ${after.voided?'已撤銷':'有效'}`));box.append(item);}if(!d.audit?.length)box.append(ledgerEl('p','subtle','這筆帳目沒有可顯示的異動。'));}catch{box.replaceChildren(ledgerEl('p','error','無法讀取異動紀錄，請稍後再試。'));}}
 async _download(kind,filename){try{const epoch=state.recordsEpoch;if(state.view!=='app')return;const response=await fetch('/api/ledger/'+kind,{credentials:'same-origin',cache:'no-store',redirect:'error'});if(response.status===401){sessionLost();return;}if(!response.ok)throw Error();const blob=await response.blob();if(state.view!=='app'||epoch!==state.recordsEpoch)return;const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=filename;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch{this.$('error').textContent='下載未完成，請稍後重試。';this.$('error').hidden=false;}}
}
if(!customElements.get('mipod-ledger'))customElements.define('mipod-ledger',MiPodLedger);

class MiPodConversations extends HTMLElement {
 constructor(){super();this.attachShadow({mode:'open'});this._entries=[];this._visible=10;this._available=false;}
 set client(client){this._client=client;if(!this._ready){this._ready=true;this.shadowRoot.innerHTML=`<link rel="stylesheet" href="/assets/alarms.css?v=20261031-13"><section class="card records-panel"><div class="record-head"><h2>最近對話</h2><button id="refresh">重新同步</button></div><p class="subtle">保留最近 100 筆文字紀錄；不含錄音。</p><p id="status" role="status">等待同步</p><div id="entries"></div><button id="more" hidden>顯示更多對話</button></section>`;this.shadowRoot.getElementById('refresh').onclick=()=>this._load();this.shadowRoot.getElementById('more').onclick=()=>{this._visible+=10;this._render();};}this._load();}
 connectedCallback(){this._timer=setInterval(()=>{if(!document.hidden&&state.view==='app'&&!this._loading&&!this._busy)this._load();},10000);}
 disconnectedCallback(){clearInterval(this._timer);}
 async _load(){if(!this._client||this._loading||this._busy)return;this._loading=true;this._render();try{const data=await this._client('GET','/api/conversations');if(!Array.isArray(data.entries))throw Error();this._entries=data.entries;this._available=true;this.shadowRoot.getElementById('status').textContent='已同步 · '+data.entries.length+' 筆';}catch{this._available=false;this.shadowRoot.getElementById('status').textContent='無法同步；畫面可能是上次資料，已停用刪除。';}finally{this._loading=false;this._render();}}
 _render(){const box=this.shadowRoot.getElementById('entries');box.replaceChildren();this.shadowRoot.getElementById('more').hidden=this._visible>=this._entries.length;for(const row of [...this._entries].reverse().slice(0,this._visible)){const item=ledgerEl('article','conversation-entry');const head=ledgerEl('div','record-head');const label=({processing:'處理中',speaking:'回答中',complete:'已完成',error:'發生錯誤',interrupted:'已中斷'})[row.status]||'未知狀態';const time=ledgerEl('time','subtle');const d=new Date(row.updated_at||row.created_at);time.textContent=Number.isNaN(d.getTime())?'時間未提供':d.toLocaleString('zh-TW');head.append(time,ledgerEl('span','chip',label));if(row.source==='test')head.append(ledgerEl('span','chip','測試'));item.append(head,ledgerEl('p','conversation-heard','你：'+(row.heard||'尚無辨識文字')),ledgerEl('p','conversation-reply','MiSound：'+(row.reply||'尚無回覆')));if(row.error)item.append(ledgerEl('p','error',row.error));const button=ledgerEl('button','','刪除此筆');button.disabled=!this._available||this._busy||this._loading;button.onclick=()=>this._delete(row);item.append(button);box.append(item);}if(!this._entries.length)box.append(ledgerEl('p','subtle',this._available?'尚無對話紀錄。':'尚未取得紀錄。'));}
 async _delete(row){if(this._busy||!this._available||!confirm('刪除這筆對話文字紀錄？'))return;this._busy=true;this._render();try{const data=await this._client('DELETE','/api/conversations',{id:row.id});if(data.ok!==true)throw Error();this._busy=false;await this._load();}catch{this._available=false;this.shadowRoot.getElementById('status').textContent='刪除結果尚未確認；請重新同步後核對紀錄。';}finally{this._busy=false;this._render();}}
}
customElements.define('mipod-conversations',MiPodConversations);
function loadRecords(){
 const call=async(method,path,payload)=>{if(state.view!=='app')throw Error('請先登入。');const epoch=state.recordsEpoch;const {data}=await authed(method,path,payload?{json:payload}:{});if(state.view!=='app'||epoch!==state.recordsEpoch)throw Error('工作階段已變更。');return data;};
 const conversations=document.querySelector('mipod-conversations');conversations.client=call;
 const ledger=document.querySelector('mipod-ledger');
 if(!ledger._hass)ledger.client={callApi:(method,path,payload)=>call(method,'/api/ledger'+(path.includes('?')?'?'+path.split('?')[1]:''),payload)};
 else ledger._load();
}

  let volumeBusy = false, volumeAvailable = false, volumeAlarm = false, volumeDirty = false, volumeNeedsRefresh = false;
  function volumeControls() {
    const disabled = state.view !== "app" || volumeBusy || !volumeAvailable || volumeAlarm || volumeNeedsRefresh;
    $("volume-input").disabled = disabled;
    $("volume-apply").disabled = disabled;
    $("volume-refresh").disabled = volumeBusy;
  }
  function renderVolume(data) {
    if (data.device !== "pod-1" || !Number.isInteger(data.volume) || data.volume < 0 || data.volume > 100 || typeof data.alarm_active !== "boolean") throw Error("invalid volume");
    volumeAvailable = true; volumeAlarm = data.alarm_active;
    $("volume-status").textContent = `目前音量 ${data.volume}%${volumeAlarm ? " · 鬧鐘響鈴中" : ""}`;
    if (!volumeDirty) $("volume-input").value = String(data.volume);
  }
  async function loadVolume(manual = false) {
    if (state.view !== "app" || volumeBusy || (volumeNeedsRefresh && !manual)) return;
    volumeBusy = true; volumeControls(); const epoch = state.recordsEpoch;
    try {
      const {data} = await authed("GET", "/api/speaker");
      if (state.view !== "app" || epoch !== state.recordsEpoch) return;
      renderVolume(data); volumeNeedsRefresh = false;
      if (manual) $("volume-message").textContent = "已重新讀取音響回報。";
    } catch (error) {
      if (epoch !== state.recordsEpoch) return;
      volumeAvailable = false;
      if (!error.sessionLost && state.view === "app") $("volume-status").textContent = "目前音量未知，請重新讀取。";
    } finally { volumeBusy = false; volumeControls(); }
  }
  $("volume-input").addEventListener("input", () => { volumeDirty = true; $("volume-message").textContent = "尚未套用。"; });
  $("volume-refresh").addEventListener("click", () => void loadVolume(true));
  $("volume-form").addEventListener("submit", async event => {
    event.preventDefault();
    if (state.view !== "app" || volumeBusy || !volumeAvailable || volumeAlarm || volumeNeedsRefresh) return;
    const text = $("volume-input").value, value = Number(text);
    if (!text || !Number.isInteger(value) || value < 0 || value > 100) return;
    volumeBusy = true; volumeControls(); const epoch = state.recordsEpoch;
    $("volume-message").textContent = "正在套用，請稍候…";
    try {
      const {data} = await authed("POST", "/api/speaker", {json:{volume:value}});
      if (state.view !== "app" || epoch !== state.recordsEpoch) return;
      renderVolume(data);
      volumeDirty = false; $("volume-input").value = String(data.volume);
      $("volume-message").textContent = data.volume === value ? `音響回報音量 ${data.volume}%。` : `音響目前回報 ${data.volume}%，請確認設定。`;
    } catch (error) {
      if (epoch !== state.recordsEpoch) return;
      volumeAvailable = false; volumeNeedsRefresh = true;
      if (!error.sessionLost && state.view === "app") {
        $("volume-status").textContent = "目前音量未知";
        $("volume-message").textContent = "尚未確認套用結果，請先重新讀取音量再操作。";
      }
    } finally { volumeBusy = false; volumeControls(); }
  });
  setInterval(() => { if (document.visibilityState === "visible" && document.activeElement !== $("volume-input")) void loadVolume(); }, 15000);

  function loadAutomation() {
    void loadVolume();
    void loadNight();
    const card = document.querySelector('mipod-schedules');
    if (!card._hass) card.client = {callApi: async (method, path, payload) => {
      if (state.view !== 'app') throw new Error('請先登入。');
      const endpoint = path.endsWith('alarm_playlists') ? '/api/alarm-playlists' : '/api/schedules';
      const {data} = await authed(method, endpoint, payload ? {json:payload} : {});
      if (state.view !== 'app') throw new Error('請先登入。');
      return data;
    }};
    else void card._load(true);
    loadRecords();
    loadFeatures();
    void loadLights();
  }
  let lightsLoading = false, lightsBusy = false, lightsAt = 0;
  async function loadLights() {
    if (state.view !== 'app' || lightsLoading || lightsBusy) return;
    const epoch = state.recordsEpoch;
    lightsLoading = true;
    try {
      const {data} = await authed('GET', '/api/lights');
      if (state.view !== 'app' || epoch !== state.recordsEpoch || lightsBusy) return;
      if (data.ok !== true || !Array.isArray(data.lights) || data.lights.length !== 2 ||
          new Set(data.lights.map(item => item?.id)).size !== 2 ||
          !['dadeng', 'xuanguan'].every(id => data.lights.some(item => item?.id === id)) ||
          data.lights.some(item => typeof item.name !== 'string' ||
            ['available', 'uncertain', 'calibration_required', 'assumed_on'].some(key => typeof item[key] !== 'boolean'))) throw new Error();
      lightsAt = Date.now();
      const calibrationActions = $('light-calibration-actions');
      calibrationActions.replaceChildren();
      for (const item of data.lights) {
        if (!['dadeng','xuanguan'].includes(item.id)) continue;
        const row = $('light-' + item.id);
        row.querySelector('p').textContent = item.calibration_required ? '狀態需要校正，無法確認燈是否亮起' : !item.available ? '無法讀取狀態' : item.uncertain ? '狀態需要校正' : item.assumed_on ? '推定開啟' : '推定關閉';
        row.querySelectorAll('button').forEach(button => {
          button.disabled = !item.available || item.uncertain;
          if (item.available && !item.uncertain && typeof item.assumed_on === 'boolean') {
            button.dataset.on = String(!item.assumed_on);
            button.textContent = item.assumed_on ? '關閉' : '開啟';
            button.setAttribute('aria-label', item.name + button.textContent);
          } else {
            delete button.dataset.on;
            button.disabled = true;
            button.textContent = '切換燈光';
            button.removeAttribute('aria-label');
          }
        });
        if (item.calibration_required) {
          for (const [on, label] of [[true, '目前亮著'], [false, '目前熄滅']]) {
            const button = el('button', 'btn', `${item.name}：${label}`);
            button.type = 'button';
            button.addEventListener('click', () => void calibrateLight(item.id, item.name, on));
            calibrationActions.append(button);
          }
        }
      }
      $('light-calibration').hidden = !calibrationActions.childElementCount;
      $('lights-status').textContent = '已同步；顯示推定狀態，並非硬體回報。';
    } catch {
      if (state.view !== 'app' || epoch !== state.recordsEpoch) return;
      lightsAt = 0;
      $('lights-status').textContent = '無法讀取燈光，已停用控制；請重新同步。';
      document.querySelectorAll('[data-light]').forEach(b => b.disabled = true);
      $('light-calibration').hidden = true;
    } finally {
      lightsLoading = false;
      if (epoch !== state.recordsEpoch && state.view === 'app') void loadLights();
    }
  }
  async function calibrateLight(light, name, on) {
    if (state.view !== 'app' || lightsBusy || lightsLoading || !lightsAt || Date.now() - lightsAt > 45000) return;
    if (!window.confirm(`請確認現場${name}目前${on ? '亮著' : '熄滅'}。要記錄這個狀態嗎？`)) return;
    const epoch = state.recordsEpoch;
    lightsBusy = true;
    document.querySelectorAll('[data-light], #light-calibration-actions button').forEach(b => b.disabled = true);
    let confirmed = false;
    try {
      const {data} = await authed('POST', '/api/lights', {json:{action:'calibrate', light, on}});
      if (state.view !== 'app' || epoch !== state.recordsEpoch) return;
      if (data.ok !== true) throw new Error();
      confirmed = true;
      $('lights-status').textContent = '已記錄現場燈況，正在重新同步。';
    } catch {
      if (state.view !== 'app' || epoch !== state.recordsEpoch) return;
      $('lights-status').textContent = '無法確認校正結果；請重新同步後查看狀態。';
    } finally {
      lightsBusy = false; lightsAt = 0;
      if (confirmed || (epoch !== state.recordsEpoch && state.view === 'app')) void loadLights();
    }
  }
  document.querySelectorAll('[data-light]').forEach(button => button.addEventListener('click', async () => {
    if (button.disabled || !['true', 'false'].includes(button.dataset.on) || state.view !== 'app' || lightsBusy || lightsLoading || !lightsAt || Date.now() - lightsAt > 45000) return;
    const epoch = state.recordsEpoch;
    lightsBusy = true;
    document.querySelectorAll('[data-light], #light-calibration-actions button').forEach(b => b.disabled = true);
    try {
      const {data} = await authed('POST', '/api/lights', {json:{light:button.dataset.light,on:button.dataset.on === 'true'}});
      if (state.view !== 'app' || epoch !== state.recordsEpoch) return;
      if (data.ok !== true) throw new Error();
      $('lights-status').textContent = '控制已完成，請重新同步推定狀態。';
    } catch {
      if (state.view !== 'app' || epoch !== state.recordsEpoch) return;
      $('lights-status').textContent = '控制結果尚未確認；請先確認現場燈光，請勿立即重送。';
    } finally {
      lightsBusy = false; lightsAt = 0;
      if (epoch !== state.recordsEpoch && state.view === 'app') void loadLights();
      // Explicit refresh confirms the current state; never retry a pulse.
    }
  }));
  $('lights-refresh').addEventListener('click', () => void loadLights());
  setInterval(() => {
    if (state.view !== 'app' || document.hidden || lightsBusy) return;
    if (lightsAt && Date.now()-lightsAt > 45000) {
      document.querySelectorAll('[data-light]').forEach(b => b.disabled = true);
      $('lights-status').textContent = '狀態已過期，正在重新同步。';
    }
    // A write outcome requires explicit refresh before another command.
    if (lightsAt) void loadLights();
  }, 15000);

  let queueBusy = false, queueSequence = 0, queueValue = null, queueTracks = new Map();
  function resetMusicQueue() {
    queueSequence += 1; queueBusy = false; queueValue = null; queueTracks.clear();
    $("queue-tracks").replaceChildren(); $("queue-status").textContent = "尚未讀取。";
    $("queue-refresh").disabled = false;
  }
  function queueControls() {
    $("queue-refresh").disabled = queueBusy;
    $("queue-tracks").querySelectorAll('button').forEach(button => { button.disabled = queueBusy || !queueValue; });
  }
  function renderMusicQueue() {
    $("queue-tracks").replaceChildren();
    if (!queueValue) return;
    queueValue.next.forEach((row, index) => {
      const item = document.createElement('li'), title = document.createElement('strong'), detail = document.createElement('p');
      const metadata = queueTracks.get(row.id);
      title.textContent = metadata?.name || (row.id === 'spotify:delimiter' ? '接續播放區段' : row.id);
      detail.textContent = [metadata?.artists?.join('、'), row.provider === 'queue' ? '加入的歌曲' : '歌單接續'].filter(Boolean).join(' · ');
      item.append(title, detail);
      if (row.id !== 'spotify:delimiter') {
        for (const [label, move] of [['移除', null], ['往前移', -1], ['往後移', 1]]) {
          const target = index + (move || 0);
          if (move !== null && (target < 0 || target >= queueValue.next.length || queueValue.next[target].id === 'spotify:delimiter')) continue;
          const button = document.createElement('button'); button.type = 'button'; button.className = 'btn'; button.textContent = label;
          button.setAttribute('aria-label', `${label}第 ${index + 1} 首 ${metadata?.name || '歌曲'}`);
          button.addEventListener('click', () => {
            if (queueBusy || !queueValue) return;
            const order = queueValue.next.map((_, i) => i);
            if (move === null) order.splice(index, 1);
            else [order[index], order[target]] = [order[target], order[index]];
            void editMusicQueue(order);
          });
          item.append(button);
        }
      }
      $("queue-tracks").append(item);
    });
  }
  async function loadMusicQueue() {
    if (state.view !== 'app' || queueBusy) return;
    const sequence = ++queueSequence, epoch = state.recordsEpoch;
    queueBusy = true; queueValue = null; queueControls();
    $("queue-tracks").replaceChildren(); $("queue-status").textContent = '正在讀取 Spotify 佇列…';
    try {
      const {data} = await authed('GET', '/api/music-queue');
      if (state.view !== 'app' || epoch !== state.recordsEpoch || sequence !== queueSequence) return;
      if (data.queue === null) { $("queue-status").textContent = '播放器尚未回報佇列；開始播放後可重新讀取。'; return; }
      const queue = data.queue;
      if (!queue || queue.source !== 'spotify_connect' || queue.scope !== 'loaded_window' || !Array.isArray(queue.next)
          || !queue.next.every(row => row && typeof row.id === 'string' && typeof row.provider === 'string')
          || !Number.isSafeInteger(queue.observed_at_ms)) throw Error();
      queueValue = queue;
      queueTracks = new Map((Array.isArray(data.tracks) ? data.tracks : []).filter(row => row && typeof row.id === 'string' && typeof row.name === 'string').map(row => [row.id, row]));
      renderMusicQueue();
      const count = queue.next.filter(row => row.id !== 'spotify:delimiter').length;
      $("queue-status").textContent = `已載入 ${count} 首 · 佇列最後變更 ${new Date(queue.observed_at_ms).toLocaleString('zh-TW')}。`;
    } catch {
      if (state.view === 'app' && sequence === queueSequence) $("queue-status").textContent = '目前無法取得佇列，請稍後重新讀取。';
    } finally {
      if (sequence === queueSequence) { queueBusy = false; queueControls(); }
    }
  }
  async function editMusicQueue(order) {
    if (state.view !== 'app' || queueBusy || !queueValue) return;
    const expected = queueValue, sequence = ++queueSequence, epoch = state.recordsEpoch;
    queueBusy = true; queueControls();
    $("queue-status").textContent = '正在更新佇列…';
    let applied = false;
    try {
      const {data} = await authed('POST', '/api/music-queue', {json: {action: 'queue_edit', expected, order}});
      if (state.view !== 'app' || epoch !== state.recordsEpoch || sequence !== queueSequence) return;
      if (data.applied !== true) throw Error();
      applied = true;
    } catch (error) {
      if (state.view === 'app' && sequence === queueSequence) {
        $("queue-status").textContent = error.status === 409 ? '佇列已變更或播放器忙碌，請重新讀取後再操作。' : '更新結果尚未確認；請先重新讀取佇列，不會自動重送。';
      }
    } finally {
      if (sequence === queueSequence) {
        queueBusy = false; queueValue = null; queueControls();
        if (applied) void loadMusicQueue();
      }
    }
  }
  $("queue-refresh").addEventListener('click', () => void loadMusicQueue());

  let musicBusy = false, musicSequence = 0;
  const musicQueued = new Set(), musicUnknown = new Set();
  function resetMusic() {
    resetMusicQueue();
    musicSequence += 1; musicBusy = false; musicQueued.clear(); musicUnknown.clear();
    $("music-query").value = ""; $("music-results").replaceChildren();
    $("music-status").textContent = "請輸入歌名或歌手。";
    $("music-search").disabled = false;
  }
  function musicControls() {
    $("music-search").disabled = musicBusy;
    $("music-results").querySelectorAll('button').forEach(button => {
      button.disabled = musicBusy || musicQueued.has(button.dataset.id) || musicUnknown.has(button.dataset.id);
    });
  }
  function musicTrack(row) {
    return row && typeof row.name === 'string' && /^spotify:track:[A-Za-z0-9]{22}$/.test(row.id) && Array.isArray(row.artists);
  }
  $("music-form").addEventListener('submit', async event => {
    event.preventDefault();
    if (state.view !== 'app' || musicBusy) return;
    const query = $("music-query").value.trim();
    if (query.length < 2 || query.length > 180) { $("music-status").textContent = "請輸入 2 至 180 字。"; return; }
    const seq = ++musicSequence, epoch = state.recordsEpoch;
    musicBusy = true; musicControls(); $("music-results").replaceChildren();
    $("music-status").textContent = "正在搜尋…";
    try {
      const {data} = await authed('POST', '/api/music', {json:{action:'search', query}});
      if (state.view !== 'app' || seq !== musicSequence || epoch !== state.recordsEpoch) return;
      if (data.ok !== true || !Array.isArray(data.tracks) || !data.tracks.every(musicTrack)) throw Error();
      for (const row of data.tracks) {
        const item = document.createElement('li'), name = document.createElement('strong'), detail = document.createElement('p'), button = document.createElement('button');
        name.textContent = row.name; detail.textContent = [...row.artists, row.album].filter(Boolean).join(' · ');
        button.className = 'btn'; button.type = 'button'; button.dataset.id = row.id;
        button.textContent = musicQueued.has(row.id) ? '已加入佇列' : musicUnknown.has(row.id) ? '結果待確認' : '加入佇列';
        button.addEventListener('click', () => void queueMusic(row, button));
        item.append(name, detail, button); $("music-results").append(item);
      }
      $("music-status").textContent = data.tracks.length ? `找到 ${data.tracks.length} 首，請確認歌名與歌手。` : '沒有找到歌曲，請換個關鍵字。';
    } catch {
      if (state.view === 'app' && seq === musicSequence) $("music-status").textContent = '搜尋暫時無法使用，請稍後重試。';
    } finally {
      if (seq === musicSequence) { musicBusy = false; musicControls(); }
    }
  });
  async function queueMusic(row, button) {
    if (state.view !== 'app' || musicBusy || musicQueued.has(row.id) || musicUnknown.has(row.id)) return;
    const seq = ++musicSequence, epoch = state.recordsEpoch;
    musicBusy = true; musicControls(); $("music-status").textContent = `正在加入「${row.name}」…`;
    try {
      const {data} = await authed('POST', '/api/music', {json:{action:'queue', song_id:row.id}});
      if (state.view !== 'app' || seq !== musicSequence || epoch !== state.recordsEpoch) return;
      if (data.ok !== true || data.queued !== true || data.song?.id !== row.id) throw Error();
      void loadMusicQueue();
      musicQueued.add(row.id); button.textContent = '已加入佇列';
      $("music-status").textContent = `服務已接受「${row.name}」加入佇列；可在 Spotify 確認。`;
    } catch {
      if (state.view === 'app' && seq === musicSequence) {
        musicUnknown.add(row.id); button.textContent = '結果待確認';
        $("music-status").textContent = '加入結果尚未確認，未自動重送。請在 Spotify 確認佇列；本次登入期間暫停重加這首歌曲。';
      }
    } finally {
      if (seq === musicSequence) { musicBusy = false; musicControls(); }
    }
  }


  let nightBusy = false, nightAvailable = false, nightSequence = 0;
  const nightKeys = ['enabled', 'dim_light', 'lower_volume', 'start', 'stop'];
  function nightControls() {
    $('night-fields').disabled = nightBusy || !nightAvailable || state.view !== 'app';
    $('night-save').disabled = $('night-fields').disabled;
    $('night-refresh').disabled = nightBusy;
  }
  function nightReset() {
    ++nightSequence; nightBusy = false; nightAvailable = false;
    $('night-form').reset(); $('night-status').textContent = '尚未讀取設定。'; nightControls();
  }
  async function loadNight(payload) {
    if (state.view !== 'app' || nightBusy) return;
    const seq = ++nightSequence, epoch = state.recordsEpoch;
    nightBusy = true; nightControls();
    $('night-status').textContent = payload ? '正在儲存並讀回設定…' : '正在讀取設定…';
    try {
      const {data} = await authed(payload ? 'POST' : 'GET', '/api/nightmode', payload ? {json:payload} : {});
      if (seq !== nightSequence || epoch !== state.recordsEpoch || state.view !== 'app') return;
      if (data.ok !== true || nightKeys.slice(0,3).some(k => typeof data[k] !== 'boolean') || nightKeys.slice(3).some(k => !/^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(data[k])) || data.start === data.stop || (payload && nightKeys.some(k => payload[k] !== data[k]))) throw Error();
      for (const key of nightKeys) { const input = $('night-'+key); if (input.type === 'checkbox') input.checked = data[key]; else input.value = data[key]; }
      nightAvailable = true;
      $('night-status').textContent = payload ? '已儲存，並讀回音響設定確認。' : '已讀取第一台音響設定。';
    } catch {
      if (seq !== nightSequence || epoch !== state.recordsEpoch || state.view !== 'app') return;
      nightAvailable = false;
      $('night-status').textContent = payload ? '儲存結果尚未確認，未自動重送。請重新讀取後確認。' : '無法讀取設定，請稍後重新讀取。';
    } finally { if (seq === nightSequence) { nightBusy = false; nightControls(); } }
  }
  $('night-refresh').addEventListener('click', () => void loadNight());
  $('night-form').addEventListener('submit', event => {
    event.preventDefault(); if (nightBusy || !nightAvailable) return;
    const payload = Object.fromEntries(nightKeys.map(key => { const i = $('night-'+key); return [key, i.type === 'checkbox' ? i.checked : i.value]; }));
    if (payload.start === payload.stop) { $('night-status').textContent = '開始與結束時間必須不同。'; return; }
    void loadNight(payload);
  });


  const setupGuide = window.MiPodSetup.create({request: () => authed('GET', setupGuide.endpoint()), active: () => state.view === 'app'});
  function resetFeatures() {
    setupGuide.reset();
    for (const tag of ['mipod-chat','mipod-intelligence']) {
      const old = document.querySelector(tag);
      old.replaceWith(document.createElement(tag));
    }
    resetManagement();
    $('settings-values').replaceChildren(); $('settings-status').textContent = '尚未讀取。';
  }
  function loadFeatures() {
    const epoch = state.recordsEpoch;
    const client = { callApi: async (method, path, payload) => {
      if (state.view !== 'app' || state.recordsEpoch !== epoch) throw Error('工作階段已變更。');
      const allowed = /^mipod_voice\/(chat|speak|intelligence)(\?topic=[^#]*)?$/.exec(path);
      if (!allowed) throw Error('不支援此操作。');
      const {data} = await authed(method, '/api/' + path.slice('mipod_voice/'.length), payload ? {json:payload} : {});
      if (state.view !== 'app' || state.recordsEpoch !== epoch) throw Error('工作階段已變更。');
      return data;
    }};
    for (const tag of ['mipod-chat','mipod-intelligence']) {
      const card = document.querySelector(tag);
      if (!card._hass) card.hass = client;
    }
    void loadSettings();
    setupGuide.start();
    for (const name of ['entities','integrations']) if (!managementState[name].initialized) { managementState[name].initialized=true; void loadManagement(name); }
  }
  let settingsSequence = 0;
  async function loadSettings() {
    if (state.view !== 'app') return;
    const seq = ++settingsSequence, epoch = state.recordsEpoch;
    $('settings-refresh').disabled = true;
    try {
      const {data} = await authed('GET','/api/settings');
      if (seq !== settingsSequence || state.view !== 'app' || epoch !== state.recordsEpoch) return;
      if (data.ok !== true) throw Error();
      $('settings-values').replaceChildren();
      for (const [label,value] of [['服務', data.state],['時區',data.timezone],['地點',data.location_name],['連接器版本',data.version]]) {
        const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=label;dd.textContent=value || '未提供';$('settings-values').append(dt,dd);
      }
      $('settings-status').textContent='已讀取服務狀態。';
    } catch { if (seq===settingsSequence && epoch===state.recordsEpoch && state.view==='app') $('settings-status').textContent='無法讀取服務狀態，請稍後重試。'; }
    finally { if(seq===settingsSequence) $('settings-refresh').disabled=false; }
  }
  $('settings-refresh').addEventListener('click',()=>void loadSettings());

  const managementState = Object.fromEntries(['entities','integrations'].map(name=>[name,{rows:[],busy:false,available:false,seq:0}]));
  function resetManagement() {
    for (const [name,m] of Object.entries(managementState)) {
      m.seq++;m.rows=[];m.busy=false;m.available=false;m.initialized=false;
      $(name+'-list').replaceChildren();$(name+'-status').textContent='尚未讀取。';$(name+'-refresh').disabled=false;
    }
    $('entities-search').value=''; $('integrations-search').value='';
    resetIntegrationFlow();
    handlersState.seq++; handlersState.rows=[]; $('handlers-list').replaceChildren(); $('handlers-search').value=''; $('handlers-status').textContent='尚未讀取。'; $('handlers-refresh').disabled=false;
  }
  function renderManagement(name) {
    const m=managementState[name],box=$(name+'-list');box.replaceChildren();
    const filter=$(name+'-search').value.trim().toLowerCase();
    for (const row of m.rows) {
      const key=name==='entities'?row.entity_id:row.entry_id;
      const title=name==='entities'?row.name:(row.title||row.domain);
      if(filter && !(title+' '+key+' '+(row.domain||'')).toLowerCase().includes(filter))continue;
      const article=document.createElement('article'),heading=document.createElement('strong'),detail=document.createElement('p');
      heading.textContent=title;detail.textContent=(name==='entities'?key:row.domain)+' · '+row.state;
      article.className='card stack';detail.className='hint';article.append(heading,detail);
      if(name==='integrations' && (row.supports_options || row.supports_reconfigure)) { const capability=document.createElement('p'); capability.className='hint'; capability.textContent='此整合支援'+[row.supports_options?'選項設定':'',row.supports_reconfigure?'重新設定':''].filter(Boolean).join('、')+'；目前支援基本表單、步驟選單與處理進度。'; article.append(capability); }
      if(name==='integrations' && row.supports_options) { const button=document.createElement('button'); button.className='btn'; button.textContent='設定選項'; button.disabled=m.busy||!m.available; button.onclick=()=>void beginIntegrationFlow('options',key); article.append(button); }
      if(name==='integrations' && row.supports_reconfigure) { const button=document.createElement('button'); button.className='btn'; button.textContent='重新設定'; button.disabled=m.busy||!m.available; button.onclick=()=>void beginIntegrationFlow('reconfigure',key); article.append(button); }
      for(const [label,payload] of name==='entities'?[['開啟',{entity_id:key,on:true}],['關閉',{entity_id:key,on:false}]]:[['重新載入',{entry_id:key,action:'reload'}]]) {
        const button=document.createElement('button');button.className='btn';button.textContent=label;
        button.disabled=m.busy||!m.available||(name==='entities'&&(row.controllable===false||!['on','off'].includes(row.state)));
        button.onclick=()=>{if(name==='integrations'&&!confirm('重新載入「'+title+'」？連線可能暫時中斷。'))return;void loadManagement(name,payload);};article.append(button);
      }
      if(name==='entities' && key.startsWith('automation.')) {
        const button=document.createElement('button');button.className='btn';button.textContent='執行一次';
        button.disabled=m.busy||!m.available||row.controllable===false||!['on','off'].includes(row.state);
        button.onclick=()=>{if(confirm('執行「'+title+'」一次？仍會檢查自動化條件。'))void loadManagement(name,{entity_id:key,action:'trigger'});};article.append(button);
      }
      box.append(article);
    }
    if(!box.childElementCount){const p=document.createElement('p');p.textContent=m.available?'沒有符合條件的項目。':'請重新讀取目前狀態。';box.append(p);}
  }
  async function loadManagement(name,payload) {
    const m=managementState[name];if(state.view!=='app'||m.busy||(payload&&!m.available))return;
    const epoch=state.recordsEpoch,seq=++m.seq;const current=()=>state.view==='app'&&epoch===state.recordsEpoch&&seq===m.seq;
    m.busy=true;$(name+'-refresh').disabled=true;renderManagement(name);
    $(name+'-status').textContent=payload?'正在送出操作…':'正在讀取…';
    try {
      if(payload){const {data}=await authed('POST','/api/'+name,{json:payload});if(!current())return;if(data.ok!==true||data.accepted!==true)throw Error();}
      const {data}=await authed('GET','/api/'+name);if(!current())return;
      if(data.ok!==true||!Array.isArray(data[name]))throw Error();m.rows=data[name];m.available=true;
      $(name+'-status').textContent=payload?'服務已接受操作；以下為重新讀取的狀態。':'已讀取目前狀態。';
    } catch {if(current()){m.available=false;$(name+'-status').textContent=payload?'操作結果尚未確認，未自動重送；請重新讀取後確認。':'無法讀取，目前顯示可能是上次資料；請重新讀取。';}}
    finally {if(current()){m.busy=false;$(name+'-refresh').disabled=false;renderManagement(name);}}
  }
  for(const name of ['entities','integrations'])$(name+'-refresh').onclick=()=>void loadManagement(name);
  for(const name of ['entities','integrations']) $(name+'-search').oninput=()=>renderManagement(name);

  const integrationFlow = {handle: null, busy: false, seq: 0};
  function resetIntegrationFlow() {
    integrationFlow.seq++; integrationFlow.handle=null; integrationFlow.busy=false;
    $('integration-flow-content').replaceChildren(); $('integration-flow-status').textContent=''; $('integration-flow-panel').hidden=true;
  }
  async function flowRequest(payload) {
    if (integrationFlow.busy || state.view !== 'app') return;
    integrationFlow.busy=true; const epoch=state.recordsEpoch, seq=++integrationFlow.seq;
    const current=()=>state.view==='app' && epoch===state.recordsEpoch && seq===integrationFlow.seq;
    $('integration-flow-panel').hidden=false; $('integration-flow-content').replaceChildren(); $('integration-flow-status').textContent='正在處理…';
    try {
      const {data}=await authed('POST','/api/integration-flow',{json:payload});
      if (!current()) return;
      integrationFlow.handle=null;
      if (data.type==='create_entry') { $('integration-flow-status').textContent='設定已完成，請重新讀取整合。'; void loadManagement('integrations'); }
      else if (data.type==='abort') $('integration-flow-status').textContent='Home Assistant 已結束此流程，可能未新增或變更設定。';
      else if (data.cancelled===true) $('integration-flow-status').textContent='已取消設定。';
      else if (['external','external_done','progress_done'].includes(data.type) && typeof data.handle==='string') {
        integrationFlow.handle=data.handle; renderIntegrationExternal(data);
      }
      else if (data.type==='progress' && typeof data.handle==='string') {
        integrationFlow.handle=data.handle; renderIntegrationProgress(data);
      }
      else if (data.type==='menu' && Array.isArray(data.options) && typeof data.handle==='string') {
        integrationFlow.handle=data.handle; renderIntegrationMenu(data);
      }
      else if (data.type==='form' && Array.isArray(data.fields) && typeof data.handle==='string') {
        integrationFlow.handle=data.handle; renderIntegrationFlow(data);
      } else throw Error('invalid response');
    } catch (error) {
      if (current()) { integrationFlow.handle=null; $('integration-flow-status').textContent=error instanceof ApiError && error.status===422 ? '此整合需要尚未支援的欄位或授權方式，未繼續設定。' : '操作結果尚未確認；未自動重送，請先檢查整合狀態。'; }
    } finally { if(current()) integrationFlow.busy=false; }
  }
  function beginIntegrationFlow(kind,target) {
    if (integrationFlow.busy) return;
    if (integrationFlow.handle) { $('integration-flow-status').textContent='請先完成或取消目前的設定。'; return; }
    const question = kind==='add'?'開始新增「'+target+'」？':kind==='reconfigure'?'開始重新設定此整合？套用後連線可能暫時中斷。':'開始設定此整合的選項？';
    if (confirm(question)) void flowRequest({action:'start',kind,target});
  }
  function renderIntegrationExternal(data) {
    const box=document.createElement('div'); box.className='stack';
    if(data.type==='external') {
      const url=new URL(data.url);
      if(url.protocol!=='https:' || url.username || url.password || url.hash || (url.port && url.port!=='443')) throw Error('invalid authorization URL');
      $('integration-flow-status').textContent='請前往 '+url.hostname+' 完成授權，再回到這裡更新結果。';
      const link=document.createElement('a'); link.className='btn'; link.textContent='開啟授權頁';
      link.href=url.href; link.target='_blank'; link.rel='noopener noreferrer'; link.referrerPolicy='no-referrer'; box.append(link);
    } else $('integration-flow-status').textContent='上一步已結束，請繼續取得設定結果。';
    const refresh=document.createElement('button'); refresh.type='button'; refresh.className='btn'; refresh.textContent='更新設定結果';
    refresh.onclick=()=>{const handle=integrationFlow.handle;if(handle)void flowRequest({action:'refresh',handle});};
    const cancel=document.createElement('button'); cancel.type='button'; cancel.className='btn'; cancel.textContent='取消設定';
    cancel.onclick=()=>{const handle=integrationFlow.handle;if(handle)void flowRequest({action:'cancel',handle});};
    box.append(refresh,cancel); $('integration-flow-content').replaceChildren(box);
  }
  function renderIntegrationProgress(data) {
    const box=document.createElement('div'); box.className='stack';
    $('integration-flow-status').textContent='整合正在處理，請稍候再按更新進度。';
    const progress=document.createElement('progress');
    progress.setAttribute('aria-label','設定進度'); box.append(progress);
    const refresh=document.createElement('button'); refresh.type='button'; refresh.className='btn'; refresh.textContent='更新進度';
    refresh.onclick=()=>{const handle=integrationFlow.handle;if(handle)void flowRequest({action:'refresh',handle});};
    const cancel=document.createElement('button'); cancel.type='button'; cancel.className='btn'; cancel.textContent='取消設定';
    cancel.onclick=()=>{const handle=integrationFlow.handle;if(handle)void flowRequest({action:'cancel',handle});};
    box.append(refresh,cancel); $('integration-flow-content').replaceChildren(box);
  }
  function renderIntegrationMenu(data) {
    const box=document.createElement('div'); box.className='stack';
    $('integration-flow-status').textContent='請選擇下一個設定項目。';
    for (const option of data.options) {
      const button=document.createElement('button'); button.type='button'; button.className='btn'; button.textContent=option.label;
      button.onclick=()=>{const handle=integrationFlow.handle;if(handle)void flowRequest({action:'submit',handle,values:{next_step_id:option.id}});}; box.append(button);
    }
    const cancel=document.createElement('button');cancel.type='button';cancel.className='btn';cancel.textContent='取消設定';
    cancel.onclick=()=>{const handle=integrationFlow.handle;if(handle)void flowRequest({action:'cancel',handle});};box.append(cancel);
    $('integration-flow-content').replaceChildren(box);
  }
  function renderIntegrationFlow(data) {
    const form=document.createElement('form'); form.className='stack';
    const fields=[];
    $('integration-flow-status').textContent=data.has_errors?'部分資料未通過驗證，請重新輸入。':'請填寫整合要求的欄位；未填寫的選填欄位不會送出。';
    for (const field of data.fields) {
      if (field.type === 'string_list') {
        const box=document.createElement('fieldset'), legend=document.createElement('legend');
        legend.textContent=field.name+(field.required?'（必填）':'（選填）'); box.append(legend);
        const rows=document.createElement('div'), add=document.createElement('button');
        rows.className='stack'; rows.dataset.includeEmpty=Object.hasOwn(field,'default')?'true':'false'; add.type='button'; add.className='btn'; add.textContent='新增一筆';
        const update=()=>{add.disabled=rows.children.length>=50; for(const row of rows.children)row.querySelector('input').required=field.required;};
        const append=(value='')=>{
          if(rows.children.length>=50)return;
          const row=document.createElement('div'), input=document.createElement('input'), remove=document.createElement('button');
          input.type='text'; input.value=value; input.maxLength=4096; input.autocomplete='off'; input.setAttribute('aria-label',field.name+'項目');
          remove.type='button'; remove.className='btn'; remove.textContent='移除';
          remove.onclick=()=>{rows.dataset.includeEmpty='true'; row.remove(); if(field.required&&!rows.children.length)append(); update();};
          row.append(input,remove); rows.append(row); update(); return input;
        };
        add.onclick=()=>{const input=append(); if(input)input.focus();};
        box.append(rows,add); for(const value of field.default||[])append(value);
        if(!rows.children.length)append(); form.append(box); fields.push([field,rows]); continue;
      }
      const label=document.createElement('label'), input=document.createElement(field.type==='boolean'||field.type==='select'||field.type==='multi_select'?'select':field.multiline?'textarea':'input');
      label.textContent=field.name+(field.required?'（必填）':'（選填）');
      if (field.type==='boolean') {
        for (const [value,text] of [['','請選擇'],['true','是'],['false','否']]) {const option=document.createElement('option');option.value=value;option.textContent=text;input.append(option);}
      } else if (field.type==='select'||field.type==='multi_select') {
        if(field.type==='multi_select') { input.multiple=true; label.textContent+='（可複選）'; }
        else { const blank=document.createElement('option'); blank.value=''; blank.textContent='請選擇'; input.append(blank); }
        for (const choice of field.options) {const option=document.createElement('option');option.value=choice.value;option.textContent=choice.label;input.append(option);}
      } else { if(!field.multiline) input.type=field.type==='integer'||field.type==='float'?'number':field.sensitive||/password|passwd|token|secret|key|credential/i.test(field.name)?'password':'text'; if(input.type==='number')input.step=field.type==='integer'?'1':'any'; input.autocomplete='off';
        if(field.type==='custom_select'){const list=document.createElement('datalist');list.id='integration-choice-'+fields.length;input.setAttribute('list',list.id);input.maxLength=200;for(const choice of field.options){const option=document.createElement('option');option.value=choice.value;option.label=choice.label;list.append(option);}label.append(list);}
      }
      if (Object.hasOwn(field,'default')) { if(field.type==='multi_select') { for(const option of input.options) option.selected=field.default.includes(option.value); } else input.value=String(field.default); }
      if (Object.hasOwn(field,'min')) input.min=String(field.min);
      if (Object.hasOwn(field,'max')) input.max=String(field.max);
      input.required=field.required; label.append(input); form.append(label); fields.push([field,input]);
    }
    const submit=document.createElement('button'), cancel=document.createElement('button');
    submit.type='submit';submit.className='btn';submit.textContent='送出設定';cancel.type='button';cancel.className='btn';cancel.textContent='取消設定';
    form.onsubmit=e=>{ e.preventDefault(); const values={}; for(const [field,input] of fields) {if(field.type==='string_list'){const items=Array.from(input.querySelectorAll('input'),row=>row.value).filter(value=>value!==''); if(items.length||field.required||input.dataset.includeEmpty==='true')values[field.name]=items; continue;} if(field.type==='multi_select'){values[field.name]=Array.from(input.selectedOptions, option=>option.value);continue;} if(input.value==='')continue; values[field.name]=field.type==='boolean'?input.value==='true':field.type==='integer'||field.type==='float'?Number(input.value):input.value;} const handle=integrationFlow.handle; if(handle) void flowRequest({action:'submit',handle,values}); };
    cancel.onclick=()=>{const handle=integrationFlow.handle;if(handle)void flowRequest({action:'cancel',handle});}; form.append(submit,cancel); $('integration-flow-content').replaceChildren(form);
  }

  const handlersState = {rows: [], seq: 0};
  function renderHandlers() {
    const query = $('handlers-search').value.trim().toLowerCase();
    const matches = handlersState.rows.filter(name => name.includes(query));
    const box = $('handlers-list'); box.replaceChildren();
    for (const name of matches.slice(0, 100)) {
      const item = document.createElement('div'), label=document.createElement('span'), button=document.createElement('button'); label.textContent=name+' '; button.className='btn'; button.type='button'; button.textContent='新增'; button.onclick=()=>void beginIntegrationFlow('add',name); item.append(label,button); box.append(item);
    }
    $('handlers-status').textContent = `符合 ${matches.length} 項${matches.length > 100 ? '，顯示前 100 項，請縮小搜尋範圍' : ''}。`;
  }
  $('handlers-search').oninput = () => { if (handlersState.rows.length) renderHandlers(); };
  $('handlers-refresh').onclick = async () => {
    if (state.view !== 'app') return;
    const epoch = state.recordsEpoch, seq = ++handlersState.seq;
    const current = () => state.view === 'app' && epoch === state.recordsEpoch && seq === handlersState.seq;
    $('handlers-refresh').disabled = true; $('handlers-status').textContent = '正在讀取…';
    try {
      const {data} = await authed('GET', '/api/integration-handlers');
      if (!current()) return;
      if (data.ok !== true || !Array.isArray(data.handlers)) throw Error();
      handlersState.rows = data.handlers; renderHandlers();
    } catch { if (current()) { handlersState.rows = []; $('handlers-list').replaceChildren(); $('handlers-status').textContent = '無法讀取，請重新嘗試。'; } }
    finally { if (current()) $('handlers-refresh').disabled = false; }
  };

  void init();
})();
