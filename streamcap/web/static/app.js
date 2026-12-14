// StreamCap web UI. No framework and no build step: the browser runs this file as it is.
// It loads one snapshot, then follows the server's event stream.

const $ = (selector, root = document) => root.querySelector(selector);

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value == null || value === false) continue;
    if (name === "text") node.textContent = value;
    else if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.flat().filter((child) => child != null && child !== false));
  return node;
}

// -- formatting ---------------------------------------------------------------

const pad = (number) => String(number).padStart(2, "0");
const now = () => Date.now() / 1000;

function bytes(count) {
  if (count >= 2 ** 40) return `${(count / 2 ** 40).toFixed(2)} TB`;
  if (count >= 2 ** 30) return `${(count / 2 ** 30).toFixed(2)} GB`;
  if (count >= 2 ** 20) return `${Math.round(count / 2 ** 20)} MB`;
  return `${Math.round(Math.max(0, count) / 1024)} KB`;
}

function clock(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  return `${Math.floor(total / 3600)}:${pad(Math.floor(total / 60) % 60)}:${pad(total % 60)}`;
}

function day(timestamp) {
  const time = new Date(timestamp * 1000);
  return `${time.getMonth() + 1}/${time.getDate()} ${pad(time.getHours())}:${pad(time.getMinutes())}`;
}

function ago(timestamp) {
  const seconds = now() - timestamp;
  if (seconds < 10) return "剛剛";
  if (seconds < 60) return `${Math.floor(seconds)} 秒前`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分鐘前`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小時前`;
  return day(timestamp);
}

// -- talking to the server ----------------------------------------------------

const MESSAGES = {
  offline: "連不上 StreamCap，請確認它還在執行。",
  unrecognised: "看不懂這個輸入，請填 TikTok 的 ID、@ID 或直播網址。",
  duplicate: "已經在清單裡了。",
  not_found: "TikTok 上找不到這個帳號，請確認 ID 有沒有打錯。",
  blocked: "TikTok 暫時拒絕連線，請稍後再試。",
  unavailable: "連不上 TikTok，請稍後再試。",
  invalid_proxy: "Proxy 的格式不對，要像 http://主機:埠 這樣。",
  invalid_ntfy_url: "ntfy 網址的格式不對，要像 https://ntfy.sh/你的主題 這樣。",
  wrong_password: "密碼不對。",
  missing_sessionid: "貼上的內容裡找不到 sessionid，請確認是從已登入的 tiktok.com 匯出的 cookie。",
  unreadable_cookie: "讀不懂貼上的內容。",
  session_expired: "這組 cookie 已經過期，請重新登入 TikTok 後再匯出一次。",
  session_rejected: "TikTok 不接受這組 cookie，請重新登入 TikTok 後再匯出一次。",
  internal: "伺服器內部錯誤，細節在日誌裡。",
};

class ApiError extends Error {
  constructor(status, code, detail) {
    super(code);
    Object.assign(this, { status, code, detail });
  }
}

const explain = (error) => MESSAGES[error.detail] || MESSAGES[error.code] || `發生錯誤（${error.code || error.message}）`;

async function api(method, path, body) {
  const options = { method };
  if (body !== undefined) Object.assign(options, { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new ApiError(0, "offline", "");
  }
  const data = await response.json().catch(() => ({}));
  if (response.ok) return data;
  if (response.status === 401 && data.error === "login_required") showGate();
  throw new ApiError(response.status, data.error || "http_error", data.detail || "");
}

function toast(message) {
  const node = el("div", { class: "toast", text: message });
  $("#toasts").append(node);
  setTimeout(() => node.remove(), 5000);
}

// -- state --------------------------------------------------------------------

const state = { channels: new Map(), settings: null, logins: {}, sources: [], disk: null, online: false, recordings: [] };
const rows = new Map(); // channel id -> the DOM pieces of its row

function applyState(data) {
  for (const id of [...state.channels.keys()]) if (!data.channels.some((channel) => channel.id === id)) drop(id);
  data.channels.forEach(upsert);
  state.sources = data.sources;
  state.logins = data.logins;
  $("#version").textContent = data.version;
  fillSettings(data.settings);
  applyPulse(data);
  paintLogin();
  arrange();
}

function applyPulse({ disk, converting }) {
  state.disk = disk;
  $("#disk").textContent = disk.total ? `磁碟剩 ${bytes(disk.free)}` : "";
  $("#converting").hidden = !converting;
  $("#converting").textContent = `轉檔中 ${converting}`;
  paintBanners();
}

function setOnline(online) {
  state.online = online;
  $("#link").classList.toggle("down", !online);
  $("#link").textContent = online ? "已連線" : "連線中斷";
  paintBanners();
}

function paintBanners() {
  const banners = [];
  const login = primaryLogin();
  const days = login && login.expires_at ? Math.floor((login.expires_at - now()) / 86400) : null;
  if (!state.online) banners.push(["", "和 StreamCap 的連線中斷，正在重新連線…錄影不受影響。"]);
  if (state.disk && state.settings && state.disk.total && state.disk.free < state.settings.min_free_gb * 2 ** 30)
    banners.push(["bad", `磁碟只剩 ${bytes(state.disk.free)}，低於設定的保留空間，已停止錄影。`]);
  if (login && !login.valid) banners.push(["bad", "TikTok 登入已失效，需要登入才看得到的直播暫時錄不了。請到設定頁重新登入。"]);
  else if (days !== null && days < 7) banners.push(["", `TikTok 登入還有 ${Math.max(0, days)} 天到期，請到設定頁重新登入。`]);
  $("#banners").replaceChildren(...banners.map(([tone, text]) => el("p", { class: `banner ${tone}`, text })));
}

// -- channels -----------------------------------------------------------------

const PHASES = {
  pending: { label: "檢查中…", tone: "", rank: 2 },
  offline: { label: "未開播", tone: "", rank: 2 },
  recording: { label: "錄影中", tone: "rec", rank: 0 },
  blocked: { label: "直播中・無法錄影", tone: "warn", rank: 1 },
  disk_full: { label: "磁碟空間不足", tone: "warn", rank: 1 },
  missing: { label: "找不到帳號", tone: "warn", rank: 1 },
  error: { label: "檢查失敗", tone: "warn", rank: 1 },
  paused: { label: "已暫停", tone: "", rank: 3 },
};

const DETAILS = {
  login_required: "這場直播要登入才看得到，請到設定頁登入 TikTok",
  subscribers_only: "訂閱者限定的直播",
  paid_event: "付費直播",
  not_found: "可能已改名、被停權或刪除",
  account_changed: "這個 ID 現在屬於另一個帳號，原本的主播可能改名了",
  blocked: "TikTok 暫時拒絕連線，稍後自動重試",
  unavailable: "連不上 TikTok，稍後自動重試",
  lost: "顯示直播中但收不到畫面，會繼續嘗試",
  internal: "內部錯誤，細節在日誌裡",
};

const phaseOf = (channel) => PHASES[channel.phase] || PHASES.pending;

function createRow(id) {
  const image = el("img", { alt: "", referrerpolicy: "no-referrer", hidden: true });
  const initial = el("span");
  image.addEventListener("load", () => ((image.hidden = false), (initial.hidden = true)));
  image.addEventListener("error", () => ((image.hidden = true), (initial.hidden = false)));
  const row = {
    image,
    initial,
    avatar: "",
    name: el("a", { class: "name", target: "_blank", rel: "noreferrer" }),
    handle: el("span", { class: "handle" }),
    pill: el("span", { class: "pill" }),
    detail: el("span", { class: "detail" }),
    title: el("span", { class: "title" }),
    check: el("button", { class: "quiet", type: "button", text: "檢查", title: "現在就看有沒有開播", onclick: () => act(id, "check") }),
    toggle: el("button", { class: "quiet", type: "button", onclick: () => act(id, "toggle") }),
  };
  const remove = el("button", { class: "quiet danger", type: "button", text: "刪除", onclick: () => act(id, "remove") });
  row.node = el(
    "li",
    {},
    el("div", { class: "avatar" }, image, initial),
    el("div", { class: "who" }, row.name, row.handle),
    el("div", { class: "status" }, row.pill, row.detail, row.title),
    el("div", { class: "actions" }, row.check, row.toggle, remove),
  );
  return row;
}

function describe(channel) {
  const session = channel.session;
  if (channel.phase === "recording" && session) {
    const parts = [el("span", { "data-since": session.started_at, text: clock(now() - session.started_at) })];
    if (session.height) parts.push(` · ${Math.min(session.width, session.height)}p${session.codec === "h265" ? " H.265" : ""}`);
    parts.push(` · ${bytes(session.size)}`);
    if (session.files > 1) parts.push(` · ${session.files} 個檔`);
    if (session.reconnects) parts.push(` · 重連 ${session.reconnects} 次`);
    return parts;
  }
  if (channel.phase === "paused" || channel.phase === "pending") return [];
  const parts = [];
  if (DETAILS[channel.detail]) parts.push(DETAILS[channel.detail]);
  else if (channel.checked_at) parts.push("檢查於 ", el("span", { "data-ago": channel.checked_at, text: ago(channel.checked_at) }));
  if (channel.phase === "offline" && channel.last_live_at) parts.push(` · 上次開播 ${day(channel.last_live_at)}`);
  return parts;
}

function paint(row, channel) {
  const phase = phaseOf(channel);
  const session = channel.session;
  row.node.className = ["channel", channel.phase === "recording" && "recording", phase.rank === 1 && "attention", channel.phase === "paused" && "paused"]
    .filter(Boolean)
    .join(" ");
  row.name.textContent = channel.nickname || channel.handle;
  row.name.href = channel.url;
  row.handle.textContent = `@${channel.handle}`;
  row.initial.textContent = (channel.nickname || channel.handle).slice(0, 1).toUpperCase();
  const avatar = (channel.avatar || "").split("?")[0]; // the signature changes on every check; the picture does not
  if (avatar !== row.avatar) {
    row.avatar = avatar;
    if (channel.avatar) row.image.src = channel.avatar;
  }
  const connecting = channel.phase === "recording" && session && !session.connected;
  row.pill.textContent = connecting ? (session.reconnects ? "重新連線中…" : "連線中…") : phase.label;
  row.pill.className = `pill ${connecting ? "warn" : phase.tone}`;
  row.detail.replaceChildren(...describe(channel));
  row.title.textContent = channel.live ? channel.title : "";
  row.title.hidden = !row.title.textContent;
  row.toggle.textContent = channel.enabled ? "暫停" : "繼續";
  row.check.hidden = !channel.enabled || channel.phase === "recording";
}

function upsert(channel) {
  state.channels.set(channel.id, channel);
  if (!rows.has(channel.id)) rows.set(channel.id, createRow(channel.id));
  paint(rows.get(channel.id), channel);
  arrange();
}

function drop(id) {
  state.channels.delete(id);
  rows.get(id)?.node.remove();
  rows.delete(id);
  arrange();
}

function arrange() {
  const list = $("#channels");
  const channels = [...state.channels.values()].sort((a, b) => phaseOf(a).rank - phaseOf(b).rank || a.added_at - b.added_at);
  channels.forEach((channel, index) => {
    const node = rows.get(channel.id).node;
    if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
  });
  const recording = channels.filter((channel) => channel.phase === "recording").length;
  const attention = channels.filter((channel) => phaseOf(channel).rank === 1).length;
  $("#summary").textContent = [`${channels.length} 個頻道`, recording && `${recording} 個錄影中`, attention && `${attention} 個需要注意`]
    .filter(Boolean)
    .join(" · ");
  $("#summary").hidden = !channels.length;
  $("#channels-empty").hidden = channels.length > 0;
  document.title = recording ? `(${recording} 錄影中) StreamCap` : "StreamCap";
}

async function act(id, action) {
  const channel = state.channels.get(id);
  if (!channel) return;
  try {
    if (action === "check") {
      await api("POST", `/api/channels/${id}/check`);
      rows.get(id).pill.textContent = "檢查中…";
    } else if (action === "toggle") {
      if (channel.phase === "recording" && !confirm(`暫停 @${channel.handle} 會停止正在進行的錄影，確定嗎？`)) return;
      upsert(await api("PATCH", `/api/channels/${id}`, { enabled: !channel.enabled }));
    } else if (action === "remove") {
      if (!confirm(`不再監看 @${channel.handle}？\n已經錄好的檔案會留著。`)) return;
      await api("DELETE", `/api/channels/${id}`);
      drop(id);
    }
  } catch (error) {
    toast(explain(error));
  }
}

$("#add").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("#add-input");
  const entries = [...new Set(input.value.split(/[\s,，、;]+/).filter(Boolean))];
  if (!entries.length) return;
  $("#add-button").disabled = true;
  $("#add-result").replaceChildren();
  const failed = [];
  for (const entry of entries) {
    try {
      const channel = await api("POST", "/api/channels", { input: entry });
      upsert(channel);
      $("#add-result").append(el("li", { text: `已加入 ${channel.nickname || channel.handle}（@${channel.handle}）` }));
    } catch (error) {
      failed.push(entry);
      $("#add-result").append(el("li", { class: "bad", text: `${entry}：${explain(error)}` }));
    }
  }
  input.value = failed.join(" ");
  $("#add-button").disabled = false;
  input.focus();
});

// -- recordings ---------------------------------------------------------------

const STAMP = /_(\d{4})-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)(?:_\d+)?\.[\w.]+$/;
const openFolders = new Set();
let firstListing = true;
let refreshTimer;

const mediaUrl = (path) => `/media/${path.split("/").map(encodeURIComponent).join("/")}`;

async function loadRecordings() {
  try {
    state.recordings = (await api("GET", "/api/recordings")).items;
    paintRecordings();
  } catch (error) {
    toast(explain(error));
  }
}

function fileRow(item) {
  const name = item.path.slice(item.path.lastIndexOf("/") + 1);
  const stamp = STAMP.exec(name);
  const started = stamp ? new Date(stamp[1], stamp[2] - 1, stamp[3], stamp[4], stamp[5], stamp[6]).getTime() / 1000 : null;
  const length = started && item.modified > started && item.modified - started < 86400 ? item.modified - started : null;
  const operations = item.busy
    ? [el("small", { text: "錄影或轉檔中" })]
    : [
        /\.mp4$/i.test(name) && el("button", { class: "quiet", type: "button", text: "播放", onclick: () => play(item, name) }),
        el("a", { class: "op", href: `${mediaUrl(item.path)}?download=1`, text: "下載" }),
        el("button", { class: "quiet danger", type: "button", text: "刪除", onclick: () => removeRecording(item, name) }),
      ];
  return el(
    "tr",
    {},
    el("td", { class: "name", text: name }),
    el("td", { class: "num when", text: day(started || item.modified) }),
    el("td", { class: "num", text: length && !item.busy ? clock(length) : "" }),
    el("td", { class: "num", text: bytes(item.size) }),
    el("td", { class: "ops" }, operations),
  );
}

function paintRecordings() {
  const folders = new Map();
  for (const item of state.recordings) {
    const folder = item.path.includes("/") ? item.path.slice(0, item.path.lastIndexOf("/")) : "（根目錄）";
    if (!folders.has(folder)) folders.set(folder, []);
    folders.get(folder).push(item);
  }
  if (firstListing && folders.size) openFolders.add(folders.keys().next().value); // the most recent one
  firstListing = firstListing && !folders.size;

  const nodes = [...folders].map(([folder, items]) => {
    const body = el("table", { class: "files" });
    const fill = () => body.replaceChildren(el("tbody", {}, items.map(fileRow)));
    const node = el(
      "details",
      { class: "folder", open: openFolders.has(folder) },
      el("summary", {}, folder, el("small", { text: `${items.length} 個檔 · ${bytes(items.reduce((sum, item) => sum + item.size, 0))}` })),
      body,
    );
    if (node.open) fill();
    node.addEventListener("toggle", () => {
      if (node.open) (openFolders.add(folder), fill()); // rows are only built for folders that are open
      else openFolders.delete(folder);
    });
    return node;
  });
  $("#recordings").replaceChildren(...nodes);
  const total = state.recordings.reduce((sum, item) => sum + item.size, 0);
  $("#recordings-total").textContent = state.recordings.length ? `${state.recordings.length} 個檔，共 ${bytes(total)}` : "";
  $("#recordings-empty").hidden = state.recordings.length > 0;
}

async function removeRecording(item, name) {
  if (!confirm(`刪除 ${name}？\n刪掉就救不回來了。`)) return;
  try {
    const result = await api("POST", "/api/recordings/delete", { paths: [item.path] });
    if (result.failed.length) toast("刪不掉，檔案可能正在使用或已經不在了。");
    await loadRecordings();
  } catch (error) {
    toast(explain(error));
  }
}

function play(item, name) {
  const video = $("#player-video");
  $("#player-name").textContent = name;
  $("#player-error").hidden = true;
  video.src = mediaUrl(item.path);
  $("#player").showModal();
  video.play().catch(() => {});
}

$("#player-video").addEventListener("error", () => ($("#player-error").hidden = !$("#player-video").getAttribute("src")));
$("#player-close").addEventListener("click", () => $("#player").close());
$("#player").addEventListener("click", (event) => event.target === $("#player") && $("#player").close());
$("#player").addEventListener("close", () => {
  const video = $("#player-video");
  video.pause();
  video.removeAttribute("src");
  video.load(); // lets go of the file
});
$("#recordings-refresh").addEventListener("click", loadRecordings);

// -- settings -----------------------------------------------------------------

const settingsForm = $("#settings");

function fillSettings(settings) {
  state.settings = settings;
  if (settingsForm.dataset.dirty) return; // do not overwrite what is being typed
  for (const [name, value] of Object.entries(settings)) {
    const field = settingsForm.elements[name];
    if (!field) continue;
    if (field.type === "checkbox") field.checked = value;
    else field.value = value;
  }
  settingsForm.elements.telegram_token.value = "";
  settingsForm.elements.telegram_token.placeholder = settings.telegram_token_set ? "已設定（留空 = 不變；要清掉請填 -）" : "";
  paintBanners();
}

settingsForm.addEventListener("input", () => (settingsForm.dataset.dirty = "1"));

settingsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const result = $("#settings-result");
  const changes = {};
  for (const field of settingsForm.elements) {
    if (!field.name) continue;
    changes[field.name] = field.type === "checkbox" ? field.checked : field.type === "number" ? Number(field.value) : field.value.trim();
  }
  // A secret the server never sends back: empty means "keep", "-" means "forget it".
  changes.telegram_token = changes.telegram_token === "-" ? "" : changes.telegram_token || null;
  try {
    const saved = await api("PUT", "/api/settings", changes);
    delete settingsForm.dataset.dirty;
    fillSettings(saved);
    result.className = "note";
    result.textContent = "已儲存。";
  } catch (error) {
    result.className = "note bad";
    result.textContent = explain(error);
  }
});

$("#notify-test").addEventListener("click", async () => {
  const result = $("#settings-result");
  if (settingsForm.dataset.dirty) return void ((result.className = "note bad"), (result.textContent = "請先儲存設定再測試。"));
  try {
    const outcomes = Object.entries((await api("POST", "/api/notifications/test")).results);
    result.className = outcomes.every(([, outcome]) => outcome === "ok") && outcomes.length ? "note" : "note bad";
    result.textContent = outcomes.length
      ? outcomes.map(([target, outcome]) => `${target}：${outcome === "ok" ? "已送出" : `失敗（${outcome}）`}`).join("，")
      : "還沒有設定任何通知管道。";
  } catch (error) {
    result.className = "note bad";
    result.textContent = explain(error);
  }
});

// -- the optional login ---------------------------------------------------------

const primarySource = () => state.sources[0]?.key || "tiktok";
const primaryLogin = () => state.logins[primarySource()];

function paintLogin() {
  const login = primaryLogin();
  const status = $("#login-status");
  status.className = login && !login.valid ? "note bad" : "note";
  if (!login) status.textContent = "目前沒有登入。一般直播不用登入就能錄。";
  else if (!login.valid) status.textContent = `@${login.username || "?"} 的登入已失效，請重新貼上 cookie。`;
  else {
    const days = login.expires_at ? Math.floor((login.expires_at - now()) / 86400) : null;
    const expiry = days === null ? "" : `，${new Date(login.expires_at * 1000).toLocaleDateString("zh-TW")} 到期（還有 ${Math.max(0, days)} 天）`;
    status.textContent = `已登入：${login.nickname || login.username}（@${login.username}）${expiry}。`;
  }
  $("#login-remove").hidden = !login;
  paintBanners();
}

$("#login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const result = $("#login-result");
  $("#login-save").disabled = true;
  result.className = "note";
  result.textContent = "向 TikTok 確認中…";
  try {
    state.logins[primarySource()] = await api("PUT", `/api/logins/${primarySource()}`, { credential: form.elements.credential.value });
    form.reset();
    result.textContent = "登入成功。";
    paintLogin();
  } catch (error) {
    result.className = "note bad";
    result.textContent = explain(error);
  }
  $("#login-save").disabled = false;
});

$("#login-remove").addEventListener("click", async () => {
  if (!confirm("登出並刪除存在這裡的 cookie？")) return;
  try {
    await api("DELETE", `/api/logins/${primarySource()}`);
    delete state.logins[primarySource()];
    $("#login-result").textContent = "";
    paintLogin();
  } catch (error) {
    toast(explain(error));
  }
});

// -- navigation, clock, connection ----------------------------------------------

const TABS = ["channels", "recordings", "settings"];
const currentTab = () => TABS.find((tab) => location.hash === `#/${tab}`) || "channels";

function route() {
  const tab = currentTab();
  for (const view of document.querySelectorAll(".view")) view.hidden = view.id !== `view-${tab}`;
  for (const link of document.querySelectorAll(".tabs a")) {
    if (link.dataset.tab === tab) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (tab === "recordings") loadRecordings();
}

function tick() {
  if (document.hidden) return;
  for (const node of document.querySelectorAll("[data-since]")) node.textContent = clock(now() - node.dataset.since);
  for (const node of document.querySelectorAll("[data-ago]")) node.textContent = ago(Number(node.dataset.ago));
}

function showGate() {
  stream?.close();
  $("#gate").hidden = false;
  $("main").hidden = true;
}

$("#gate").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("POST", "/api/login", { password: event.currentTarget.elements.password.value });
    $("#gate").hidden = true;
    $("main").hidden = false;
    boot();
  } catch (error) {
    $("#gate-result").className = "note bad";
    $("#gate-result").textContent = explain(error);
  }
});

let stream;

function follow() {
  stream?.close();
  stream = new EventSource("/api/events");
  const on = (kind, handler) => stream.addEventListener(kind, (event) => handler(JSON.parse(event.data)));
  on("state", (data) => (applyState(data), setOnline(true))); // sent on every (re)connect
  on("channel", upsert);
  on("remove", drop);
  on("settings", fillSettings);
  on("pulse", applyPulse);
  on("logins", (logins) => ((state.logins = logins), paintLogin()));
  on("library", () => {
    if (currentTab() !== "recordings") return;
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(loadRecordings, 800);
  });
  stream.onerror = () => {
    setOnline(false);
    // The browser retries a dropped stream by itself, but gives up on an HTTP error.
    if (stream.readyState === EventSource.CLOSED) setTimeout(boot, 3000);
  };
}

async function boot() {
  try {
    applyState(await api("GET", "/api/state"));
  } catch (error) {
    if (error.status !== 401) (setOnline(false), setTimeout(boot, 3000));
    return;
  }
  setOnline(true);
  follow();
}

addEventListener("hashchange", route);
setInterval(tick, 1000);
route();
boot();
