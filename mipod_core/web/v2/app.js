/* MiSound redesign v2 — home preview. Reads the existing Core API only. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const TZ = "Asia/Taipei";
  const state = { csrf: null, anonymous: false, player: null, epoch: 0, timers: [] };

  // ------------------------------------------------------------ theme
  const THEME_KEY = "mipod-theme";
  const darkQuery = window.matchMedia("(prefers-color-scheme: dark)");
  function isDark() {
    const saved = localStorage.getItem(THEME_KEY);
    return saved === "dark" || (saved !== "light" && darkQuery.matches);
  }
  function applyTheme() {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
    else delete document.documentElement.dataset.theme;
    const dark = isDark();
    document.documentElement.classList.toggle("is-dark", dark);
    const btn = document.getElementById("theme-toggle");
    if (btn) btn.setAttribute("aria-label", dark ? "切換淺色模式" : "切換深色模式");
  }
  applyTheme();
  darkQuery.addEventListener("change", applyTheme);

  // ------------------------------------------------------------ api
  class ApiError extends Error { constructor(status, code) { super(code || String(status)); this.status = status; this.code = code; } }
  // The speaker agent serializes work and rejects (without acting) while a
  // background check holds its lock; retry those briefly instead of showing an error.
  const BUSY = new Set(["stereo_busy", "operation_in_progress"]);
  async function api(method, path, json) {
    for (let attempt = 0; ; attempt++) {
      try { return await apiOnce(method, path, json); }
      catch (e) {
        if (!(e instanceof ApiError && e.status === 409 && BUSY.has(e.code)) || attempt >= 3) throw e;
        await new Promise((r) => setTimeout(r, 1500));
      }
    }
  }
  async function apiOnce(method, path, json) {
    const headers = { Accept: "application/json" };
    const init = { method, headers, credentials: "same-origin", cache: "no-store", redirect: "error", referrerPolicy: "no-referrer" };
    if (json !== undefined) { headers["Content-Type"] = "application/json"; init.body = JSON.stringify(json); }
    if (method !== "GET" && !state.anonymous && state.csrf) headers["X-CSRF-Token"] = state.csrf;
    let res;
    try { res = await fetch(path, init); } catch { throw new ApiError(0, "network"); }
    let data = null;
    if (res.status !== 204) { try { data = await res.json(); } catch { data = null; } }
    if (res.status === 401 && path !== "/api/login") { showLogin(); throw new ApiError(401, "unauthorized"); }
    if (!res.ok) throw new ApiError(res.status, data && typeof data.error === "string" ? data.error : "");
    return data;
  }
  function applySession(d) {
    if (d && d.anonymous === true) { state.anonymous = true; state.csrf = null; return; }
    if (!d || typeof d.csrf_token !== "string" || !d.csrf_token) throw new ApiError(502, "bad_response");
    state.anonymous = false; state.csrf = d.csrf_token;
  }

  // ------------------------------------------------------------ views
  function show(view) {
    for (const id of ["view-loading", "view-login", "view-app"]) $(id).hidden = id !== view;
  }
  function showLogin() {
    state.epoch += 1; state.timers.forEach(clearInterval); state.timers = [];
    show("view-login"); $("login-password").focus();
  }
  function showApp() {
    show("view-app");
    $("logout").hidden = state.anonymous;
    const now = new Date();
    const fmt = new Intl.DateTimeFormat("zh-TW", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit", weekday: "short" });
    $("issue-date").textContent = "No. " + fmt.format(now).replace(/\//g, ".");
    route();
    state.timers.push(setInterval(loadPlayer, 10000), setInterval(() => { if (currentPage() === "home") refreshIndex(); }, 30000));
  }

  // ------------------------------------------------------------ helpers
  const mmss = (ms) => { const s = Math.max(0, Math.floor(ms / 1000)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
  const taipeiDate = (d = new Date()) => new Intl.DateTimeFormat("en-CA", { timeZone: TZ }).format(d);
  const money = (cents) => "NT$ " + Math.round(cents / 100).toLocaleString("zh-TW");
  function when(epochSec) {
    const d = new Date(epochSec * 1000);
    const same = taipeiDate(d) === taipeiDate();
    const time = new Intl.DateTimeFormat("zh-TW", { timeZone: TZ, hour: "2-digit", minute: "2-digit", hour12: false }).format(d);
    if (same) return "今天 " + time;
    const day = new Intl.DateTimeFormat("zh-TW", { timeZone: TZ, month: "numeric", day: "numeric", weekday: "short" }).format(d);
    return day + " " + time;
  }
  function setRow(id, text, alert = false, html = null) {
    const dd = $("v-" + id); if (html) dd.replaceChildren(...html); else dd.textContent = text;
    $("row-" + id).classList.toggle("alert", alert);
  }

  // ------------------------------------------------------------ hero (player)
  let playerBusy = false;
  function renderHero(p, offline) {
    state.player = p;
    renderMusic(p, offline);
    const playing = !!p && p.playing && !p.paused && p.current && p.current.name;
    $("hero-playing").hidden = !playing;
    $("hero-idle").hidden = playing;
    if (playing) {
      $("hero-kicker").textContent = "01 · 正在播放 · pod-1";
      $("hero-title").textContent = p.current.name;
      const dur = p.current.duration_ms, pos = p.position_ms;
      if (Number.isFinite(dur) && Number.isFinite(pos)) {
        $("hero-progress").style.width = Math.min(100, (pos / dur) * 100) + "%";
        $("hero-time").textContent = mmss(pos) + " / " + mmss(dur);
      } else { $("hero-progress").style.width = "0"; $("hero-time").textContent = ""; }
      $("btn-toggle").textContent = "暫停";
      $("btn-toggle").disabled = $("btn-next").disabled = playerBusy;
      return;
    }
    $("hero-kicker").textContent = "01 · 音樂 · pod-1";
    if (offline) {
      $("hero-title").textContent = "pod-1 離線中";
      $("hero-sub").textContent = "目前連不到第一台音響，連線恢復後會自動更新。";
    } else if (p && p.paused && p.current && p.current.name) {
      $("hero-title").textContent = "音樂暫停中";
      $("hero-sub").textContent = "上一首：" + p.current.name;
    } else {
      $("hero-title").textContent = "現在很安靜";
      $("hero-sub").textContent = "沒有正在播放的音樂。";
    }
    const canResume = !offline && p && p.paused && p.current;
    $("btn-resume").hidden = !canResume;
    $("btn-resume").disabled = playerBusy;
  }
  async function loadPlayer() {
    const epoch = state.epoch;
    try {
      const d = await api("GET", "/api/player");
      if (epoch !== state.epoch) return;
      if (typeof d.playing !== "boolean" || typeof d.paused !== "boolean") throw new Error("invalid");
      renderHero(d, false);
    } catch (e) {
      if (epoch !== state.epoch || e.status === 401) return;
      renderHero(null, true);
    }
  }
  async function playerAction(action) {
    if (playerBusy) return;
    playerBusy = true; $("hero-message").textContent = "指令已送出，正在確認…";
    for (const id of ["btn-toggle", "btn-next", "btn-resume"]) $(id).disabled = true;
    try {
      await api("POST", "/api/player", { action });
      $("hero-message").textContent = "";
    } catch (e) {
      if (e.status !== 401) $("hero-message").textContent = "指令沒有確認成功，請看音響狀態後再試。";
    } finally {
      playerBusy = false; await loadPlayer();
    }
  }
  $("btn-toggle").addEventListener("click", () => playerAction(state.player && state.player.playing && !state.player.paused ? "pause" : "resume"));
  $("btn-next").addEventListener("click", () => playerAction("next"));
  $("btn-resume").addEventListener("click", () => playerAction("resume"));

  // ------------------------------------------------------------ index rows
  async function loadLights() {
    try {
      const d = await api("GET", "/api/lights");
      const parts = (d.lights || []).map((l) => l.name + " " + (!l.available ? "未知" : l.assumed_on ? "開" : "關") + (l.uncertain && l.available ? "?" : ""));
      setRow("lights", parts.join("　·　") || "沒有燈具");
    } catch (e) { if (e.status !== 401) setRow("lights", "無法讀取"); }
  }
  async function loadAlarm() {
    try {
      const d = await api("GET", "/api/alarms");
      if (d.available !== true) return setRow("alarm", "無法同步");
      if (d.clock_ready !== true) return setRow("alarm", "等待校時");
      if (d.next_at === null) return setRow("alarm", "沒有啟用的鬧鐘");
      if (Number.isFinite(d.next_at)) return setRow("alarm", when(d.next_at));
      setRow("alarm", "無法確認");
    } catch (e) { if (e.status !== 401) setRow("alarm", "無法讀取"); }
  }
  async function loadSpeakers() {
    try {
      const d = await api("GET", "/api/stereo");
      const observed = Date.parse(d.observed_at);
      const fresh = d.status === "observed" && Number.isFinite(observed) && Date.now() - observed < 90000;
      const devices = d.devices || {};
      const down = ["pod-1", "pod-2"].filter((n) => !fresh || !devices[n]);
      if (!down.length) {
        const dot = document.createElement("span"); dot.className = "dot"; dot.setAttribute("aria-hidden", "true");
        setRow("speakers", "", false, [dot, document.createTextNode("兩台都在線")]);
      } else setRow("speakers", down.join("、") + " 離線", true);
    } catch (e) { if (e.status !== 401) setRow("speakers", "無法確認連線", true); }
  }
  async function loadLedger() {
    try {
      const today = taipeiDate();
      const d = await api("GET", "/api/ledger?start=" + today + "&end=" + today + "&limit=1");
      const n = d.total_count || 0;
      setRow("ledger", n ? n + " 筆 · 支出 " + money(d.expense_cents || 0) : "今天還沒有記帳");
    } catch (e) { if (e.status !== 401) setRow("ledger", "無法讀取"); }
  }
  async function loadWeather() {
    try {
      const d = await api("GET", "/api/intelligence");
      const w = d.weather && d.weather.value;
      if (!w) return setRow("weather", "暫無資料");
      let text = w.city + " " + Math.round(w.temperature) + "° " + w.condition;
      if (Number.isFinite(w.rain_probability)) text += " · 降雨 " + w.rain_probability + "%";
      setRow("weather", text);
    } catch (e) { if (e.status !== 401) setRow("weather", "無法讀取"); }
  }
  function refreshIndex() { loadLights(); loadAlarm(); loadSpeakers(); loadLedger(); loadWeather(); }
  function refreshAll() { loadPlayer(); refreshIndex(); }


  // ------------------------------------------------------------ router
  const PAGES = ["home", "music", "devices", "alarms", "ledger", "automation", "chat", "system"];
  const currentPage = () => { const h = location.hash.replace(/^#\//, ""); return PAGES.includes(h) ? h : "home"; };
  function route() {
    const page = currentPage();
    document.querySelectorAll("[data-page]").forEach((el) => { el.hidden = el.dataset.page !== page; });
    document.querySelectorAll("[data-route]").forEach((a) => {
      if (a.dataset.route === page) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    const nav = document.querySelector(".contents");
    if (nav.classList.contains("open")) $("contents-toggle").click();
    window.scrollTo(0, 0);
    loadPlayer();
    if (page === "home") refreshIndex();
    if (page === "music") { loadQueue(); loadPlaylists(); }
    if (page === "devices") loadDevices();
    if (page === "alarms") loadAlarms();
    if (page === "ledger") loadLedger2();
    if (page === "automation") { ambientCall(); nightCall(); loadSchedules(); }
    if (page === "chat") { loadChat(); syncComposer(); }
    if (page === "system") loadSystem();
  }
  window.addEventListener("hashchange", () => { if (!$("view-app").hidden) route(); });

  // ------------------------------------------------------------ music page
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
  function renderMusic(p, offline) {
    if (!spotifyVolumeBusy) {
      const known = !offline && p && Number.isInteger(p.volume_level);
      if (known) $("spotify-volume").value = String(p.volume_level);
      $("spotify-volume-value").textContent = known ? p.volume_level + "%" : "—";
      $("spotify-volume").disabled = offline || !p;
    }
    const playing = !!p && p.playing && !p.paused;
    const track = p && p.current && p.current.name;
    $("music-kicker").textContent = "02 · " + (playing ? "正在播放" : "音樂") + " · pod-1";
    $("music-title").textContent = offline ? "pod-1 離線中" : track ? p.current.name : "現在很安靜";
    $("music-sub").textContent = offline ? "目前連不到第一台音響。" : !track ? "沒有正在播放的音樂。" : p.paused ? "已暫停" : "";
    const dur = track && p.current.duration_ms, pos = p && p.position_ms;
    const showProgress = !offline && Number.isFinite(dur) && Number.isFinite(pos);
    $("music-progress-wrap").hidden = !showProgress;
    if (showProgress) {
      $("music-progress").style.width = Math.min(100, (pos / dur) * 100) + "%";
      $("music-time").textContent = mmss(pos) + " / " + mmss(dur);
    }
    $("music-toggle").textContent = playing ? "暫停" : "播放";
    const usable = !offline && !!p && !playerBusy;
    $("music-toggle").disabled = !usable || (!playing && !track);
    document.querySelectorAll("[data-music]").forEach((b) => { b.disabled = !usable || !track; });
    $("music-shuffle").disabled = !usable || typeof p.shuffle !== "boolean";
    $("music-shuffle").setAttribute("aria-pressed", String(!!(p && p.shuffle)));
  }
  async function musicAction(body) {
    if (playerBusy) return;
    playerBusy = true; $("music-message").textContent = "指令已送出，正在確認…";
    document.querySelectorAll("#music-toggle, [data-music], #music-shuffle").forEach((b) => { b.disabled = true; });
    try { await api("POST", "/api/player", body); $("music-message").textContent = ""; }
    catch (e) { if (e.status !== 401) $("music-message").textContent = "指令沒有確認成功，請看音響狀態後再試。"; }
    finally { playerBusy = false; await loadPlayer(); }
  }
  $("music-toggle").addEventListener("click", () => {
    const p = state.player; musicAction({ action: p && p.playing && !p.paused ? "pause" : "resume" });
  });
  document.querySelectorAll("[data-music]").forEach((b) => b.addEventListener("click", () => musicAction({ action: b.dataset.music })));
  $("music-shuffle").addEventListener("click", () => {
    const p = state.player; if (p && typeof p.shuffle === "boolean") musicAction({ action: "shuffle", enabled: !p.shuffle });
  });

  // Spotify's own volume (pod-1), separate from the speaker volume on 系統
  let spotifyVolumeBusy = false;
  $("spotify-volume").addEventListener("input", () => { $("spotify-volume-value").textContent = $("spotify-volume").value + "%"; });
  $("spotify-volume").addEventListener("change", async () => {
    if (spotifyVolumeBusy) return;
    spotifyVolumeBusy = true; $("spotify-volume").disabled = true;
    try { await api("POST", "/api/player", { action: "level", volume: Number($("spotify-volume").value) }); }
    catch (e) { fail(e, $("music-message"), "音量沒有確認調整成功。"); }
    finally { spotifyVolumeBusy = false; $("spotify-volume").disabled = false; setTimeout(loadPlayer, 800); }
  });


  async function loadQueue() {
    const list = $("queue-list");
    try {
      const d = await api("GET", "/api/music-queue");
      const names = new Map((d.tracks || []).map((t) => [t.id, t]));
      const next = (d.queue && d.queue.next || []).filter((t) => t.id !== "spotify:delimiter").slice(0, 30);
      list.replaceChildren(...next.map((t, i) => {
        const meta = names.get(t.id), li = el("li"), body = el("div");
        body.append(el("span", "track-name", meta ? meta.name : "未知曲目"), el("span", "track-artist", meta && meta.artists.length ? meta.artists.join("、") : ""));
        li.append(el("span", "no", String(i + 1).padStart(2, "0")), body);
        return li;
      }));
      $("queue-note").textContent = next.length ? "" : "佇列是空的。";
    } catch (e) { if (e.status !== 401) { list.replaceChildren(); $("queue-note").textContent = "目前讀不到佇列。"; } }
  }

  // ------------------------------------------------------------ playlist play (pod-1)
  const PLAYLIST_URI = /^spotify:playlist:[A-Za-z0-9]{22}$/;
  let playBusy = false;
  async function playPlaylist(p, note, btn) {
    if (playBusy) return;
    playBusy = true; if (btn) btn.disabled = true; $("btn-random").disabled = true;
    note.textContent = "正在讓 pod-1 播放「" + p.name + "」…";
    try {
      await api("POST", "/api/player", { action: "play", song_id: p.id });
      note.textContent = "已開始播放「" + p.name + "」。";
      setTimeout(loadPlayer, 2500);
    } catch (e) {
      if (e.status !== 401) note.textContent = "pod-1 沒有確認開始播放，請稍後再試。";
    } finally { playBusy = false; if (btn) btn.disabled = false; $("btn-random").disabled = false; }
  }
  $("btn-random").addEventListener("click", async () => {
    const note = $("random-note");
    const list = (await playlists()).filter((p) => PLAYLIST_URI.test(p.id));
    if (!list.length) { note.textContent = "沒有讀到可以播放的歌單。"; return; }
    playPlaylist(list[Math.floor(Math.random() * list.length)], note, null);
  });

  async function loadPlaylists() {
    const list = $("playlist-list");
    try {
      const d = await api("GET", "/api/alarm-playlists");
      const items = (d.playlists || []).filter((x) => x && typeof x.name === "string");
      list.replaceChildren(...items.map((x) => {
        const li = el("li"), body = el("div"), btn = el("button", "btn btn-small", "播放");
        body.append(el("span", "track-name", x.name), el("span", "track-artist", Number.isFinite(x.track_count) ? x.track_count + " 首" : ""));
        btn.type = "button";
        if (PLAYLIST_URI.test(x.id || "")) btn.addEventListener("click", () => playPlaylist(x, $("playlist-note"), btn));
        else btn.disabled = true;
        li.append(body, btn); return li;
      }));
      $("playlist-note").textContent = items.length ? "從歌單播放時會打亂順序，並接上相似歌曲。" : "沒有讀到歌單。";
    } catch (e) { if (e.status !== 401) { list.replaceChildren(); $("playlist-note").textContent = "目前讀不到歌單。"; } }
  }

  $("search-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const q = $("search-input").value.trim(); if (q.length < 2) return;
    $("search-submit").disabled = true; $("search-note").textContent = "搜尋中…";
    try {
      const d = await api("POST", "/api/music", { action: "search", query: q });
      const tracks = d.tracks || [];
      $("search-results").replaceChildren(...tracks.map((t) => {
        const li = el("li"), body = el("div"), btn = el("button", "btn btn-small", "加入佇列");
        body.append(el("span", "track-name", t.name), el("span", "track-artist", (t.artists || []).join("、")));
        btn.type = "button";
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try { await api("POST", "/api/music", { action: "queue", song_id: t.id }); btn.textContent = "已加入"; loadQueue(); }
          catch (e) { if (e.status !== 401) { btn.disabled = false; $("search-note").textContent = "沒有確認加入，請再試一次。"; } }
        });
        li.append(body, btn); return li;
      }));
      $("search-note").textContent = tracks.length ? "" : "找不到符合的歌。";
    } catch (e) { if (e.status !== 401) $("search-note").textContent = "搜尋服務目前無法使用。"; }
    finally { $("search-submit").disabled = false; }
  });

  // ------------------------------------------------------------ shared UI helpers
  function toggleBtn(checked, label, onChange) {
    const b = el("button", "toggle"); b.type = "button"; b.setAttribute("role", "switch");
    b.setAttribute("aria-checked", String(!!checked)); b.setAttribute("aria-label", label);
    b.addEventListener("click", () => onChange(b, b.getAttribute("aria-checked") !== "true"));
    return b;
  }
  function smallBtn(text, onClick, solid) {
    const b = el("button", "btn btn-small" + (solid ? " btn-solid" : ""), text); b.type = "button";
    b.addEventListener("click", onClick); return b;
  }
  const fail = (e, node, text) => { if (e.status !== 401) node.textContent = text; };
  // Generic modal form. build(body) fills fields; submit(form) resolves to an error string or "".
  let dlgSubmit = null;
  function openDialog(title, build, submit, okText = "儲存") {
    $("dlg-title").textContent = title; $("dlg-ok").textContent = okText;
    $("dlg-error").hidden = true; $("dlg-body").replaceChildren(); build($("dlg-body"));
    dlgSubmit = submit; $("dlg").showModal();
  }
  $("dlg-cancel").addEventListener("click", () => $("dlg").close());
  $("dlg-form").addEventListener("submit", async (ev) => {
    ev.preventDefault(); if (!dlgSubmit) return;
    $("dlg-ok").disabled = true;
    try {
      const err = await dlgSubmit($("dlg-body"));
      if (err) { $("dlg-error").textContent = err; $("dlg-error").hidden = false; } else $("dlg").close();
    } finally { $("dlg-ok").disabled = false; }
  });
  function field(label, input) {
    const row = el("div", "field-row"), l = el("label", "", label);
    input.id = input.id || "f-" + Math.random().toString(36).slice(2); l.htmlFor = input.id;
    row.append(l, input); return row;
  }
  function input(type, value, attrs = {}) {
    const i = document.createElement(type === "select" ? "select" : type === "textarea" ? "textarea" : "input");
    if (type !== "select" && type !== "textarea") i.type = type;
    for (const [k, v] of Object.entries(attrs)) i.setAttribute(k, v);
    if (value !== undefined && value !== null) i.value = value;
    return i;
  }
  function options(select, list, selected) {
    for (const [v, t] of list) { const o = el("option", "", t); o.value = v; if (v === selected) o.selected = true; select.append(o); }
    return select;
  }
  const DAYS = [[1, "一"], [2, "二"], [3, "三"], [4, "四"], [5, "五"], [6, "六"], [7, "日"]];
  function daysPicker(selected) {
    const box = el("div", "days");
    for (const [v, t] of DAYS) {
      const l = el("label"), c = input("checkbox"); c.value = String(v); c.checked = selected.includes(v);
      l.append(c, document.createTextNode(t)); box.append(l);
    }
    return box;
  }
  const pickedDays = (box) => [...box.querySelectorAll("input:checked")].map((c) => Number(c.value));
  const daysText = (days) => days.length === 7 ? "每天" : days.join(",") === "1,2,3,4,5" ? "平日" : days.join(",") === "6,7" ? "週末" : "週" + days.map((d) => DAYS[d - 1][1]).join("、");
  const pad = (n) => String(n).padStart(2, "0");
  let playlistCache = null;
  async function playlists() {
    if (playlistCache) return playlistCache;
    try { const d = await api("GET", "/api/alarm-playlists"); playlistCache = (d.playlists || []).filter((p) => p && p.id && p.name); }
    catch { playlistCache = []; }
    return playlistCache;
  }

  // ------------------------------------------------------------ 03 devices
  const LIGHT_TYPES = { light: "燈光", switch: "開關" };
  async function loadDevices() {
    const box = $("device-groups"), items = [];
    let lightsOk = true, entitiesOk = true;
    try {
      const d = await api("GET", "/api/lights");
      for (const l of d.lights || []) items.push({ kind: "mipod", id: l.id, name: l.name, type: "light", area: "", on: l.assumed_on, available: l.available, uncertain: l.uncertain, calibrate: l.calibration_required === true });
    } catch (e) { if (e.status === 401) return; lightsOk = false; }
    try {
      const d = await api("GET", "/api/entities");
      for (const x of d.entities || []) {
        const [domain] = x.entity_id.split(".");
        if (!(domain in LIGHT_TYPES) || x.entity_id.startsWith("light.mipod_") || x.entity_id.endsWith("_indicator_light") || !x.controllable) continue;
        items.push({ kind: "entity", id: x.entity_id, name: x.name, type: domain, area: x.area || "", on: x.state === "on", available: x.state === "on" || x.state === "off" });
      }
    } catch (e) { if (e.status === 401) return; entitiesOk = false; }
    // the two calibrated lights carry the area of their HA entity when HA reports one
    const areas = new Set(items.map((i) => i.area).filter(Boolean));
    const byArea = areas.size >= 2;
    const groups = new Map();
    for (const it of items) {
      const key = byArea ? (it.area || "未分區") : LIGHT_TYPES[it.type];
      if (!groups.has(key)) groups.set(key, []); groups.get(key).push(it);
    }
    const keys = [...groups.keys()].sort((a, b) => (a === "未分區") - (b === "未分區"));
    box.replaceChildren(...keys.map((key) => {
      const sec = el("section", "paper sheet"), head = el("header", "sheet-head"), grid = el("div", "device-grid");
      head.append(el("h2", "mono-label", key)); sec.append(head, grid);
      for (const it of groups.get(key)) {
        const card = el("div", "device" + (it.on && it.available ? " on" : ""));
        if (it.calibrate) {
          // HA locked this pulse-driven light because it cannot know the real state;
          // the person looks at the lamp and tells us, which unlocks control again.
          card.classList.add("needs-calibration");
          const row = el("div", "calibrate-row");
          for (const [label, on] of [["亮著", true], ["暗著", false]]) {
            const b = el("button", "btn btn-small", label); b.type = "button";
            b.addEventListener("click", () => calibrate(it, on, row));
            row.append(b);
          }
          card.append(el("span", "device-name", it.name), el("span", "device-state alert-text", "需要確認：這盞燈現在是？"),
            el("span", "calibrate-hint", "訊號可能多送或漏送，系統已暫停控制。請看一下實際的燈，按下對應的狀態後就能再控制。"), row);
          grid.append(card); continue;
        }
        const state = !it.available ? "狀態未知" : (it.on ? "開" : "關") + (it.uncertain ? " · 待校正" : "");
        card.append(el("span", "device-name", it.name), el("span", "device-state", state),
          toggleBtn(it.on, it.name, (btn, on) => setDevice(it, on, btn)));
        if (it.kind === "mipod") {
          // manual calibration: the displayed state is only assumed, so let the person correct it any time
          const fix = el("button", "link-btn", "顯示和實際不符？校正"); fix.type = "button";
          fix.addEventListener("click", () => {
            const row = el("div", "calibrate-row");
            for (const [label, on] of [["實際亮著", true], ["實際暗著", false]]) {
              const b = el("button", "btn btn-small", label); b.type = "button";
              b.addEventListener("click", () => calibrate(it, on, row));
              row.append(b);
            }
            fix.replaceWith(el("span", "calibrate-hint", "只更新系統記錄的狀態，不會送出開關訊號。"), row);
          });
          card.append(fix);
        }
        card.lastChild.disabled = !it.available && it.kind === "entity";
        grid.append(card);
      }
      return sec;
    }));
    const onCount = items.filter((i) => i.on && i.available).length;
    $("devices-sub").textContent = items.length ? `${items.length} 個裝置 · ${onCount} 個開著` : "沒有讀到裝置。";
    $("devices-message").textContent = !lightsOk || !entitiesOk ? "部分裝置讀取失敗：" + [!lightsOk && "燈光", !entitiesOk && "HA 裝置"].filter(Boolean).join("、") + "。" : "";
  }
  async function calibrate(it, on, row) {
    row.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    $("devices-message").textContent = "校正中…";
    try { await api("POST", "/api/lights", { action: "calibrate", light: it.id, on }); $("devices-message").textContent = it.name + " 已校正為" + (on ? "亮著" : "暗著") + "。"; }
    catch (e) { fail(e, $("devices-message"), it.name + " 校正沒有完成，請稍後再試。"); }
    loadDevices();
  }
  async function setDevice(it, on, btn) {
    btn.disabled = true; $("devices-message").textContent = "指令已送出…";
    try {
      if (it.kind === "mipod") await api("POST", "/api/lights", { light: it.id, on });
      else await api("POST", "/api/entities", { entity_id: it.id, on });
      $("devices-message").textContent = "";
    } catch (e) { fail(e, $("devices-message"), it.name + " 沒有確認切換成功。"); }
    loadDevices();
  }

  // ------------------------------------------------------------ 04 alarms
  let alarmData = null;
  async function loadAlarms() {
    try {
      const d = await api("GET", "/api/alarms"); alarmData = d;
      if (d.available !== true) { $("alarms-title").textContent = "鬧鐘"; $("alarms-sub").textContent = "目前無法和 pod-1 同步。"; }
      else if (Number.isFinite(d.next_at)) {
        const t = new Date(d.next_at * 1000);
        $("alarms-title").textContent = new Intl.DateTimeFormat("zh-TW", { timeZone: TZ, hour: "2-digit", minute: "2-digit", hour12: false }).format(t);
        $("alarms-title").classList.add("mono-num");
        $("alarms-sub").textContent = "下一個鬧鐘 · " + when(d.next_at);
      } else { $("alarms-title").textContent = "鬧鐘"; $("alarms-title").classList.remove("mono-num"); $("alarms-sub").textContent = d.clock_ready === false ? "等待校時。" : "沒有啟用的鬧鐘。"; }
      const list = d.schedules || [];
      $("alarm-list").replaceChildren(...list.map(alarmRow));
      $("alarm-note").textContent = list.length ? "" : "還沒有鬧鐘。";
      $("alarm-new").disabled = d.available !== true;
    } catch (e) {
      fail(e, $("alarms-sub"), "目前無法和 pod-1 同步。");
      $("alarm-list").replaceChildren(); $("alarm-new").disabled = true;
    }
  }
  function alarmRow(a) {
    const li = el("li", "with-time" + (a.enabled ? "" : " off")), main = el("div", "row-main"), acts = el("div", "row-actions");
    const days = a.date ? a.date.replace(/-/g, ".") : daysText(a.weekdays || []);
    const music = a.music_mode === "playlist" ? "指定歌單" : "自動挑歌";
    main.append(el("span", "row-title", a.name || "鬧鐘"), el("span", "row-meta", days + " · " + music + (a.skip_dates && a.skip_dates.length ? " · 跳過 " + a.skip_dates.length + " 天" : "")));
    acts.append(toggleBtn(a.enabled, "啟用 " + a.name, (b, on) => alarmAction({ action: on ? "enable" : "disable", id: a.id }, b)),
      smallBtn("跳過下次", (ev) => alarmAction({ action: "skip", id: a.id }, ev.currentTarget)),
      smallBtn("編輯", () => editAlarm(a)),
      smallBtn("刪除", (ev) => { if (confirm("刪除「" + a.name + "」？")) alarmAction({ action: "delete", id: a.id }, ev.currentTarget); }));
    li.append(el("span", "big-time", pad(a.hour) + ":" + pad(a.minute)), main, acts); return li;
  }
  async function alarmAction(body, btn) {
    if (btn) btn.disabled = true;
    try { await api("POST", "/api/alarms", body); $("alarm-note").textContent = ""; }
    catch (e) { fail(e, $("alarm-note"), "操作沒有確認成功，已重新讀取。"); }
    loadAlarms();
  }
  async function editAlarm(a) {
    const s = a || { id: "", name: "", hour: 7, minute: 0, weekdays: [1, 2, 3, 4, 5], date: null, enabled: true, music_mode: "auto", music_query: "gentle instrumental music", playlist_uri: "", start_volume: 15, max_volume: 70, fade_seconds: 180, skip_dates: [] };
    const lists = await playlists();
    let f = {};
    openDialog(a ? "編輯鬧鐘" : "新增鬧鐘", (body) => {
      f.time = input("time", pad(s.hour) + ":" + pad(s.minute), { required: "" });
      f.repeat = options(input("select"), [["weekly", "重複"], ["once", "只響一次"]], s.date ? "once" : "weekly");
      f.days = daysPicker(s.weekdays || []);
      f.date = input("date", s.date || taipeiDate());
      f.name = input("text", s.name, { maxlength: "40", required: "", placeholder: "例如：上課" });
      f.music = options(input("select"), [["auto", "自動挑歌"], ...lists.map((p) => [p.id, p.name])], s.music_mode === "playlist" ? s.playlist_uri : "auto");
      const dayRow = field("星期", f.days), dateRow = field("日期", f.date);
      const sync = () => { dayRow.hidden = f.repeat.value !== "weekly"; dateRow.hidden = f.repeat.value === "weekly"; };
      f.repeat.addEventListener("change", sync); sync();
      const adv = el("details", "adv"); adv.append(el("summary", "", "進階"));
      f.sv = input("number", s.start_volume, { min: "1", max: "85" }); f.mv = input("number", s.max_volume, { min: "1", max: "85" });
      f.fade = input("number", Math.round(s.fade_seconds / 60), { min: "1", max: "15" });
      f.skip = input("text", (s.skip_dates || []).join(", "), { placeholder: "2026-12-25, 2027-01-01" });
      adv.append(field("起始音量", f.sv), field("最大音量", f.mv), field("漸強（分）", f.fade), field("跳過日期", f.skip));
      if (a) adv.append(smallBtn("測試響鈴", async (ev) => { ev.currentTarget.disabled = true; try { await api("POST", "/api/alarms", { action: "test" }); } catch { /* status shown on list */ } }));
      body.append(field("時間", f.time), field("重複", f.repeat), dayRow, dateRow, field("名稱", f.name), field("音樂", f.music), adv);
    }, async () => {
      const [h, m] = f.time.value.split(":").map(Number);
      const once = f.repeat.value === "once";
      const skip = f.skip.value.split(/[,\s，]+/).filter(Boolean);
      const sched = { id: s.id || "", name: f.name.value.trim(), hour: h, minute: m, weekdays: once ? [] : pickedDays(f.days), date: once ? f.date.value : null,
        enabled: s.enabled, music_mode: f.music.value === "auto" ? "auto" : "playlist", music_query: s.music_query || "gentle instrumental music",
        playlist_uri: f.music.value === "auto" ? "" : f.music.value, start_volume: Number(f.sv.value), max_volume: Number(f.mv.value),
        fade_seconds: Math.min(900, Math.max(30, Number(f.fade.value) * 60)), skip_dates: skip };
      if (!sched.name) return "請輸入名稱。";
      if (!once && !sched.weekdays.length) return "請至少選一天。";
      if (sched.start_volume > sched.max_volume) return "起始音量不能大於最大音量。";
      try { await api("POST", "/api/alarms", { action: "upsert", schedule: sched }); loadAlarms(); return ""; }
      catch (e) { return e.status === 400 ? "資料格式不正確，請檢查欄位。" : "沒有確認儲存成功。"; }
    });
  }
  $("alarm-new").addEventListener("click", () => editAlarm(null));

  // ------------------------------------------------------------ 05 ledger
  let ledgerMonth = taipeiDate().slice(0, 7);
  const monthEnd = (ym) => { const [y, m] = ym.split("-").map(Number); return ym + "-" + pad(new Date(Date.UTC(y, m, 0)).getUTCDate()); };
  const shiftMonth = (ym, n) => { const [y, m] = ym.split("-").map(Number); const d = new Date(Date.UTC(y, m - 1 + n, 1)); return d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1); };
  async function loadLedger2() {
    $("ledger-month").textContent = ledgerMonth.replace("-", ".");
    try {
      const d = await api("GET", `/api/ledger?start=${ledgerMonth}-01&end=${monthEnd(ledgerMonth)}&month=${ledgerMonth}&limit=200`);
      $("ledger-title").textContent = money(d.expense_cents || 0);
      const budget = d.budget && d.budget.amount_cents;
      $("budget-wrap").hidden = !budget;
      if (budget) {
        const pct = Math.round((d.expense_cents || 0) / budget * 100);
        $("budget-bar").style.width = Math.min(100, pct) + "%";
        $("ledger-sub").textContent = `本月支出 · 預算 ${money(budget)} · 已用 ${pct}%`;
      } else $("ledger-sub").textContent = "本月支出 · 收入 " + money(d.income_cents || 0);
      const byDay = new Map();
      for (const e of d.entries || []) { if (!byDay.has(e.entry_date)) byDay.set(e.entry_date, []); byDay.get(e.entry_date).push(e); }
      $("ledger-days").replaceChildren(...[...byDay].map(([day, rows]) => {
        const g = el("div", "day-group"), h = el("div", "day-head");
        const total = rows.filter((r) => r.kind === "expense").reduce((a, r) => a + r.amount_cents, 0);
        h.append(el("span", "", day.slice(5).replace("-", ".")), el("span", "", "支出 " + money(total)));
        g.append(h);
        for (const r of rows) {
          const row = el("div", "entry"), main = el("div", "row-main"), title = el("span", "row-title", r.note || r.category);
          title.append(el("span", "tag", r.source === "voice" ? "語音" : "手動"));
          main.append(title, el("span", "row-meta", r.category + (r.payment_method && r.payment_method !== "未指定" ? " · " + r.payment_method : "")));
          row.append(main, el("span", "amount" + (r.kind === "income" ? " income" : ""), (r.kind === "income" ? "+" : "") + money(r.amount_cents)));
          g.append(row);
        }
        return g;
      }));
      $("ledger-note").textContent = byDay.size ? (d.next_offset ? "只顯示前 200 筆。" : "") : "這個月還沒有記帳。";
    } catch (e) { fail(e, $("ledger-note"), "目前讀不到帳本。"); }
  }
  $("ledger-prev").addEventListener("click", () => { ledgerMonth = shiftMonth(ledgerMonth, -1); loadLedger2(); });
  $("ledger-next").addEventListener("click", () => { ledgerMonth = shiftMonth(ledgerMonth, 1); loadLedger2(); });
  $("ledger-new").addEventListener("click", () => {
    const f = {};
    openDialog("手動記一筆", (body) => {
      f.kind = options(input("select"), [["expense", "支出"], ["income", "收入"]], "expense");
      f.amount = input("number", "", { min: "1", step: "1", required: "", inputmode: "numeric" });
      f.date = input("date", taipeiDate(), { required: "" });
      f.note = input("text", "", { maxlength: "120", required: "", placeholder: "例如：午餐" });
      f.cat = input("text", "", { maxlength: "40", placeholder: "留空會自動判斷" });
      f.pay = input("text", "", { maxlength: "40", placeholder: "例如：現金" });
      body.append(field("類型", f.kind), field("金額", f.amount), field("日期", f.date), field("說明", f.note), field("分類", f.cat), field("付款方式", f.pay));
    }, async () => {
      const amount = Math.round(Number(f.amount.value) * 100);
      if (!Number.isFinite(amount) || amount <= 0) return "請輸入金額。";
      const entry = { kind: f.kind.value, amount_cents: amount, entry_date: f.date.value, note: f.note.value.trim() };
      if (f.cat.value.trim()) entry.category = f.cat.value.trim();
      if (f.pay.value.trim()) entry.payment_method = f.pay.value.trim();
      try { await api("POST", "/api/ledger", { action: "save", request_id: crypto.randomUUID(), entry }); loadLedger2(); return ""; }
      catch (e) { return e.status === 400 ? "資料格式不正確。" : "沒有確認記帳成功。"; }
    });
  });
  $("ledger-budget").addEventListener("click", () => {
    const f = {};
    openDialog(ledgerMonth.replace("-", ".") + " 預算", (body) => {
      f.amount = input("number", "", { min: "0", step: "1", required: "" }); body.append(field("金額", f.amount));
    }, async () => {
      try { await api("POST", "/api/ledger", { action: "set_budget", month: ledgerMonth, amount_cents: Math.round(Number(f.amount.value) * 100) }); loadLedger2(); return ""; }
      catch { return "沒有確認儲存成功。"; }
    });
  });

  // ------------------------------------------------------------ 06 automation
  let ambient = null;
  const AMBIENT = { white: "白噪音", soft: "柔和", deep: "低頻" };
  async function ambientCall(body) {
    document.querySelectorAll("[data-asset], #ambient-stop, #ambient-volume").forEach((b) => { b.disabled = true; });
    try {
      const d = body ? await api("POST", "/api/ambient", body) : await api("GET", "/api/ambient");
      if (d.ok !== true || !d.state) throw new Error("bad");
      ambient = d.state;
      const left = Number.isInteger(ambient.ends_in_s) ? ambient.ends_in_s : null;
      const until = left === null ? "" : left === 0 ? "，正在淡出" : "，約 " + Math.max(1, Math.round(left / 60)) + " 分鐘後停止";
      $("ambient-note").textContent = ambient.asset ? "正在播放" + AMBIENT[ambient.asset] + until + "。" : "環境音已停止。";
    } catch (e) { ambient = null; fail(e, $("ambient-note"), body ? "操作結果未確認，請稍後再看。" : "環境音目前無法使用。"); }
    document.querySelectorAll("[data-asset]").forEach((b) => { b.disabled = !ambient; b.setAttribute("aria-pressed", String(!!ambient && ambient.asset === b.dataset.asset)); });
    $("ambient-stop").disabled = !ambient || !ambient.asset;
    $("ambient-volume").disabled = !ambient || !ambient.asset;
  }
  document.querySelectorAll("[data-asset]").forEach((b) => b.addEventListener("click", () => {
    const minutes = Number($("ambient-timer").value);
    ambientCall(minutes ? { action: "start", asset: b.dataset.asset, minutes } : { action: "start", asset: b.dataset.asset });
  }));
  $("ambient-stop").addEventListener("click", () => ambientCall({ action: "stop" }));
  $("ambient-volume").addEventListener("input", () => { $("ambient-volume-value").textContent = $("ambient-volume").value + "%"; });
  $("ambient-volume").addEventListener("change", () => {
    if (ambient && ambient.asset) ambientCall({ action: "volume", instance: ambient.instance, generation: ambient.generation, volume: Number($("ambient-volume").value) });
  });
  const NIGHT = ["enabled", "dim_light", "lower_volume", "start", "stop"];
  async function nightCall(body) {
    $("night-save").disabled = true;
    try {
      const d = body ? await api("POST", "/api/nightmode", body) : await api("GET", "/api/nightmode");
      if (d.ok !== true) throw new Error("bad");
      for (const k of NIGHT) { const i = $("night-" + k); if (i.type === "checkbox") i.checked = !!d[k]; else i.value = d[k]; }
      $("night-save").disabled = false; $("night-note").textContent = body ? "已儲存並讀回確認。" : "";
    } catch (e) { fail(e, $("night-note"), body ? "沒有確認儲存成功，請重新整理後確認。" : "目前讀不到夜間模式設定。"); }
  }
  $("night-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const body = Object.fromEntries(NIGHT.map((k) => { const i = $("night-" + k); return [k, i.type === "checkbox" ? i.checked : i.value]; }));
    if (body.start === body.stop) { $("night-note").textContent = "開始和結束時間不能相同。"; return; }
    nightCall(body);
  });
  const EVENT_TEXT = (ev) => !ev ? "" : ev.type === "music_play" ? "播放音樂" : ev.type === "music_stop" ? "停止音樂" : ev.type === "volume" ? "音量 " + ev.volume + "%" :
    ev.type === "lights" ? (ev.light === "dadeng" ? "大燈" : "玄關燈") + (ev.on ? " 開" : " 關") : ev.type === "tts" ? "朗讀「" + String(ev.text).slice(0, 24) + "」" : ev.type;
  async function loadSchedules() {
    try {
      const d = await api("GET", "/api/schedules");
      const list = [...(d.schedules || [])].sort((a, b) => String(a.time).localeCompare(String(b.time)));
      $("sched-list").replaceChildren(...list.map((s) => {
        const li = el("li", "with-time" + (s.enabled ? "" : " off")), main = el("div", "row-main"), acts = el("div", "row-actions");
        main.append(el("span", "row-title", EVENT_TEXT(s.event)), el("span", "row-meta", (s.kind === "weekly" ? daysText(s.weekdays || []) : String(s.date).replace(/-/g, ".")) + " · " + s.name));
        acts.append(toggleBtn(s.enabled, "啟用 " + s.name, (b, on) => schedAction({ action: "enable", id: s.id, enabled: on }, b)),
          smallBtn("編輯", () => editSchedule(s)),
          smallBtn("刪除", (ev) => { if (confirm("刪除排程「" + s.name + "」？")) schedAction({ action: "delete", id: s.id }, ev.currentTarget); }));
        li.append(el("span", "big-time", s.time), main, acts); return li;
      }));
      $("sched-note").textContent = list.length ? "" : "還沒有排程。";
      $("sched-new").disabled = false;
    } catch (e) { fail(e, $("sched-note"), "目前讀不到排程。"); $("sched-new").disabled = true; }
  }
  async function schedAction(body, btn) {
    if (btn) btn.disabled = true;
    try { await api("POST", "/api/schedules", body); } catch (e) { fail(e, $("sched-note"), "操作沒有確認成功。"); }
    loadSchedules();
  }
  async function editSchedule(s0) {
    const s = s0 || { name: "", enabled: true, kind: "weekly", date: taipeiDate(), time: "08:00", weekdays: [1, 2, 3, 4, 5], event: { type: "music_play", uri: "" } };
    const lists = await playlists(), f = {};
    openDialog(s0 ? "編輯排程" : "新增排程", (body) => {
      f.time = input("time", s.time, { required: "" });
      f.kind = options(input("select"), [["weekly", "每週"], ["once", "只做一次"]], s.kind);
      f.days = daysPicker(s.weekdays || []); f.date = input("date", s.date || taipeiDate());
      f.type = options(input("select"), [["music_play", "播放音樂"], ["music_stop", "停止音樂"], ["volume", "調整音量"], ["lights", "開關燈"], ["tts", "讓音響說話"]], s.event.type);
      f.uri = options(input("select"), lists.map((p) => [p.id, p.name]), s.event.uri);
      f.vol = input("number", s.event.volume ?? 30, { min: "0", max: "100" });
      f.light = options(input("select"), [["dadeng", "大燈"], ["xuanguan", "玄關燈"]], s.event.light || "dadeng");
      f.on = options(input("select"), [["1", "開"], ["0", "關"]], s.event.on === false ? "0" : "1");
      f.text = input("textarea", s.event.text || "", { maxlength: "800", rows: "3" });
      f.name = input("text", s.name, { maxlength: "80", required: "" });
      const rows = { days: field("星期", f.days), date: field("日期", f.date), uri: field("歌單", f.uri), vol: field("音量", f.vol), light: field("燈", f.light), on: field("動作", f.on), text: field("內容", f.text) };
      const sync = () => {
        rows.days.hidden = f.kind.value !== "weekly"; rows.date.hidden = f.kind.value === "weekly";
        const t = f.type.value; rows.uri.hidden = t !== "music_play"; rows.vol.hidden = t !== "volume";
        rows.light.hidden = rows.on.hidden = t !== "lights"; rows.text.hidden = t !== "tts";
      };
      f.kind.addEventListener("change", sync); f.type.addEventListener("change", sync); sync();
      body.append(field("時間", f.time), field("頻率", f.kind), rows.days, rows.date, field("動作", f.type), rows.uri, rows.vol, rows.light, rows.on, rows.text, field("名稱", f.name),
        el("p", "note", "環境音的開始／停止事件需要後端支援，之後加入。"));
    }, async () => {
      const t = f.type.value;
      const event = t === "music_play" ? { type: t, uri: f.uri.value } : t === "music_stop" ? { type: t } : t === "volume" ? { type: t, volume: Number(f.vol.value) } :
        t === "lights" ? { type: t, light: f.light.value, on: f.on.value === "1" } : { type: t, text: f.text.value.trim() };
      if (t === "music_play" && !event.uri) return "請選一個歌單。";
      const sched = { name: f.name.value.trim(), enabled: s.enabled, kind: f.kind.value, date: f.kind.value === "once" ? f.date.value : null, time: f.time.value,
        weekdays: f.kind.value === "weekly" ? pickedDays(f.days) : [], event };
      if (s0) sched.id = s0.id;
      if (!sched.name) return "請輸入名稱。";
      if (sched.kind === "weekly" && !sched.weekdays.length) return "請至少選一天。";
      try { await api("POST", "/api/schedules", { action: "upsert", schedule: sched }); loadSchedules(); return ""; }
      catch (e) { return e.status === 400 ? "資料格式不正確（單次排程不能設在過去）。" : "沒有確認儲存成功。"; }
    });
  }
  $("sched-new").addEventListener("click", () => editSchedule(null));

  // ------------------------------------------------------------ 07 chat
  function showTab(records) {
    $("tab-chat").setAttribute("aria-selected", String(!records)); $("tab-records").setAttribute("aria-selected", String(records));
    $("panel-chat").hidden = records; $("panel-records").hidden = !records;
    if (records) loadRecords();
  }
  $("tab-chat").addEventListener("click", () => showTab(false));
  $("tab-records").addEventListener("click", () => showTab(true));
  let chatAvailable = false;
  function renderMessages(list) {
    const box = $("messages");
    box.replaceChildren(...list.map((m) => { const d = el("div", "msg " + (m.role === "user" ? "user" : "bot")); d.append(el("span", "who", m.role === "user" ? "你" : "小愛"), el("p", "", m.content)); return d; }));
    if (!list.length) box.append(el("p", "note", "從一句話開始。這裡的聊天和音響的語音對話分開保存。"));
    box.scrollTop = box.scrollHeight;
  }
  async function loadChat() {
    try {
      const d = await api("GET", "/api/chat"); chatAvailable = !!d.available;
      $("chat-model").textContent = d.available ? "模型 · " + d.model : "聊天模型尚未設定";
      renderMessages(d.messages || []);
    } catch (e) { chatAvailable = false; fail(e, $("chat-model"), "聊天服務無法連線"); }
  }
  const mode = () => document.querySelector("input[name=mode]:checked").value;
  function syncComposer() {
    const speak = mode() === "speak";
    $("composer-text").maxLength = speak ? 800 : 4000;
    $("composer-text").placeholder = speak ? "輸入要音響念出的內容" : "想聊什麼？";
    $("composer-send").textContent = speak ? "讓音響念" : "送出";
    $("composer-count").textContent = Array.from($("composer-text").value).length + " / " + (speak ? 800 : 4000);
  }
  document.querySelectorAll("input[name=mode]").forEach((r) => r.addEventListener("change", syncComposer));
  $("composer-text").addEventListener("input", syncComposer);
  $("composer-text").addEventListener("keydown", (ev) => { if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey) && !ev.isComposing) { ev.preventDefault(); $("composer").requestSubmit(); } });
  $("composer").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = $("composer-text").value.trim(); if (!text) return;
    $("composer-send").disabled = true;
    try {
      if (mode() === "speak") {
        $("chat-note").textContent = "正在請音響朗讀…";
        await api("POST", "/api/speak", { text }); $("chat-note").textContent = "音響已回報念完。";
      } else {
        if (!chatAvailable) { $("chat-note").textContent = "聊天模型尚未設定。"; return; }
        $("chat-note").textContent = "小愛正在想…";
        const d = await api("POST", "/api/chat", { message: text });
        if (!d.ok) throw new Error("bad"); renderMessages(d.messages || []); $("chat-note").textContent = "";
      }
      $("composer-text").value = ""; syncComposer();
    } catch (e) { fail(e, $("chat-note"), "結果沒有確認，未自動重送。請重新整理後確認。"); }
    finally { $("composer-send").disabled = false; }
  });
  $("chat-clear").addEventListener("click", async () => {
    if (!confirm("開始新對話？目前的網頁聊天紀錄會清除，音響紀錄不受影響。")) return;
    try { await api("DELETE", "/api/chat"); renderMessages([]); } catch (e) { fail(e, $("chat-note"), "沒有確認清除成功。"); }
  });
  async function loadRecords() {
    try {
      const d = await api("GET", "/api/conversations");
      const rows = [...(d.entries || [])].filter((r) => r.source !== "test").reverse().slice(0, 200);
      $("records-list").replaceChildren(...rows.map((r) => {
        const li = el("li"), main = el("div", "row-main");
        const t = Date.parse(r.client_time);
        main.append(el("span", "row-title", r.heard || "（沒有聽清楚）"));
        if (r.reply) main.append(el("p", "reply", r.reply));
        li.append(el("span", "row-meta mono", Number.isFinite(t) ? when(t / 1000) : ""), main); return li;
      }));
      $("records-note").textContent = rows.length ? "" : "目前沒有紀錄。";
    } catch (e) { fail(e, $("records-note"), "目前讀不到音響紀錄。"); }
  }
  $("records-clear").addEventListener("click", async () => {
    if (!confirm("清除所有音響對話紀錄？這無法復原。")) return;
    try { await api("DELETE", "/api/conversations"); loadRecords(); } catch (e) { fail(e, $("records-note"), "沒有確認清除成功。"); }
  });

  // ------------------------------------------------------------ 08 system
  async function loadSystem() {
    // speakers
    let stereo = null, native = null;
    try { stereo = await api("GET", "/api/stereo"); } catch (e) { if (e.status === 401) return; }
    try { native = await api("GET", "/api/native-stereo"); } catch (e) { if (e.status === 401) return; }
    const observed = stereo && Date.parse(stereo.observed_at);
    const fresh = !!stereo && stereo.status === "observed" && Number.isFinite(observed) && Date.now() - observed < 90000;
    $("speaker-rows").replaceChildren(...["pod-1", "pod-2"].map((n) => {
      const dev = fresh && stereo.devices && stereo.devices[n];
      const li = el("li"), main = el("div", "row-main"), state = el("span", "row-meta");
      main.append(el("span", "row-title", n + (n === "pod-1" ? " · 音源、右聲道" : " · 左聲道")));
      main.append(el("span", "row-meta", dev ? [dev.address, dev.enabled ? "立體聲啟用" : "單機", dev.channel && "聲道 " + dev.channel].filter(Boolean).join(" · ") : "無法連線"));
      state.textContent = dev ? "在線" : "離線"; if (!dev) state.style.color = "var(--alert)";
      li.append(main, state); return li;
    }));
    $("stereo-note").textContent = !stereo ? "無法取得狀態。" : stereo.operation ? "正在處理，請稍候…" : fresh ? "最近查詢 " + new Date(observed).toLocaleTimeString("zh-TW", { hour12: false }) : "目前無法確認兩台音響的狀態。";
    document.querySelectorAll("[data-stereo]").forEach((b) => { b.disabled = !fresh || !!(stereo && stereo.operation); });
    const nAge = native && Date.now() - Date.parse(native.observed_at);
    const nValid = !!native && native.state === "reported" && nAge >= 0 && nAge < 90000;
    $("native-note").textContent = !native ? "無法取得狀態。" : native.operation ? "正在處理，請稍候…" : nValid ? `原廠組隊：左 ${native.left}、右 ${native.right}、主機 ${native.server}` : native.state === "ungrouped" ? "目前沒有組隊。" : "狀態未知。";
    document.querySelector('[data-native="disconnect"]').disabled = !nValid || !!native.operation;
    document.querySelector('[data-native="reconnect"]').disabled = !native || !!native.operation || !native.recovery_available || nValid;
    // services: probe each read endpoint
    const probes = [["燈光（HA）", "/api/lights"], ["排程", "/api/schedules"], ["鬧鐘", "/api/alarms"], ["播放", "/api/player"], ["帳本", "/api/ledger?limit=1"], ["聊天", "/api/chat"], ["天氣與情報", "/api/intelligence"]];
    const results = await Promise.all(probes.map(([, p]) => api("GET", p).then(() => true, (e) => (e.status === 401 ? null : false))));
    if (results.includes(null)) return;
    $("service-list").replaceChildren(...probes.map(([name], i) => {
      const row = el("div", "row" + (results[i] ? "" : " alert")), dd = el("dd");
      if (results[i]) { const dot = el("span", "dot"); dot.setAttribute("aria-hidden", "true"); dd.append(dot, document.createTextNode("正常")); } else dd.textContent = "無法連線";
      row.append(el("dt", "", name), dd); return row;
    }));
    // integrations
    try {
      const d = await api("GET", "/api/integrations");
      $("integration-list").replaceChildren(...(d.integrations || []).map((x) => {
        const li = el("li"), main = el("div", "row-main");
        main.append(el("span", "row-title", x.title || x.domain), el("span", "row-meta", x.domain + " · " + (x.state === "loaded" ? "運作中" : x.state)));
        li.append(main, smallBtn("重新載入", async (ev) => {
          if (!confirm("重新載入「" + (x.title || x.domain) + "」？過程中該整合會暫時中斷。")) return;
          ev.currentTarget.disabled = true;
          try { await api("POST", "/api/integrations", { entry_id: x.entry_id, action: "reload" }); $("integration-note").textContent = "已重新載入。"; }
          catch (e) { fail(e, $("integration-note"), "沒有確認重新載入成功。"); }
          ev.currentTarget.disabled = false;
        })); return li;
      }));
      $("integration-note").textContent = (d.integrations || []).length ? "" : "沒有已安裝的整合。";
    } catch (e) { fail(e, $("integration-note"), "目前讀不到整合清單。"); }
  }
  async function systemAction(path, action, label) {
    if (!confirm(label + "？")) return;
    document.querySelectorAll("[data-stereo], [data-native]").forEach((b) => { b.disabled = true; });
    try { await api("POST", path, { action }); } catch (e) { fail(e, $(path === "/api/stereo" ? "stereo-note" : "native-note"), "操作沒有確認成功。"); }
    setTimeout(loadSystem, 1500);
  }
  const STEREO_LABEL = { enable: "啟用 Spotify 立體聲", swap: "交換左右聲道", reconcile: "重新連線立體聲", disable: "回到 Spotify 單機" };
  document.querySelectorAll("[data-stereo]").forEach((b) => b.addEventListener("click", () => systemAction("/api/stereo", b.dataset.stereo, STEREO_LABEL[b.dataset.stereo])));
  document.querySelectorAll("[data-native]").forEach((b) => b.addEventListener("click", () => systemAction("/api/native-stereo", b.dataset.native, b.dataset.native === "disconnect" ? "解除藍牙雙機" : "恢復藍牙雙機")));

  // ------------------------------------------------------------ nav / theme / auth
  $("contents-toggle").addEventListener("click", () => {
    const nav = document.querySelector(".contents");
    const open = !nav.classList.contains("open");
    nav.classList.toggle("open", open);
    $("contents-toggle").setAttribute("aria-expanded", String(open));
    $("contents-toggle").textContent = open ? "關閉" : "目錄";
  });
  $("theme-toggle").addEventListener("click", () => {
    localStorage.setItem(THEME_KEY, isDark() ? "light" : "dark"); applyTheme();
  });
  $("login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    $("login-submit").disabled = true; $("login-error").hidden = true;
    try {
      applySession(await api("POST", "/api/login", { password: $("login-password").value }));
      $("login-password").value = ""; showApp();
    } catch (e) {
      $("login-error").textContent = e.code === "invalid_credentials" ? "密碼不正確。" : e.status === 429 ? "嘗試太多次，請稍後再試。" : "無法登入，請確認服務狀態。";
      $("login-error").hidden = false;
    } finally { $("login-submit").disabled = false; }
  });
  $("logout").addEventListener("click", async () => {
    try { await api("POST", "/api/logout"); } catch { /* session may already be gone */ }
    showLogin();
  });

  (async () => {
    try { applySession(await api("GET", "/api/session")); showApp(); }
    catch (e) { if (e.status !== 401) { show("view-login"); $("login-error").textContent = "無法連線到 Core。"; $("login-error").hidden = false; } }
  })();
})();
