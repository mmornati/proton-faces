/* proton·faces SPA — the application script, loaded by index.html.
 *
 * Kept out of index.html so the Content-Security-Policy can forbid inline
 * scripts (script-src 'self', no 'unsafe-inline'): an injected <script> or
 * on*= attribute in rendered content cannot run. Do not add inline <script>
 * blocks or on*= handler attributes to index.html or to HTML built here; use
 * addEventListener instead.
 */
const $ = (s) => document.querySelector(s);
let state = {
  view: "photos",
  q: "",
  photos: [],
  albumUid: null,
  // photoSource describes what the Photos grid is currently showing.
  // {type:'all'|'album'|'person'|'place', id?, name?, before?}
  photoSource: { type: "all" },
};
let popoverFace = null;
let map = null, markerGroup = null;
// Prev/next navigation context for the photo viewer. Anchored to the in-memory
// photo list whenever a card is opened, so albums and every list view navigate.
let _navUids = [];
let _navIdx = -1;
// infinite scroll for the Photos view
let photoOffset = 0;
// Keyset cursor for the main grid and Favorites (server's next_cursor); other sources page by offset.
let photoCursor = null;
let photoLoading = false;
let photoDone = false;
const photoPage = 200;
const SEARCH_RESULT_CAP = 1000;
const sentinelObserver = new IntersectionObserver((entries) => {
  if (entries[0].isIntersecting) {
    if (state.view === "people") loadMorePeople();
    else loadMorePhotos();
  }
}, { rootMargin: "400px" });

// People pagination + search
let peopleOffset = 0;
let peopleTotal = 0;
let peopleLoading = false;
let peopleQ = "";
const peoplePage = 200;
// Cache the people page-set in memory so tab switches don't refetch.
let peopleGridCache = null; // { q, total, ids: number[] }

async function api(path, opts) {
  return authFetch(path, opts);
}

async function adminFetch(path) {
  try { return await api(path); }
  catch { return null; }
}

// auth.js — bearer-token wrapper + login screen glue.
// Stores the short-lived ACCESS token in localStorage; the refresh token lives
// in an HttpOnly cookie (FP-1) so XSS can't exfiltrate it. Transparently
// refreshes the access token on 401 and shows the login screen if the refresh
// fails. Public endpoints (login/refresh/health/status/limits) skip auth.
const AUTH_STORAGE = "pf.auth";
let _me = null;
let _refreshInflight = null;
let _pending2fa = null;   // pending_token held between the two login steps

function _loadAuth() {
  try { return JSON.parse(localStorage.getItem(AUTH_STORAGE) || "null"); }
  catch { return null; }
}
function _saveAuth(a) {
  if (!a) localStorage.removeItem(AUTH_STORAGE);
  else localStorage.setItem(AUTH_STORAGE, JSON.stringify(a));
}
function _isAuthFreePath(path) {
  return path === "/api/auth/login"
      || path === "/api/auth/2fa/verify"
      || path === "/api/auth/refresh"
      || path === "/api/auth/limits"
      || path === "/api/health";
}

async function _errDetail(r) {
  const t = await r.text();
  if (!t) return `${r.status} ${r.statusText}`;
  try { const j = JSON.parse(t); if (j && j.detail) return j.detail; } catch {}
  return t;
}

async function authFetch(path, opts = {}) {
  opts.headers = { ...(opts.headers || {}) };
  // The refresh cookie must ride along on every request so an auto-refresh on
  // 401 can work; include credentials for same-origin cookie round-trips.
  opts.credentials = "include";
  const a = _loadAuth();
  if (a && a.access_token && !_isAuthFreePath(path)) {
    opts.headers["Authorization"] = `Bearer ${a.access_token}`;
  }
  let r = await fetch(path, opts);
  if (r.status !== 401 || _isAuthFreePath(path)) {
    if (!r.ok) throw new Error(await _errDetail(r));
    // 204 No Content has no body
    if (r.status === 204) return null;
    return r.json();
  }
  // 401: try refreshing once. The server ROTATES the refresh token
  // (P-02 fix) and returns the new one in the HttpOnly cookie, so the
  // stored refresh token is NOT carried forward — only the access token
  // is updated.
  if (a && a.access_token) {
    try {
      const refreshed = await _refreshAccess();
      const next = { ...a, access_token: refreshed.access_token };
      _saveAuth(next);
      opts.headers["Authorization"] = `Bearer ${refreshed.access_token}`;
      r = await fetch(path, opts);
    } catch (e) {
      _signOutLocal();
      showLogin();
      throw new Error("session expired");
    }
  } else {
    _signOutLocal();
    showLogin();
    throw new Error("authentication required");
  }
  if (!r.ok) throw new Error(await _errDetail(r));
  if (r.status === 204) return null;
  return r.json();
}

async function _refreshAccess() {
  // No body — the server reads the refresh token from the HttpOnly cookie
  // that's sent automatically with credentials: "include".
  //
  // Concurrent 401s (Promise.all over several endpoints, the boot burst)
  // must share ONE refresh: the server rotates the refresh token, so a
  // second call would fail and force a logout. The shared promise resolves
  // to the parsed body — sharing the Response object made every awaiter
  // but the first throw "body already consumed" and sign the user out.
  if (!_refreshInflight) {
    _refreshInflight = fetch("/api/auth/refresh", {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: "{}",
    }).then(async (r) => {
      if (!r.ok) throw new Error("refresh failed");
      return r.json();
    }).finally(() => { _refreshInflight = null; });
  }
  return _refreshInflight;
}

async function login(username, password) {
  const r = await fetch("/api/auth/login", {
    method: "POST",
    credentials: "include",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (!r.ok) {
    const t = await r.text();
    throw new Error(t || "login failed");
  }
return r.json();
}

async function verify2fa(pendingToken, code) {
  const r = await fetch("/api/auth/2fa/verify", {
    method: "POST",
    credentials: "include",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ pending_token: pendingToken, code }),
  });
  if (!r.ok) {
    const t = await r.text();
    throw new Error(t || "2FA verification failed");
  }
  return r.json();
}

function _applyAuth(data) {
  // Only the short-lived access token goes to localStorage; the refresh
  // token is held server-side in an HttpOnly cookie.
  _saveAuth({
    access_token: data.access_token,
    user: data.user,
  });
  _me = data.user;
  return data.user;
}

async function logout() {
  try {
    const a = _loadAuth();
    if (a && a.access_token) {
      await fetch("/api/auth/logout", {
        method: "POST",
        credentials: "include",
        headers: { Authorization: `Bearer ${a.access_token}` },
      });
    }
  } catch (e) { /* ignore */ }
  _signOutLocal();
}

function _signOutLocal() {
  localStorage.removeItem(AUTH_STORAGE);
  _me = null;
  // Shared-device hygiene: drop everything the service worker cached — the
  // shell (re-cached on the next load) and the thumbnail cache.
  try {
    if (window.caches) caches.keys().then((ks) => Promise.all(ks.map((k) => caches.delete(k)))).catch(() => {});
  } catch (e) { /* ignore */ }
}

async function fetchMe() {
  const a = _loadAuth();
  if (!a || !a.access_token) return null;
  try {
    // authFetch transparently refreshes a stale access token via the
    // HttpOnly refresh cookie (FP-1), so a returning user with a valid
    // cookie is re-authenticated without re-entering their password.
    return await authFetch("/api/auth/me");
  } catch { return null; }
}

// --- login screen ----------------------------------------------------------

// The hint beside the login title used to stay on "checking bridge…" forever.
async function _paintLoginBridgeHint() {
  const hint = $("#login-bridge-hint");
  if (!hint) return;
  hint.textContent = "checking bridge…";
  try {
    const h = await (await fetch("/api/health")).json();
    const b = h && h.bridge;
    hint.textContent = !b || !b.reachable ? "bridge unreachable" : (b.loggedIn ? "bridge connected" : "bridge not signed in");
  } catch (e) {
    hint.textContent = "server unreachable";
  }
}

function showLogin() {
  const lm = $("#loginmodal");
  if (lm) lm.classList.add("open");
  const root = $("#approot");
  if (root) root.style.display = "none";
  // Reset any half-finished 2FA flow from a previous session.
  _pending2fa = null;
  $("#login-password-wrap").style.display = "";
  $("#login-password").required = true;
  $("#login-code-wrap").style.display = "none";
  $("#login-code").value = "";
  // The code field is `required` but hidden during the password step;
  // leave it non-required so native form validation doesn't block login
  // with an un-focusable required control.
  $("#login-code").required = false;
  $("#loginmodaltitle").textContent = "Sign in to proton-faces";
  _paintLoginBridgeHint();
  // Focus the username field on first show.
  setTimeout(() => { const u = $("#login-username"); if (u) u.focus(); }, 0);
}

function hideLogin() {
  const lm = $("#loginmodal");
  if (lm) lm.classList.remove("open");
  const root = $("#approot");
  if (root) root.style.display = "";
}

async function bootAuth() {
  const a = _loadAuth();
  if (!a || !a.access_token) { showLogin(); return false; }
  _me = await fetchMe();
  if (!_me) { _signOutLocal(); showLogin(); return false; }
  hideLogin();
  syncAdminButton();
  return true;
}

function syncAdminButton() {
  const b = $("#btn-admin");
  if (!b) return;
  const allowed = !!(_me && _me.role === "admin" && _me.admin_area !== false);
  b.style.display = allowed ? "" : "none";
  const m = $("#ms-admin");
  if (m) m.hidden = !allowed;
}

async function doLoginSubmit(ev) {
  ev.preventDefault();
  const errEl = $("#login-error");
  errEl.textContent = "";
  const username = $("#login-username").value.trim();
  const password = $("#login-password").value;
  const code = $("#login-code").value.trim();
  const btn = $("#login-submit");
  btn.disabled = true;
  btn.textContent = "Signing in…";
  try {
    if (_pending2fa) {
      const data = await verify2fa(_pending2fa, code);
      _pending2fa = null;
      _applyAuth(data);
      hideLogin();
      $("#login-password").value = "";
      $("#login-code").value = "";
      location.reload();   // cleanest way to drop stale cached payloads from a previous account
      return;
    }
    const data = await login(username, password);
    if (data["2fa_required"]) {
      _pending2fa = data.pending_token;
      $("#login-password").value = "";
      $("#login-password-wrap").style.display = "none";
      // The password field is `required` but hidden during the 2FA step;
      // drop `required` so native form validation doesn't block the code
      // submit with an un-focusable required control.
      $("#login-password").required = false;
      $("#login-code-wrap").style.display = "";
      $("#login-code").required = true;
      $("#loginmodaltitle").textContent = "Enter your authenticator code";
      btn.disabled = false;
      btn.textContent = "Verify";
      setTimeout(() => { const c = $("#login-code"); if (c) c.focus(); }, 0);
      return;
    }
    _applyAuth(data);
    hideLogin();
    $("#login-password").value = "";
    location.reload();   // cleanest way to drop stale cached payloads from a previous account
  } catch (e) {
    errEl.textContent = "Login failed — check your username and password";
    btn.disabled = false;
    btn.textContent = "Sign in";
  }
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fmtDate(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.toLocaleDateString();
}

function fmtAlbumRange(a) {
  if (!a.start_ts) return "—";
  const sy = new Date(a.start_ts * 1000).getFullYear();
  const ey = a.end_ts ? new Date(a.end_ts * 1000).getFullYear() : sy;
  return sy === ey ? String(sy) : `${sy}–${ey}`;
}

function toast(msg, action) {
  const t = document.createElement("div");
  t.className = "toast";
  const span = document.createElement("span");
  span.textContent = msg;
  t.appendChild(span);
  if (action) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "toastaction";
    b.textContent = action.label;
    b.addEventListener("click", () => { t.remove(); action.run(); });
    t.appendChild(b);
  }
  document.body.appendChild(t);
  setTimeout(() => t.remove(), action ? 10000 : 3500);
}

// Offered right after a merge: reverts it (the server keeps 30 days of them,
// also listed under People → Recent merges).
function _undoAction(undoId) {
  if (!undoId) return undefined;
  return { label: "Undo", run: () => undoMerge(undoId) };
}

async function loadRecentMerges() {
  const box = $("#recentmergelist");
  if (!box) return;
  try {
    const d = await api("/api/people/merges?limit=20");
    const rows = d.merges || [];
    if (!rows.length) { box.innerHTML = '<span class="smhint">No merges in the last 30 days.</span>'; return; }
    const when = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
    box.innerHTML = rows.map((m) => {
      const names = m.source_names.filter(Boolean);
      const src = names.length ? names.slice(0, 3).join(", ") + (m.source_count > 3 ? ` +${m.source_count - 3}` : "")
        : (m.source_count === 1 ? "1 unnamed person" : `${m.source_count} unnamed people`);
      return `<div class="rmrow"><span class="rmtext"><b>${esc(src)}</b> → ${esc(m.target_name || "person " + m.target_id)}
        <span class="rmmeta">${m.face_count} faces · ${esc(when.format(new Date(m.created_at * 1000)))}</span></span>
        <button type="button" class="secondary small" data-undo="${m.id}">Undo</button></div>`;
    }).join("");
    box.querySelectorAll("button[data-undo]").forEach((b) => b.addEventListener("click", async () => {
      b.disabled = true;
      await undoMerge(+b.dataset.undo);
    }));
  } catch (e) { box.innerHTML = `<span class="smhint">Error: ${esc(e.message)}</span>`; }
}

// "Who is this?": unnamed clusters that look like a named person. Clusters start
// selected; a click deselects one. Confirming merges the selected ones and
// remembers the others as "not them". Merges can be undone from Recent merges.
let whoisCount = 0;

async function loadWhois() {
  const box = $("#whois");
  if (!box || (_me && _me.role === "read")) return;
  let data;
  try { data = await api("/api/people/name-suggestions?limit=10&per_person=24"); } catch (e) { return; }
  if (!$("#whois")) return;
  box.hidden = !data.people.length;
  whoisCount = data.clusters;
  $("#whoiscount").textContent = whoisCount.toLocaleString();
  $("#whoislist").innerHTML = data.people.map((p) => `
    <div class="whois" data-id="${p.person_id}">
      <div class="whoishead">
        ${p.cover_url ? `<img src="${esc(p.cover_url)}" alt="">` : ""}
        <b data-noi18n>${esc(p.name)}</b>
        <button type="button" class="small" data-whois="yes">Yes, it's them</button>
        <button type="button" class="secondary small" data-whois="no">None of them</button>
      </div>
      <div class="whoisfaces">${p.clusters.map((c) => `
        <button type="button" class="whoisface" aria-pressed="true" data-cluster="${c.person_id}"
          title="${Math.round(c.score * 100)}%"><img loading="lazy" src="${esc(c.cover_url || "")}" alt=""><span>${c.face_count}</span></button>`).join("")}
      </div>
    </div>`).join("") + '<p class="smhint">Click a face to leave it out. Merges can be undone below.</p>';
}

async function onWhoisClick(e) {
  const face = e.target.closest(".whoisface");
  if (face) { face.setAttribute("aria-pressed", face.getAttribute("aria-pressed") !== "true"); return; }
  const button = e.target.closest("[data-whois]");
  if (!button) return;
  const row = button.closest(".whois");
  const all = [...row.querySelectorAll(".whoisface")];
  const picked = (on) => all.filter((f) => (f.getAttribute("aria-pressed") === "true") === on).map((f) => +f.dataset.cluster);
  const yes = button.dataset.whois === "yes" ? picked(true) : [];
  const no = button.dataset.whois === "yes" ? picked(false) : all.map((f) => +f.dataset.cluster);
  const post = (path, ids) => api(`/api/people/${row.dataset.id}/${path}`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ source_ids: ids }) });
  row.querySelectorAll("button").forEach((b) => { b.disabled = true; });
  try {
    if (no.length) await post("reject", no);
    if (yes.length) toast(`${(await post("merge_all", yes)).merged_count} groups named`);
    row.remove();
    whoisCount -= all.length;
    $("#whoiscount").textContent = whoisCount.toLocaleString();
    if (!document.querySelector(".whois")) loadWhois();
  } catch (err) {
    toast("Error: " + err.message);
    row.querySelectorAll("button").forEach((b) => { b.disabled = false; });
  }
}

async function undoMerge(undoId) {
  try {
    const r = await api(`/api/people/merges/${undoId}/undo`, { method: "POST" });
    toast(`Merge undone · ${r.restored.length} ${r.restored.length === 1 ? "person" : "people"} restored`);
    if (state.view === "people") loadPeople(peopleQ);
  } catch (e) { toast("Undo failed: " + e.message); }
}

function showLoader(msg) {
  $("#lmsg").textContent = msg || "";
  $("#loader").classList.add("open");
}
function hideLoader() {
  $("#loader").classList.remove("open");
}

// One delegated listener on #view instead of re-binding every card after
// each infinite-scroll append: the old code re-queried the WHOLE grid, so a
// card rendered on page 1 carried N listeners after N pages — N PATCH
// requests per star click and N openDetail() calls per tap.
function _bindGridDelegation(el) {
  if (el.dataset.gridBound) return;
  el.dataset.gridBound = "1";
  _bindLongPress(el);
  el.addEventListener("click", async (e) => {
    const sel = e.target.closest(".selbtn");
    if (sel && el.contains(sel)) { e.stopPropagation(); _toggleSel(sel.dataset.uid, e.shiftKey); return; }
    if (_suppressClick) { _suppressClick = false; e.stopPropagation(); return; }
    if (_sel.size) {
      const simg = e.target.closest(".card img");
      if (simg && el.contains(simg) && simg.dataset.uid) { e.stopPropagation(); _toggleSel(simg.dataset.uid, e.shiftKey); return; }
    }
    const star = e.target.closest(".starbtn");
    if (star && el.contains(star)) {
      e.stopPropagation();
      const uid = star.dataset.uid;
      const newVal = !star.classList.contains("on");
      try {
        const updated = await api(`/api/photos/${uid}`, { method: "PATCH", headers: {"content-type": "application/json"}, body: JSON.stringify({ favorited: newVal }) });
        star.classList.toggle("on", updated.favorited_by_me);
        star.setAttribute("aria-pressed", updated.favorited_by_me ? "true" : "false");
        star.closest(".card")?.classList.toggle("favorited", updated.favorited_by_me);
        // Patch the in-memory row so re-renders don't lose the state.
        const row = state.photos.find((x) => x.uid === uid);
        if (row) row.favorited_by_me = updated.favorited_by_me;
      } catch (err) { toast("Favorite failed: " + err.message); }
      return;
    }
    const badge = e.target.closest(".facebadge");
    if (badge && el.contains(badge)) { e.stopPropagation(); openDetail(badge.dataset.uid); return; }
    const img = e.target.closest(".card img");
    if (img && el.contains(img) && img.dataset.uid) openDetail(img.dataset.uid);
  });
}

function renderPhotos(list, append) {
  const el = $("#view");
  if (!list.length && !append) {
    el.innerHTML = '<div class="empty">No photos yet — the indexer is probably still downloading thumbnails.</div>';
    return;
  }
  if (!append) { _gridMonth = null; _clearSel(); }
  const html = _gridHtml(list);
  if (!append) {
    el.innerHTML = `<div class="grid">${html}</div>`;
  } else {
    const grid = el.querySelector(".grid");
    if (!grid) { el.innerHTML = `<div class="grid">${html}</div>`; }
    else grid.insertAdjacentHTML("beforeend", html);
  }
  _bindGridDelegation(el);
  // sentinel for infinite scroll (Photos and Albums views)
  if ((state.view === "photos" || state.view === "albums") && !photoDone) {
    let sentinel = $("#sentinel");
    if (!sentinel) {
      sentinel = document.createElement("div");
      sentinel.id = "sentinel";
      sentinel.style.height = "1px";
      el.appendChild(sentinel);
    }
    sentinelObserver.observe(sentinel);
  }
}

// Month headings between cards, for lists that run in time order. Ranked
// results (text or face search carry a score) are not chronological.
let _gridMonth = null;
const _MONTH_FMT = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric" });
function _gridHtml(list) {
  let out = "";
  for (const p of list) {
    if ((p.score == null || _searchByDate()) && p.capture_time) {
      const d = new Date(p.capture_time * 1000);
      const key = d.getFullYear() * 12 + d.getMonth();
      if (key !== _gridMonth) {
        _gridMonth = key;
        const ym = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
        const label = esc(_MONTH_FMT.format(d));
        out += _timelineOn()
          ? `<h3 class="monthsep" data-key="${key}" data-ym="${ym}"><button type="button" class="monthjump" aria-haspopup="dialog" title="Jump to another month">${label}<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></button></h3>`
          : `<h3 class="monthsep" data-key="${key}" data-ym="${ym}">${label}</h3>`;
      }
    }
    out += cardHtml(p);
  }
  return out;
}

const _STAR_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true"><path d="M12 3.6l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.9l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8z"/></svg>';
const _PLAY_SVG = '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5.2v13.6a.8.8 0 0 0 1.2.7l11-6.8a.8.8 0 0 0 0-1.4l-11-6.8A.8.8 0 0 0 8 5.2z"/></svg>';

// ----- Multi-select (grid) -----
// Click a card's check (or long-press it on touch) to start selecting; while
// anything is selected a click on a photo toggles it, Shift+click selects a
// range, Esc clears. The bar at the bottom applies one action to all of them.
const _CHECK_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>';
const _sel = new Set();
let _selAnchor = null;
let _suppressClick = false;
const DOWNLOAD_MAX = 50;

function _gridUids() {
  return [...document.querySelectorAll("#view .card img[data-uid]")].map((i) => i.dataset.uid);
}

function _paintSel(uid) {
  document.querySelectorAll(`#view .selbtn[data-uid="${CSS.escape(uid)}"]`).forEach((b) => {
    const on = _sel.has(uid);
    b.setAttribute("aria-pressed", on ? "true" : "false");
    b.closest(".card")?.classList.toggle("selected", on);
  });
}

function _toggleSel(uid, range) {
  if (range && _selAnchor && _selAnchor !== uid) {
    const all = _gridUids();
    const a = all.indexOf(_selAnchor), b = all.indexOf(uid);
    if (a >= 0 && b >= 0) {
      for (const u of all.slice(Math.min(a, b), Math.max(a, b) + 1)) { _sel.add(u); _paintSel(u); }
      _selAnchor = uid;
      _renderSelBar();
      return;
    }
  }
  if (_sel.has(uid)) _sel.delete(uid); else _sel.add(uid);
  _selAnchor = uid;
  _paintSel(uid);
  _renderSelBar();
}

function _clearSel() {
  if (!_sel.size) return;
  const was = [..._sel];
  _sel.clear();
  _selAnchor = null;
  was.forEach(_paintSel);
  _renderSelBar();
}

function _bindLongPress(el) {
  let timer = null, sx = 0, sy = 0;
  const cancel = () => { if (timer) { clearTimeout(timer); timer = null; } };
  el.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse") return;
    const img = e.target.closest(".card img");
    if (!img || !img.dataset.uid) return;
    sx = e.clientX; sy = e.clientY;
    cancel();
    timer = setTimeout(() => {
      timer = null;
      _suppressClick = true;
      if (navigator.vibrate) { try { navigator.vibrate(15); } catch (err) {} }
      _toggleSel(img.dataset.uid, false);
    }, 450);
  });
  el.addEventListener("pointermove", (e) => {
    if (timer && (Math.abs(e.clientX - sx) > 10 || Math.abs(e.clientY - sy) > 10)) cancel();
  });
  ["pointerup", "pointercancel", "pointerleave"].forEach((t) => el.addEventListener(t, cancel));
  el.addEventListener("contextmenu", (e) => { if (e.target.closest(".card img") && _suppressClick) e.preventDefault(); });
}

function _selBar() {
  let bar = $("#selbar");
  if (bar) return bar;
  bar = document.createElement("div");
  bar.id = "selbar";
  bar.setAttribute("role", "toolbar");
  bar.setAttribute("aria-label", "Selected photos");
  bar.hidden = true;
  bar.innerHTML = `
    <button type="button" class="selclose" id="selclear" title="Clear selection (Esc)" aria-label="Clear selection">&times;</button>
    <span id="selcount" aria-live="polite"></span>
    <span class="selactions">
      <button type="button" class="secondary" id="selfav" data-write>Favorite</button>
      <button type="button" class="secondary" id="selarch" data-write>Archive</button>
      <input type="text" id="seltag" placeholder="Add tag…" aria-label="Add a tag to the selected photos" data-write>
      <button type="button" class="secondary" id="seldl">Download</button>
    </span>`;
  document.body.appendChild(bar);
  $("#selclear").onclick = _clearSel;
  $("#selfav").onclick = () => _bulk({ favorited: true }, "Added to favorites");
  $("#selarch").onclick = () => {
    const unarchive = (state.photoSource || {}).type === "archive";
    _bulk({ archived: !unarchive }, unarchive ? "Restored from archive" : "Archived", true);
  };
  $("#seltag").addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    const t = e.target.value.trim();
    if (!t) return;
    e.target.value = "";
    _bulk({ add_tags: [t] }, `Tagged “${t}”`);
  });
  $("#seldl").onclick = _downloadSel;
  return bar;
}

function _renderSelBar() {
  const bar = _selBar();
  const n = _sel.size;
  bar.hidden = n === 0;
  document.body.classList.toggle("selecting", n > 0);
  if (!n) return;
  $("#selcount").textContent = n === 1 ? "1 selected" : `${n} selected`;
  const canWrite = !(_me && _me.role === "read");
  bar.querySelectorAll("[data-write]").forEach((b) => { b.hidden = !canWrite; });
  $("#selarch").textContent = (state.photoSource || {}).type === "archive" ? "Unarchive" : "Archive";
}

async function _bulk(change, done, removeFromGrid) {
  const uids = [..._sel];
  try {
    for (let i = 0; i < uids.length; i += 500) {
      await api("/api/photos/bulk", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ uids: uids.slice(i, i + 500), ...change }),
      });
    }
  } catch (e) { toast("Failed: " + e.message); return; }
  if (change.favorited !== undefined) {
    for (const u of uids) {
      const row = state.photos.find((x) => x.uid === u);
      if (row) row.favorited_by_me = change.favorited;
      document.querySelectorAll(`#view .starbtn[data-uid="${CSS.escape(u)}"]`).forEach((b) => {
        b.classList.toggle("on", change.favorited);
        b.setAttribute("aria-pressed", change.favorited ? "true" : "false");
        b.closest(".card")?.classList.toggle("favorited", change.favorited);
      });
    }
  }
  if (removeFromGrid) {
    const gone = new Set(uids);
    document.querySelectorAll("#view .card img[data-uid]").forEach((img) => {
      if (gone.has(img.dataset.uid)) img.closest(".card").remove();
    });
    state.photos = state.photos.filter((x) => !gone.has(x.uid));
  }
  toast(`${done} · ${uids.length} photo${uids.length === 1 ? "" : "s"}`);
  _clearSel();
}

async function _downloadSel() {
  const uids = [..._sel].slice(0, DOWNLOAD_MAX);
  if (_sel.size > DOWNLOAD_MAX) toast(`Downloading the first ${DOWNLOAD_MAX} photos`);
  const paths = uids.map((u) => `/api/photos/${u}/full`);
  const signed = await _signPaths(paths);
  for (const p of paths) {
    const href = signed[p] || p;
    const a = document.createElement("a");
    a.href = href + (href.includes("?") ? "&" : "?") + "download=1";
    a.download = "";
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
    await new Promise((r) => setTimeout(r, 400));
  }
}

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !_sel.size) return;
  if ($("#detail") && $("#detail").classList.contains("open")) return;
  _clearSel();
});

function cardHtml(p) {
  const isVideo = p.kind === "video";
  const dur = isVideo && p.duration_sec ? fmtDuration(p.duration_sec) : "";
  return `
    <div class="card${isVideo ? " video" : ""}${p.favorited_by_me ? " favorited" : ""}${p.archived ? " archived" : ""}${_sel.has(p.uid) ? " selected" : ""}">
      <img loading="lazy" src="${p.thumb_url}" data-uid="${esc(p.uid)}" alt="">
      <button class="selbtn" data-uid="${esc(p.uid)}" title="Select" aria-label="Select" aria-pressed="${_sel.has(p.uid) ? "true" : "false"}">${_CHECK_SVG}</button>
      ${isVideo ? `<div class="playbadge" aria-label="Video">${_PLAY_SVG}</div>${dur ? `<div class="duration">${esc(dur)}</div>` : ""}` : ""}
      <button class="starbtn${p.favorited_by_me ? " on" : ""}" data-uid="${esc(p.uid)}" title="Favorite" aria-label="Favorite" aria-pressed="${p.favorited_by_me ? "true" : "false"}">${_STAR_SVG}</button>
      ${p.face_count > 0 ? `<button class="facebadge" data-uid="${esc(p.uid)}">${p.face_count === 1 ? "1 face" : p.face_count + " faces"}</button>` : ""}
      <div class="cardmeta"><div class="date">${fmtDate(p.capture_time)}</div>${p.place ? `<div class="place">${esc(p.place)}</div>` : ""}</div>
      ${p.score != null ? `<div class="score">${(p.score * 100).toFixed(0)}%</div>` : ""}
    </div>`;
}

function fmtDuration(s) {
  if (!s || !isFinite(s)) return "";
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (h > 0) return `${h}:${String(m).padStart(2,"0")}:${String(sec).padStart(2,"0")}`;
  return `${m}:${String(sec).padStart(2,"0")}`;
}

async function _signPaths(paths) {
  // Fetch signed URLs for binary endpoints so <img>/<video> tags can load
  // them in prod mode (DEMO_ALLOW_PUBLIC_THUMBS=0). No-op in demo mode where
  // /thumb /full /cover /crop stay world-readable.
  try {
    const r = await api("/api/sign", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ paths }) });
    const out = {};
    for (const u of r.urls || []) out[u.path] = `${u.path}?sig=${u.sig}&exp=${u.exp}`;
    return out;
  } catch (e) {
    return {};  // best-effort; demo mode just uses unsigned paths.
  }
}

async function openLightbox(uid, kindHint, meta) {
  _updateNav();
  $("#lightbox").classList.add("open");
  const img = $("#lbimg");
  const vid = $("#lbvideo");
  img.onerror = null;
  vid.onerror = null;
  img.onload = null;
  vid.onloadeddata = null;
  const fail = () => { hideLoader(); toast("Couldn't load full resolution"); };
  const loaded = () => hideLoader();
  img.style.display = "none";
  vid.style.display = "none";
  vid.pause();
  vid.removeAttribute("src");
  showLoader("Loading full resolution…");
  const fullPath = `/api/photos/${uid}/full`;
  // /meta now carries a signed full_url (1 h TTL — long videos kept
  // re-requesting byte ranges past the old 5 min signature and stalled);
  // fall back to /api/sign only when the caller had no meta to hand over.
  let fullSrc = meta?.full_url;
  if (!fullSrc) {
    const signed = await _signPaths([fullPath]);
    fullSrc = signed[fullPath] || fullPath;
  }
  const isVideo = kindHint === "video";
  try {
    const m = meta || await api(`/api/photos/${uid}/meta`);
    if (!meta && m.full_url) fullSrc = m.full_url;
    if (m.kind === "video") {
      vid.onerror = fail;
      vid.onloadeddata = loaded;
      vid.src = fullSrc;
      vid.style.display = "block";
    } else {
      img.onerror = fail;
      img.onload = loaded;
      img.src = fullSrc;
      img.style.display = "block";
    }
  } catch (e) {
    if (isVideo) {
      vid.onerror = fail;
      vid.onloadeddata = loaded;
      vid.src = fullSrc;
      vid.style.display = "block";
    } else {
      img.onerror = fail;
      img.onload = loaded;
      img.src = fullSrc;
      img.style.display = "block";
    }
  }
}

function _setNavFromPhotos(uid) {
  _navUids = (state.photos || []).map((p) => p.uid);
  _navIdx = _navUids.indexOf(uid);
}

function _updateNav() {
  const has = _navUids.length > 1 && _navIdx >= 0;
  const prev = has && _navIdx > 0;
  const next = has && _navIdx < _navUids.length - 1;
  $("#dprev").hidden = !prev;
  $("#dnext").hidden = !next;
  $("#lbprev").hidden = !prev;
  $("#lbnext").hidden = !next;
  const pos = $("#dpos");
  if (has) {
    pos.textContent = `${_navIdx + 1} / ${_navUids.length}`;
    pos.style.display = "";
  } else {
    pos.textContent = "";
    pos.style.display = "none";
  }
}

// ----- Face-name layer (off by default, remembered per device) -----
const FACE_LAYER_KEY = "pf.faceLayer";
let _faceLayerOn = false;
try { _faceLayerOn = localStorage.getItem(FACE_LAYER_KEY) === "1"; } catch (e) {}
let _detailTok = 0;       // guards against slow responses landing after a newer navigation
let _detailFaceCount = null;
let _navEnter = 0;        // direction the incoming photo should slide in from (-1 / 1 / 0)

function _paintFaceToggle() {
  const btn = $("#dfaces");
  btn.setAttribute("aria-pressed", _faceLayerOn ? "true" : "false");
  btn.title = _faceLayerOn ? "Hide names (N)" : "Show who is in this photo (N)";
  $("#detailimgwrap").classList.toggle("faces-on", _faceLayerOn);
}

function setFaceLayer(on) {
  _faceLayerOn = !!on;
  try { localStorage.setItem(FACE_LAYER_KEY, _faceLayerOn ? "1" : "0"); } catch (e) {}
  _paintFaceToggle();
  const uid = $("#dimg").dataset.uid;
  if (_faceLayerOn) { if (uid) loadFaceBoxes(uid); }
  else { closePopover(); $("#facelayer").replaceChildren(); }
}

// ----- Neighbour prefetch: meta + thumbnail for the photos either side of the
// current one, so a swipe lands on an already-decoded image. -----
const _metaCache = new Map();
function _prefetchNeighbors() {
  const want = new Set();
  for (const d of [1, -1, 2]) {
    const u = _navUids[_navIdx + d];
    if (u) want.add(u);
  }
  for (const k of _metaCache.keys()) if (!want.has(k)) _metaCache.delete(k);
  for (const u of want) {
    if (_metaCache.has(u)) continue;
    const row = (state.photos || []).find((x) => x.uid === u);
    if (row && row.kind === "video") continue;
    const pr = api(`/api/photos/${u}/meta`).then((m) => {
      if (m && m.thumb_url && m.kind !== "video") { const im = new Image(); im.src = m.thumb_url; }
      return m;
    }).catch(() => null);
    _metaCache.set(u, pr);
  }
}

function _goNav(dir) {
  if (_navUids.length < 2 || _navIdx < 0) return;
  const next = _navIdx + dir;
  if (next < 0 || next >= _navUids.length) return;
  _navIdx = next;
  const uid = _navUids[next];
  if ($("#lightbox").classList.contains("open")) openLightbox(uid);
  else { _navEnter = dir; openDetail(uid); }
}

// Slide the incoming photo in from the side it came from.
function _playEnter(dir) {
  const sl = $("#dslide");
  if (!dir || matchMedia("(prefers-reduced-motion: reduce)").matches) {
    sl.style.transition = ""; sl.style.transform = ""; sl.style.opacity = "";
    return;
  }
  sl.style.transition = "none";
  sl.style.transform = `translate3d(${dir * 28}%,0,0)`;
  sl.style.opacity = "0";
  void sl.offsetWidth;
  sl.style.transition = "transform .32s cubic-bezier(.22,1,.36,1), opacity .24s ease-out";
  sl.style.transform = "";
  sl.style.opacity = "1";
}

async function openDetail(uid) {
  // First open (not a prev/next step) adds a history entry, so the phone's
  // back gesture closes the photo instead of leaving the app.
  if (!$("#detail").classList.contains("open") && !(history.state && history.state.overlay)) {
    history.pushState({ overlay: "detail", key: _routeKey }, "", location.hash);
  }
  const tok = ++_detailTok;
  const enter = _navEnter; _navEnter = 0;
  _setNavFromPhotos(uid);
  _updateNav();
  $("#detail").classList.add("open");
  $("#dname").textContent = "Loading…";
  closePopover();
  $("#facelayer").replaceChildren();
  _paintFaceToggle();
  $("#dfull").onclick = () => openLightbox(uid, meta?.kind, meta);
  $("#dplay").onclick = () => startSlideshow(uid);
  $("#ddl").onclick = async () => {
    const path = `/api/photos/${uid}/full`;
    const href = (await _signPaths([path]))[path] || path;
    const a = document.createElement("a");
    a.href = href + (href.includes("?") ? "&" : "?") + "download=1";
    a.download = "";
    document.body.appendChild(a);
    a.click();
    a.remove();
  };
  let meta;
  try {
    const cached = _metaCache.get(uid);
    _metaCache.delete(uid);
    meta = (cached && await cached) || await api(`/api/photos/${uid}/meta`);
  } catch (e) { meta = null; }
  if (tok !== _detailTok) return;
  // Prefer the human-friendly Proton name (usually a short filename) over the
  // long base64 UID; fall back to a truncated UID so the bar never overflows.
  const label = (meta?.name || uid).trim();
  const dn = $("#dname");
  dn.textContent = label.length > 80 ? label.slice(0, 80) + "…" : label;
  dn.title = label;
  const paintFav = (on) => { $("#dfav").classList.toggle("on", !!on); $("#dfav").setAttribute("aria-pressed", on ? "true" : "false"); };
  const paintArch = (on) => {
    $("#darch").classList.toggle("on", !!on);
    $("#darch").setAttribute("aria-pressed", on ? "true" : "false");
    $("#darch-lbl").textContent = on ? "Archived" : "Archive";
  };
  paintFav(meta?.favorited_by_me);
  $("#dfav").onclick = async () => {
    try {
      const u = await api(`/api/photos/${uid}`, { method: "PATCH", headers: {"content-type": "application/json"}, body: JSON.stringify({ favorited: !meta.favorited_by_me }) });
      meta.favorited_by_me = u.favorited_by_me;
      paintFav(u.favorited_by_me);
    } catch (err) { toast("Favorite failed: " + err.message); }
  };
  paintArch(meta?.archived);
  $("#darch").onclick = async () => {
    try {
      const u = await api(`/api/photos/${uid}`, { method: "PATCH", headers: {"content-type": "application/json"}, body: JSON.stringify({ archived: !meta.archived }) });
      meta.archived = u.archived;
      paintArch(u.archived);
    } catch (err) { toast("Archive failed: " + err.message); }
  };

  const wrap = $("#detailimgwrap");
  const img = $("#dimg");
  const vid = $("#dvideo");
  const isVideo = meta?.kind === "video";
  wrap.classList.toggle("isvideo", isVideo);
  _detailFaceCount = meta?.face_count ?? null;
  const fc = $("#dfaces");
  fc.hidden = _detailFaceCount === 0;
  $("#dfacecnt").textContent = _detailFaceCount ? String(_detailFaceCount) : "";
  img.onerror = null;
  vid.onerror = null;
  img.onload = null;
  vid.onloadeddata = null;
  vid.pause();
  vid.removeAttribute("src");
  if (isVideo) {
    img.style.display = "none";
    vid.style.display = "none";
    const fail = () => { hideLoader(); toast("Couldn't load full resolution"); };
    vid.onerror = fail;
    vid.onloadeddata = () => hideLoader();
    showLoader("Loading video…");
    const fullPath = `/api/photos/${uid}/full`;
    let src = meta.full_url;
    if (!src) { const signed = await _signPaths([fullPath]); src = signed[fullPath] || fullPath; }
    if (tok !== _detailTok) return;
    vid.src = src;
    vid.style.display = "block";
    _playEnter(0);
  } else {
    vid.style.display = "none";
    const thumbPath = `/api/photos/${uid}/thumb`;
    // Signed URLs ride along in /meta (one round-trip fewer before the
    // image can start downloading); /api/sign is only the fallback.
    let src = meta?.thumb_url;
    if (!src) { const signed = await _signPaths([thumbPath]); src = signed[thumbPath] || thumbPath; }
    if (tok !== _detailTok) return;
    // Decode off-screen first: the previous photo stays up (or slides away)
    // until the next one can be painted in a single frame, no blank flash.
    const pre = new Image();
    pre.src = src;
    try { await pre.decode(); } catch (e) {
      if (tok !== _detailTok) return;
      toast("Couldn't load image");
    }
    if (tok !== _detailTok) return;
    img.dataset.uid = uid;
    img.src = src;
    img.style.display = "block";
    _playEnter(enter);
    if (_faceLayerOn) loadFaceBoxes(uid);
  }
  loadPhotoMeta(uid, meta);
  _prefetchNeighbors();
}

async function loadPhotoMeta(uid, prefetched) {
  const panel = $("#metapanel");
  panel.innerHTML = '<h3>Details</h3><div class="empty" style="padding:8px 0">Loading…</div>';
  let m = prefetched;
  if (!m) {
    try {
      m = await api(`/api/photos/${uid}/meta`);
    } catch (e) {
      panel.innerHTML = '<h3>Details</h3><div class="empty" style="padding:8px 0">Unavailable</div>';
      return;
    }
  }
  const escv = (v) => esc(v ?? "—");
  // Proton-side tags are read-only metadata; our local tags are editable.
  const protonTags = m.proton_tags || [];
  const tags = protonTags.map((t) => `<span class="tagpill">${escv(t)}</span>`).join("") || "—";
  const albums = (m.albums_detail || [])
    .map((a) => `<span class="tagpill">${escv(a.name)}</span>`).join("") || "—";
  const people = (m.people || [])
    .map((p) => `<span class="tagpill">${escv(p.name || "person " + p.person_id)}</span>`).join("") || "—";
  const size = m.size != null ? fmtBytes(m.size) : "—";
  const dur = m.duration_sec != null ? fmtDuration(m.duration_sec) : null;
  const localTags = m.tags && Array.isArray(m.tags) ? m.tags : [];
  const localTagsHtml = `
    <div class="tageditor">
      ${localTags.map((t) => `<span class="tagpill local" data-tag="${escv(t)}">${escv(t)} <span class="x">×</span></span>`).join("")}
      <input id="taginput" type="text" placeholder="add tag…">
    </div>`;
  // Every value is escaped unless the row is explicitly marked as pre-built
  // HTML (the tag/album/people pills above already escape their inputs).
  // `m.name` and `m.media_type` come from Proton — a photo shared into the
  // library by someone else controls them, so they are untrusted.
  const HTML = true;
  // Who, where, when first; file-level facts sit behind a disclosure.
  const rows = [
    ["People", people, HTML],
    ["Location", m.place || (m.gps_lat != null ? `${m.gps_lat.toFixed(4)}, ${m.gps_lng.toFixed(4)}` : "—")],
    ["Captured", m.capture_time ? fmtDateTime(m.capture_time) : "—"],
    ["Albums", albums, HTML],
    ["Your tags", localTagsHtml, HTML],
    ["Proton tags", tags, HTML],
  ];
  const fileRows = [
    ["Name", m.name],
    ["Type", m.media_type || m.mediaType],
    ["Size", size],
    dur ? ["Duration", dur] : null,
    ["Faces", m.face_count != null ? `${m.face_count}` : "—"],
    ["SHA-1", m.sha1],
    ["UID", m.uid],
  ].filter(Boolean);
  const table = (list) => `<table>${list
    .map(([k, v, html]) => `<tr><td class="k">${escv(k)}</td><td class="v">${html ? v : escv(v)}</td></tr>`).join("")}</table>`;
  panel.innerHTML = `<h3>Details</h3>${table(rows)}<details class="filemeta"><summary>File</summary>${table(fileRows)}</details>`;
  // Tag editor wiring.
  const taginput = $("#taginput");
  if (taginput) {
    taginput.addEventListener("keydown", async (ev) => {
      if (ev.key !== "Enter") return;
      const t = taginput.value.trim();
      if (!t) return;
      const next = Array.from(new Set([...localTags, t.toLowerCase()]));
      try {
        const u = await api(`/api/photos/${uid}/tags`, { method: "PUT", headers: {"content-type": "application/json"}, body: JSON.stringify({ tags: next }) });
        loadPhotoMeta(uid, { ...m, tags: u.tags });
      } catch (err) { toast("Tag failed: " + err.message); }
    });
    panel.querySelectorAll(".tagpill.local").forEach((p) => {
      p.querySelector(".x").addEventListener("click", async () => {
        const t = p.dataset.tag;
        const next = localTags.filter((x) => x !== t);
        try {
          const u = await api(`/api/photos/${uid}/tags`, { method: "PUT", headers: {"content-type": "application/json"}, body: JSON.stringify({ tags: next }) });
          loadPhotoMeta(uid, { ...m, tags: u.tags });
        } catch (err) { toast("Tag remove failed: " + err.message); }
      });
    });
  }
}

function fmtBytes(n) {
  if (n == null) return "—";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i === 0 ? 0 : 1)} ${u[i]}`;
}

function fmtDateTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.toLocaleString();
}

async function loadFaceBoxes(uid) {
  const layer = $("#facelayer");
  let faces = [];
  try {
    const data = await api(`/api/photos/${uid}/faces`);
    faces = data.faces || [];
  } catch (e) { return; }
  // The photo or the toggle may have changed while the request was in flight.
  if (!_faceLayerOn || $("#dimg").dataset.uid !== uid) return;
  const frag = document.createDocumentFragment();
  faces.forEach((f, i) => {
    const [x, y, w, h] = f.bbox;
    const box = document.createElement("div");
    box.className = "facebox" + (f.person_id == null ? " unassigned" : "") + (y < 0.1 ? " below" : "");
    box.style.left = (x * 100) + "%";
    box.style.top = (y * 100) + "%";
    box.style.width = (w * 100) + "%";
    box.style.height = (h * 100) + "%";
    box.style.setProperty("--i", i);
    const tag = document.createElement("div");
    tag.className = "tag";
    tag.textContent = f.person_name || "?";
    box.appendChild(tag);
    box.addEventListener("click", (e) => {
      e.stopPropagation();
      openFacePopover(f, e.clientX, e.clientY);
    });
    frag.appendChild(box);
  });
  layer.replaceChildren(frag);
}

async function openFacePopover(face, x, y) {
  popoverFace = face;
  const pv = $("#popover");
  const nameHtml = face.person_name ? `<h3>${esc(face.person_name)} <span style="color:var(--muted);font-weight:400">(face #${face.id})</span></h3>` : `<h3>Unassigned face #${face.id}</h3>`;
  pv.innerHTML = `${nameHtml}
    <div class="sugg" id="popsugg">
      <div class="sugg-title">Top matches</div>
      <div class="sugg-empty" style="color:var(--muted);font-size:12px">Loading…</div>
    </div>
    <div class="cb" id="popcb">
      <div class="cbrow">
        <input id="popname" placeholder="Search a name or type to create…" value="${esc(face.person_name || "")}" autocomplete="off">
        <button class="secondary small" id="popcreate" title="Assign this face to a new person with the typed name" disabled>＋ New</button>
      </div>
      <div class="ac" id="popac" style="display:none"></div>
    </div>
    <div class="row">
      ${face.person_id ? `<button class="secondary small" id="pop-setcover" title="Use this photo as the main photo for ${esc(face.person_name || "this person")}">Set as cover</button>` : ""}
      <button class="secondary small" id="pop-unassign" style="margin-left:auto">Unassign</button>
    </div>
    <div class="hint">Naming a face auto-tags similar unassigned faces.</div>`;
  pv.classList.add("open");
  pv.style.left = Math.min(x, window.innerWidth - 280) + "px";
  pv.style.top = Math.min(y, window.innerHeight - 320) + "px";
  // Open the autocomplete dropdown upward when the popover sits low on screen.
  if (y > window.innerHeight * 0.6) $("#popcb").classList.add("up");

  const name = $("#popname");
  const ac = $("#popac");
  const createBtn = $("#popcreate");
  name.focus();

  const commit = async (body) => {
    try {
      const r = await api(`/api/faces/${face.id}/person`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      closePopover();
      toast(`Saved. ${r.assigned_similar || 0} similar face(s) auto-tagged.`);
      if (state.view === "people") loadPeople();
      else if ($("#detail").classList.contains("open")) loadFaceBoxes($("#dimg").dataset.uid);
      else if (state.view === "unassigned") loadUnassigned();
    } catch (e) { toast("Error: " + e.message); }
  };
  const pick = (el) => {
    if (el.dataset.pid) commit({ person_id: +el.dataset.pid });
    else if (el.dataset.create || el.dataset.name) commit({ name: el.dataset.name });
  };

  // Typeahead over existing people, plus a "create new" entry when the typed
  // name doesn't exactly match an existing person. Registered BEFORE the
  // async suggest fetch so name search stays usable even while "Top matches"
  // is still loading (the suggest endpoint used to be slow).
  let acTimer = null;
  let acItems = [];
  const renderAc = () => {
    if (!acItems.length) { ac.style.display = "none"; return; }
    ac.style.display = "";
    ac.innerHTML = acItems.map((it) => it.create
      ? `<button class="ac-item create" data-create="1" data-name="${esc(it.name)}">＋ Create new person “${esc(it.name)}”</button>`
      : `<button class="ac-item" data-pid="${it.pid}" data-name="${esc(it.name)}">
           <span class="ac-name">${esc(it.name)}</span>
           <span class="ac-meta">${it.meta}</span>
         </button>`).join("");
    ac.querySelectorAll(".ac-item").forEach((el) => el.addEventListener("click", () => pick(el)));
  };
  let acAbort = null;
  const searchAc = (q) => {
    acItems = [];
    const trimmed = q.trim();
    if (acAbort) acAbort.abort();
    if (!trimmed) { ac.style.display = "none"; return; }
    acAbort = new AbortController();
    const mine = acAbort;
    api(`/api/people?q=${encodeURIComponent(trimmed)}&limit=8`, { signal: mine.signal })
      .then((data) => {
        if (mine.signal.aborted) return;
        const people = data.people || [];
        const exact = people.find((p) => [p.name || "", ...(p.aliases || [])].some((n) => n.toLowerCase() === trimmed.toLowerCase()));
        acItems = people
          .filter((p) => p.id !== face.person_id)
          .map((p) => ({ pid: p.id, name: p.name || "person " + p.id, meta: `${p.photo_count} photos`, create: false }));
        if (!exact) acItems.push({ name: trimmed, create: true });
        renderAc();
      })
      .catch(() => { if (mine.signal.aborted) return; acItems = []; renderAc(); });
  };
  name.addEventListener("input", () => {
    createBtn.disabled = !name.value.trim();
    clearTimeout(acTimer);
    acTimer = setTimeout(() => searchAc(name.value), 180);
  });
  name.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const items = ac.querySelectorAll(".ac-item");
      if (!items.length) return;
      const cur = ac.querySelector(".ac-item.hl");
      let idx = cur ? Array.from(items).indexOf(cur) : -1;
      idx = e.key === "ArrowDown" ? (idx + 1) % items.length : (idx - 1 + items.length) % items.length;
      items.forEach((el) => el.classList.remove("hl"));
      items[idx].classList.add("hl");
      items[idx].scrollIntoView({ block: "nearest" });
      return;
    }
    if (e.key === "Escape") { ac.style.display = "none"; return; }
    if (e.key === "Enter" && name.value.trim()) {
      e.preventDefault();
      const hl = ac.querySelector(".ac-item.hl");
      if (hl) { pick(hl); return; }
      const q = name.value.trim();
      const exact = acItems.find((it) => !it.create && (it.name || "").toLowerCase() === q.toLowerCase());
      if (exact) commit({ person_id: exact.pid });
      else commit({ name: q });
    }
  });
  createBtn.addEventListener("click", () => {
    const q = name.value.trim();
    if (q) commit({ name: q });
  });
  name.addEventListener("focus", () => { if (name.value) searchAc(name.value); });
  $("#pop-unassign").addEventListener("click", async () => {
    try {
      await api(`/api/faces/${face.id}/unassign`, { method: "POST" });
      closePopover();
      toast("Face unassigned.");
      if (state.view === "people") loadPeople();
      else if ($("#detail").classList.contains("open")) loadFaceBoxes($("#dimg").dataset.uid);
      else if (state.view === "unassigned") loadUnassigned();
    } catch (e) { toast("Error: " + e.message); }
  });
  if (face.person_id) {
    $("#pop-setcover").addEventListener("click", async () => {
      try {
        await api(`/api/people/${face.person_id}/cover`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ face_id: face.id }) });
        closePopover();
        toast("Cover photo updated.");
        if (state.view === "people") loadPeople();
      } catch (e) { toast("Error: " + e.message); }
    });
  }

  // Top-5 most similar people, ranked by face→person-mean-embedding similarity.
  // Rendered asynchronously; the "Loading…" placeholder stays visible until it
  // resolves so the name search above is never blocked by this request.
  try {
    const data = await api(`/api/faces/${face.id}/suggest?limit=5`);
    const sugg = data.suggestions || [];
    const box = $("#popsugg");
    if (!sugg.length) {
      box.innerHTML = '<div class="sugg-title">Top matches</div><div class="sugg-empty" style="color:var(--muted);font-size:12px">No people yet — create a name below.</div>';
    } else {
      box.innerHTML = `<div class="sugg-title">Top matches</div>` + sugg.map((s) => `
        <button class="sugg-item" data-pid="${s.person_id}" data-name="${esc(s.name)}">
          ${s.cover_url ? `<img loading="lazy" src="${s.cover_url}" alt="">` : '<div style="width:26px;height:26px;border-radius:6px;background:var(--bg);flex:none"></div>'}
          <span class="sugg-name">${esc(s.name)}</span>
          <span class="sugg-sim">${Math.round(Math.max(0, Math.min(1, s.similarity)) * 100)}%</span>
        </button>`).join("");
      box.querySelectorAll(".sugg-item").forEach((b) => b.addEventListener("click", () => pick(b)));
    }
  } catch (e) {
    const box = $("#popsugg");
    if (box) box.innerHTML = '<div class="sugg-title">Top matches</div><div class="sugg-empty" style="color:var(--muted);font-size:12px">Suggestions unavailable.</div>';
  }
}

function closePopover() {
  $("#popover").classList.remove("open");
  $("#popover").innerHTML = "";
  popoverFace = null;
}

function resetPhotoPaging() {
  photoOffset = 0;
  photoCursor = null;
  photoDone = false;
  const s = $("#sentinel");
  if (s) s.remove();
}

async function loadMemories() {
  const wrap = $("#memorieswrap");
  const box = $("#memories");
  try {
    const today = new Date();
    const data = await api(`/api/memories?limit=12&month=${today.getMonth() + 1}&day=${today.getDate()}`);
    if (!data.photos || !data.photos.length) {
      wrap.style.display = "none";
      return;
    }
    box.innerHTML = `<button class="memhead memtoggle" id="memtoggle" aria-expanded="true">On this day <span class="memchev">&#9660;</span></button>
      <div class="memgridwrap"><div class="memgrid">${data.photos.slice(0, 12).map(cardHtml).join("")}</div></div>`;
    wrap.style.display = "";
    const memtoggle = $("#memtoggle");
    const gridwrap = box.querySelector(".memgridwrap");
    // On mobile/PWA the strip starts collapsed (CSS hides the grid); sync the
    // chevron + aria-expanded so the initial state is correct for screen readers.
    if (matchMedia("(max-width: 940px)").matches) {
      gridwrap.classList.remove("open");
      memtoggle.setAttribute("aria-expanded", "false");
      memtoggle.querySelector(".memchev").textContent = "\u25B6";
    }
    memtoggle.addEventListener("click", () => {
      const willOpen = !gridwrap.classList.contains("open");
      gridwrap.classList.toggle("open");
      memtoggle.setAttribute("aria-expanded", String(willOpen));
      memtoggle.querySelector(".memchev").textContent = willOpen ? "\u25BE" : "\u25B6";
    });
    // Re-bind click handlers for the in-memory cards (openDetail + stars).
    box.querySelectorAll(".card img").forEach((img) => img.addEventListener("click", () => openDetail(img.dataset.uid)));
    box.querySelectorAll(".facebadge").forEach((b) => b.addEventListener("click", (e) => { e.stopPropagation(); openDetail(b.dataset.uid); }));
    box.querySelectorAll(".starbtn").forEach((b) => b.addEventListener("click", async (e) => {
      e.stopPropagation();
      const uid = b.dataset.uid;
      const newVal = !b.classList.contains("on");
      try {
        const updated = await api(`/api/photos/${uid}`, { method: "PATCH", headers: {"content-type": "application/json"}, body: JSON.stringify({ favorited: newVal }) });
        b.classList.toggle("on", updated.favorited_by_me);
        b.textContent = updated.favorited_by_me ? "★" : "☆";
      } catch (err) { toast("Favorite failed: " + err.message); }
    }));
  } catch (e) {
    wrap.style.display = "none";
  }
}

let _photosAbort = null;

// Text search options: the sort order, and what the server read in the query (city, people, dates).
state.searchSort = "relevance";
state.searchIgnore = [];

function _searchByDate() {
  return !!state.q && state.searchSort !== "relevance";
}

function _searchUrl(q, offset) {
  let url = `/api/search?q=${encodeURIComponent(q)}&limit=${photoPage}&offset=${offset}${_filterQS()}`;
  if (state.searchSort !== "relevance") url += `&sort=${state.searchSort}`;
  for (const kind of state.searchIgnore) url += `&detect_${kind}=false`;
  url += `&tz_offset=${new Date().getTimezoneOffset()}`;
  return url;
}

function _renderSearchOpts(interpreted) {
  const box = $("#searchopts");
  box.hidden = !state.q;
  $("#s-sort").value = state.searchSort;
  const hint = $("#searchplace");
  const read = interpreted || {};
  const chips = [
    ["people", "People", (read.people || []).join(", "), "Search everyone"],
    ["place", "Place", read.place, "Search everywhere"],
    ["dates", "Date", read.dates, "Search all dates"],
    ["text", "Written on the photo", read.text, "Search by appearance only"],
  ].filter(([, , value]) => value);
  hint.hidden = !chips.length;
  hint.innerHTML = chips.map(([kind, label, value, action]) =>
    `<span class="fchip"><span>${label}</span> <b data-noi18n>${esc(value)}</b>` +
    `<button type="button" data-ignore="${kind}" aria-label="${action}" title="${action}">&times;</button></span>`).join("");
}

$("#s-sort").addEventListener("change", (e) => {
  state.searchSort = e.target.value;
  if (state.q) loadPhotos();
});
$("#searchplace").addEventListener("click", (e) => {
  const button = e.target.closest("[data-ignore]");
  if (!button) return;
  state.searchIgnore.push(button.dataset.ignore);
  loadPhotos();
});

async function loadPhotos() {
  resetPhotoPaging();
  _feedGen++;
  _resetNewerPaging();
  // Supersede any in-flight load: two debounced searches ("be" then
  // "beach") could otherwise resolve out of order and the slower, stale
  // one would overwrite the grid and state.photos.
  if (_photosAbort) _photosAbort.abort();
  const abort = new AbortController();
  _photosAbort = abort;
  const src = state.photoSource || { type: "all" };
  // "On this day" belongs above today's photos, not above a jumped-to month.
  if (src.type === "all" && !state.beforeTs && !state.q) loadMemories(); else $("#memorieswrap").style.display = "none";
  let url;
  if (state.q) {
    url = _searchUrl(state.q, 0);
  } else if (src.type === "filter") {
    url = `/api/photos?limit=${photoPage}&offset=0${_filterQS()}`;
  } else if (src.type === "album") {
    url = `/api/albums/${encodeURIComponent(src.id)}/photos?limit=${photoPage}&offset=0`;
  } else if (src.type === "person") {
    url = `/api/people/${src.id}/photos?limit=${photoPage}&offset=0`;
  } else if (src.type === "place") {
    url = `/api/photos?place=${encodeURIComponent(src.name)}&limit=${photoPage}&offset=0`;
  } else if (src.type === "favorites") {
    url = `/api/photos?only_favorites=1&limit=${photoPage}&offset=0`;
  } else if (src.type === "archive") {
    url = `/api/photos/archived?limit=${photoPage}&offset=0`;
  } else if (src.type === "tag") {
    url = `/api/photos?tag=${encodeURIComponent(src.name)}&limit=${photoPage}&offset=0`;
  } else if (state.beforeTs) {
    url = `/api/photos?before=${state.beforeTs}&limit=${photoPage}&offset=0`;
  } else {
    url = `/api/photos?limit=${photoPage}&offset=0`;
  }
  if (src.type === "album") showLoader("Loading album…");
  try {
    let data;
    try {
      data = await api(url, { signal: abort.signal });
    } catch (e) {
      if (abort.signal.aborted) return; // superseded by a newer load
      throw e;
    }
    if (abort.signal.aborted) return;
    const rows = data.results || data.photos || [];
    _renderSearchOpts(state.q ? data.interpreted : null);
    renderPhotos(rows, false);
    state.photos = rows;
    _attachTopSentinel();
    _refreshDateRail();
    photoOffset = rows.length;
    photoCursor = data.next_cursor || null;
    if (rows.length < photoPage || (state.q && photoOffset >= SEARCH_RESULT_CAP)) photoDone = true;
  } finally {
    if (src.type === "album") hideLoader();
  }
}

async function loadMorePhotos() {
  if (photoLoading || photoDone) return;
  photoLoading = true;
  const q = state.q;
  const gen = _feedGen;
  try {
    const src = state.photoSource || { type: "all" };
    let url;
    if (q) {
      url = _searchUrl(q, photoOffset);
    } else if (src.type === "filter") {
      url = `/api/photos?limit=${photoPage}&offset=${photoOffset}${_filterQS()}`;
    } else if (src.type === "album") {
      url = `/api/albums/${encodeURIComponent(src.id)}/photos?limit=${photoPage}&offset=${photoOffset}`;
    } else if (src.type === "person") {
      url = `/api/people/${src.id}/photos?limit=${photoPage}&offset=${photoOffset}`;
    } else if (src.type === "place") {
      url = `/api/photos?place=${encodeURIComponent(src.name)}&limit=${photoPage}&offset=${photoOffset}`;
    } else if (src.type === "favorites") {
      url = `/api/photos?only_favorites=1&limit=${photoPage}` +
        (photoCursor ? `&cursor=${encodeURIComponent(photoCursor)}` : `&offset=${photoOffset}`);
    } else if (src.type === "archive") {
      url = `/api/photos/archived?limit=${photoPage}&offset=${photoOffset}`;
    } else if (src.type === "tag") {
      url = `/api/photos?tag=${encodeURIComponent(src.name)}&limit=${photoPage}&offset=${photoOffset}`;
    } else {
      url = `/api/photos?limit=${photoPage}${state.beforeTs ? `&before=${state.beforeTs}` : ""}` +
        (photoCursor ? `&cursor=${encodeURIComponent(photoCursor)}` : `&offset=${photoOffset}`);
    }
    const data = await api(url);
    if (gen !== _feedGen || state.q !== q) return; // the grid was reloaded (date jump, new search) meanwhile
    const rows = data.results || data.photos || [];
    if (rows.length) {
      renderPhotos(rows, true);
      state.photos = state.photos.concat(rows);
      photoOffset += rows.length;
    }
    if ("next_cursor" in data) photoCursor = data.next_cursor || null;
    if (rows.length < photoPage || (q && photoOffset >= SEARCH_RESULT_CAP)) photoDone = true;
  } catch (e) {
    toast("Error loading more: " + e.message);
  } finally {
    photoLoading = false;
  }
}

async function loadPhotoDuplicates() {
  const data = await api("/api/duplicates?limit=200");
  const el = $("#view");
  if (!data.groups.length) {
    el.innerHTML = '<div class="empty">No duplicates found — your library is already unique by content hash.</div>';
    $("#counts").textContent = "";
    return;
  }
  const totalDups = data.groups.reduce((s, g) => s + g.count - 1, 0);
  $("#counts").textContent = `${data.groups.length} duplicate groups · ${totalDups} extra copies`;
  el.innerHTML = `<div class="dupwrap">${data.groups.map((g) => `
    <div class="dupgroup">
      <div class="duphead">${g.count} copies · sha1 <code>${esc(g.sha1.slice(0,12))}…</code></div>
      <div class="dupgrid">${g.photos.map((p) => `
        <div class="dupitem${p.hidden ? " hidden" : ""}">
          <img loading="lazy" src="${p.thumb_url}" data-uid="${esc(p.uid)}" alt="">
          <div class="dupmeta">${fmtDate(p.capture_time)} · ${esc(p.name || "")}</div>
          <div class="dupactions">
            <button class="secondary small dupopen" data-uid="${esc(p.uid)}">open</button>
            <button class="secondary small duphide" data-uid="${esc(p.uid)}">${p.hidden ? "hidden" : "hide"}</button>
          </div>
        </div>`).join("")}</div>
    </div>`).join("")}</div>`;
  el.querySelectorAll(".dupopen").forEach((b) => b.addEventListener("click", () => openDetail(b.dataset.uid)));
  el.querySelectorAll(".duphide").forEach((b) => b.addEventListener("click", async () => {
    const uid = b.dataset.uid;
    const item = b.closest(".dupitem");
    const newHidden = !item.classList.contains("hidden");
    try {
      await api(`/api/photos/${uid}`, { method: "PATCH", headers: {"content-type": "application/json"}, body: JSON.stringify({ hidden: newHidden }) });
      item.classList.toggle("hidden", newHidden);
      b.textContent = newHidden ? "hidden" : "hide";
    } catch (err) { toast("Hide failed: " + err.message); }
  }));
}

async function loadTagsIndex() {
  const data = await api("/api/tags");
  const el = $("#view");
  if (!data.tags.length) {
    el.innerHTML = '<div class="empty">No tags yet. Open a photo and add some under "Your tags".</div>';
    return;
  }
  $("#counts").textContent = `${data.tags.length} tags`;
  el.innerHTML = `<div class="tagindex">${data.tags.map((t) => `<button class="tagchip" data-tag="${esc(t.name)}">${esc(t.name)} <span class="cnt">${t.count}</span></button>`).join("")}</div>`;
  el.querySelectorAll(".tagchip").forEach((b) => b.addEventListener("click", () => {
    state.photoSource = { type: "tag", name: b.dataset.tag };
    document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
    document.querySelector('nav a[data-view="photos"]').classList.add("active");
    state.view = "photos";
    hideDateRail();
    loadPhotos();
  }));
}

async function loadAlbums(q = null) {
  const data = await api(`/api/albums${q ? `?q=${encodeURIComponent(q)}` : ""}`);
  const el = $("#view");
  if (!data.albums.length) {
    $("#counts").textContent = q ? "0 matching" : "0 albums";
    el.innerHTML = `<div class="empty">${q ? "No album matches that name." : "No albums yet."}</div>`;
    return;
  }
  $("#counts").textContent = q ? `${data.albums.length} of ${data.total} matching` : `${data.albums.length} albums`;
  el.innerHTML = `<div class="albums-grid">${data.albums.map((a) => `
    <div class="album" data-uid="${esc(a.uid)}" data-name="${esc(a.name || "Album")}">
      ${a.cover_url ? `<img loading="lazy" src="${a.cover_url}" alt="">` : '<div style="width:100%;height:150px;background:var(--panel2)"></div>'}
      <div class="acap">
        <div class="aname">${esc(a.name || "Album")}</div>
        <div class="acount">${a.photo_count} photos · ${fmtAlbumRange(a)}</div>
      </div>
    </div>`).join("")}</div>`;
  el.querySelectorAll(".album").forEach((card) => card.addEventListener("click", async () => {
    state.photoSource = { type: "album", id: card.dataset.uid, name: card.dataset.name };
    state.beforeTs = null;
    state.view = "photos";
    document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
    document.querySelector('nav a[data-view="photos"]').classList.add("active");
    setViewTitle();
    loadPhotos();
  }));
}

// ---- Date scrubber + jump picker (Photos timeline) -----------------------
// The rail maps the whole library onto its height, one slice per month sized
// by photo count, like the scrubbers of Google / Apple Photos. Only part of
// the library is ever in the DOM, so a jump outside it reloads the grid from
// that month (`before=`) and the grid then pages both ways: older on scroll
// down, newer (`after=`) on scroll up.
let _anchors = [];
let _railSlices = []; // [{ym, y0, y1}] in 0..1, newest first
let _newerOffset = 0;
let _newerDone = true;
let _newerLoading = false;
let _feedGen = 0;
const _MONTH_SHORT = new Intl.DateTimeFormat(undefined, { month: "short" });
const _MONTH_LONG = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric" });
const _ymDate = (ym) => new Date(Number(ym.slice(0, 4)), Number(ym.slice(5, 7)) - 1, 1);
const _ymOf = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
const _timelineOn = () => state.view === "photos" && !state.q && (state.photoSource || {}).type === "all";
const _topbarH = () => parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--topbar-h")) || 62;

function renderDateRail(anchors) {
  _anchors = anchors;
  const wrap = $("#daterailwrap");
  const rail = $("#daterail");
  if (!anchors.length || !_timelineOn()) { hideDateRail(); return; }
  wrap.style.display = "";
  document.body.classList.add("has-daterail");
  // A month's slice follows its photo count, with a floor so a month holding
  // a single photo can still be hit with the pointer.
  const total = anchors.reduce((s, a) => s + (a.n || 1), 0);
  const floor = total / anchors.length * 0.25;
  const weights = anchors.map((a) => (a.n || 1) + floor);
  const sum = weights.reduce((s, w) => s + w, 0);
  let acc = 0;
  _railSlices = anchors.map((a, i) => {
    const y0 = acc / sum;
    acc += weights[i];
    return { ym: a.ym, y0, y1: acc / sum };
  });
  const h = rail.clientHeight || 600;
  let lastY = -100;
  let marks = "";
  _railSlices.forEach((s, i) => {
    const y = anchors[i].ym.slice(0, 4);
    const next = _railSlices[i - 1];
    if (next && next.ym.slice(0, 4) === y) return; // only the newest month of each year
    const px = s.y0 * h;
    const label = px - lastY >= 18;
    if (label) lastY = px;
    marks += `<div class="dr-year${label ? "" : " dot"}" style="top:${(s.y0 * 100).toFixed(3)}%" data-ym="${esc(s.ym)}">${label ? esc(y) : ""}</div>`;
  });
  rail.innerHTML = `${marks}
    <div class="dr-pos" aria-hidden="true"></div>
    <div class="dr-hover" aria-hidden="true"><span></span></div>
    <button type="button" class="dr-handle" aria-label="Jump to a date" title="Drag to scrub, tap to pick a date">
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m7 10 5-5 5 5M7 14l5 5 5-5"/></svg>
    </button>`;
  _syncRailPos();
}

function _sliceAt(frac) {
  frac = Math.min(Math.max(frac, 0), 0.99999);
  return _railSlices.find((s) => frac < s.y1) || _railSlices[_railSlices.length - 1];
}

function _sliceFor(ym) {
  // The grid groups months in local time, the anchors in UTC: fall back to
  // the nearest older month when the exact one is missing.
  return _railSlices.find((s) => s.ym <= ym) || _railSlices[_railSlices.length - 1];
}

function _currentGridYm() {
  const grid = document.querySelector("#view .grid");
  if (!grid || !grid.querySelector(".monthsep")) return null;
  // The month of the first photo row under the sticky headings.
  const r = grid.getBoundingClientRect();
  const y = Math.max(_topbarH() + 44, r.top + 8);
  let el = null;
  for (let dy = 0; dy <= 48 && !el; dy += 12) {
    const hit = document.elementFromPoint(r.left + Math.min(r.width / 2, 60), y + dy);
    el = hit && hit.closest("#view .grid > .card, #view .grid > .monthsep");
  }
  if (!el) el = y > r.bottom ? grid.lastElementChild : grid.firstElementChild;
  while (el && !el.classList.contains("monthsep")) el = el.previousElementSibling;
  return (el || grid.querySelector(".monthsep")).dataset.ym || null;
}

let _railRaf = 0;
let _railIdle = 0;
function _syncRailPos() {
  _railRaf = 0;
  const rail = $("#daterail");
  if (!rail || !_railSlices.length || $("#daterailwrap").style.display === "none") return;
  if (rail.classList.contains("dragging")) return;
  const ym = _currentGridYm();
  const slice = ym ? _sliceFor(ym) : _railSlices[0];
  const frac = (slice.y0 + slice.y1) / 2;
  const pct = (frac * 100).toFixed(3) + "%";
  rail.style.setProperty("--pos", pct);
}

window.addEventListener("scroll", () => {
  if (!_railRaf) _railRaf = requestAnimationFrame(_syncRailPos);
  const wrap = $("#daterailwrap");
  if (!wrap || wrap.style.display === "none") return;
  wrap.classList.add("scrolling");
  clearTimeout(_railIdle);
  _railIdle = setTimeout(() => wrap.classList.remove("scrolling"), 1500);
}, { passive: true });
window.addEventListener("resize", () => { if (_anchors.length && $("#daterailwrap").style.display !== "none") renderDateRail(_anchors); });

(() => {
  const rail = $("#daterail");
  if (!rail) return;
  let drag = null; // {id, moved, fromHandle, startY}
  const fracOf = (e) => {
    const r = rail.getBoundingClientRect();
    return (e.clientY - r.top) / r.height;
  };
  const showHover = (frac) => {
    if (!_railSlices.length) return null;
    const s = _sliceAt(frac);
    const hov = rail.querySelector(".dr-hover");
    if (!hov) return s;
    hov.style.top = (Math.min(Math.max(frac, 0), 1) * 100).toFixed(3) + "%";
    hov.querySelector("span").textContent = _MONTH_LONG.format(_ymDate(s.ym));
    rail.classList.add("hovering");
    return s;
  };
  rail.addEventListener("pointermove", (e) => {
    if (drag && drag.id === e.pointerId) {
      if (Math.abs(e.clientY - drag.startY) > 4) drag.moved = true;
      if (!drag.moved) return;
      rail.classList.add("dragging");
      const frac = Math.min(Math.max(fracOf(e), 0), 1);
      rail.style.setProperty("--pos", (frac * 100).toFixed(3) + "%");
      showHover(frac);
      return;
    }
    if (e.pointerType === "mouse") showHover(fracOf(e));
  });
  rail.addEventListener("pointerleave", (e) => { if (!drag && e.pointerType === "mouse") rail.classList.remove("hovering"); });
  rail.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || !_railSlices.length) return;
    const fromHandle = !!e.target.closest(".dr-handle");
    // On touch only the handle scrubs, so the screen edge still scrolls.
    if (e.pointerType !== "mouse" && !fromHandle) return;
    drag = { id: e.pointerId, moved: false, fromHandle, startY: e.clientY };
    try { rail.setPointerCapture(e.pointerId); } catch (err) { /* pointer already gone */ }
    e.preventDefault();
  });
  const end = (e, cancel) => {
    if (!drag || drag.id !== e.pointerId) return;
    const d = drag;
    drag = null;
    rail.classList.remove("dragging");
    if (e.pointerType !== "mouse") rail.classList.remove("hovering");
    if (cancel) { _syncRailPos(); return; }
    if (!d.moved && d.fromHandle) { openDateJump(); return; }
    jumpToMonth(_sliceAt(fracOf(e)).ym);
  };
  rail.addEventListener("pointerup", (e) => end(e, false));
  rail.addEventListener("pointercancel", (e) => end(e, true));
  rail.addEventListener("keydown", (e) => {
    if (e.target.closest(".dr-handle") && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openDateJump(); }
  });
})();

async function loadAnchors() {
  try {
    const data = await api("/api/photos/anchors");
    renderDateRail(data.anchors || []);
  } catch (e) {
    hideDateRail();
  }
}

function hideDateRail() {
  $("#daterailwrap").style.display = "none";
  document.body.classList.remove("has-daterail");
}

function _refreshDateRail() {
  if (_timelineOn() && _anchors.length) renderDateRail(_anchors);
  else hideDateRail();
}

function _scrollToLoadedMonth(ym) {
  const sep = document.querySelector(`#view .grid > .monthsep[data-ym="${ym}"]`);
  const card = sep && sep.nextElementSibling;
  if (!card) return false;
  const y = card.getBoundingClientRect().top + window.scrollY - _topbarH() - sep.offsetHeight - 6;
  window.scrollTo({ top: Math.max(0, y), behavior: "auto" });
  return true;
}

async function jumpToMonth(ym) {
  closeDateJump();
  if (!ym) return;
  if (_scrollToLoadedMonth(ym)) { _syncRailPos(); return; }
  state.photoSource = { type: "all" };
  state.q = "";
  $("#q").value = "";
  const newest = _anchors.length && ym >= _anchors[0].ym;
  const d = _ymDate(ym);
  state.beforeTs = newest ? null : Math.floor(new Date(d.getFullYear(), d.getMonth() + 1, 1).getTime() / 1000) - 1;
  try {
    await loadPhotos();
  } catch (e) {
    toast("Error: " + e.message);
    return;
  }
  window.scrollTo({ top: 0, behavior: "auto" });
  _syncRailPos();
}

function _resetNewerPaging() {
  _newerOffset = 0;
  _newerDone = !state.beforeTs;
  _newerLoading = false;
}

const _topSentinelObserver = new IntersectionObserver((entries) => {
  if (entries[0].isIntersecting) loadNewerPhotos();
}, { rootMargin: "600px 0px 0px 0px" });

function _attachTopSentinel() {
  const el = $("#view");
  const old = $("#sentinel-top");
  if (old) { _topSentinelObserver.unobserve(old); old.remove(); }
  if (_newerDone || !_timelineOn()) return;
  const s = document.createElement("div");
  s.id = "sentinel-top";
  s.style.height = "1px";
  el.prepend(s);
  _topSentinelObserver.observe(s);
}

async function loadNewerPhotos() {
  if (_newerLoading || _newerDone || !state.beforeTs || !_timelineOn()) return;
  const gen = _feedGen;
  _newerLoading = true;
  try {
    const data = await api(`/api/photos?after=${state.beforeTs}&limit=${photoPage}&offset=${_newerOffset}`);
    if (gen !== _feedGen) return;
    const rows = data.photos || [];
    if (rows.length) _prependPhotos(rows);
    _newerOffset += rows.length;
    if (rows.length < photoPage) {
      _newerDone = true;
      const s = $("#sentinel-top");
      if (s) { _topSentinelObserver.unobserve(s); s.remove(); }
    }
  } catch (e) {
    if (gen === _feedGen) toast("Error loading newer photos: " + e.message);
  } finally {
    if (gen === _feedGen) _newerLoading = false;
  }
  // Still in view (short page, tall screen): keep filling upwards.
  const s = $("#sentinel-top");
  if (s && gen === _feedGen && s.getBoundingClientRect().bottom > -600) loadNewerPhotos();
}

function _prependPhotos(rows) {
  const grid = $("#view .grid");
  if (!grid) return;
  const top = _topbarH();
  const anchor = [...grid.querySelectorAll(".card")].find((c) => c.getBoundingClientRect().bottom > top) || grid.querySelector(".card");
  const before = anchor ? anchor.getBoundingClientRect().top : 0;
  const saved = _gridMonth;
  _gridMonth = null;
  const html = _gridHtml(rows);
  const lastKey = _gridMonth;
  _gridMonth = saved;
  const first = grid.firstElementChild;
  if (first && first.classList.contains("monthsep") && Number(first.dataset.key) === lastKey) first.remove();
  grid.insertAdjacentHTML("afterbegin", html);
  state.photos = rows.concat(state.photos);
  if (anchor) window.scrollBy(0, anchor.getBoundingClientRect().top - before);
}

function openDateJump() {
  if (!_anchors.length) return;
  const box = $("#datejump");
  const counts = {};
  _anchors.forEach((a) => { counts[a.ym] = a.n || 1; });
  const years = [...new Set(_anchors.map((a) => a.ym.slice(0, 4)))];
  const cur = _currentGridYm();
  const curYm = cur ? _sliceFor(cur).ym : _anchors[0].ym;
  box.querySelector(".dj-body").innerHTML = years.map((y) => {
    const months = [];
    for (let m = 1; m <= 12; m++) {
      const ym = `${y}-${String(m).padStart(2, "0")}`;
      const n = counts[ym];
      const name = _MONTH_SHORT.format(new Date(Number(y), m - 1, 1));
      months.push(n
        ? `<button type="button" class="dj-mo${ym === curYm ? " current" : ""}" data-ym="${ym}" title="${esc(_MONTH_LONG.format(new Date(Number(y), m - 1, 1)))} · ${n} photo${n === 1 ? "" : "s"}">${esc(name)}</button>`
        : `<span class="dj-mo empty" aria-hidden="true">${esc(name)}</span>`);
    }
    const yearTotal = _anchors.filter((a) => a.ym.startsWith(y)).reduce((s, a) => s + (a.n || 1), 0);
    return `<section class="dj-year${curYm.startsWith(y) ? " current" : ""}">
      <button type="button" class="dj-y" data-ym="${esc(_anchors.find((a) => a.ym.startsWith(y)).ym)}">${esc(y)} <span>${yearTotal}</span></button>
      <div class="dj-months">${months.join("")}</div>
    </section>`;
  }).join("");
  box.hidden = false;
  document.body.classList.add("dj-open");
  const curBtn = box.querySelector(".dj-mo.current") || box.querySelector(".dj-mo:not(.empty)");
  const curYear = box.querySelector(".dj-year.current");
  if (curYear) curYear.scrollIntoView({ block: "center" });
  if (curBtn) curBtn.focus({ preventScroll: true });
}

function closeDateJump() {
  const box = $("#datejump");
  if (!box || box.hidden) return;
  box.hidden = true;
  document.body.classList.remove("dj-open");
}

(() => {
  const box = $("#datejump");
  if (!box) return;
  box.addEventListener("click", (e) => {
    if (e.target === box || e.target.closest(".dj-close")) { closeDateJump(); return; }
    const b = e.target.closest("button[data-ym]");
    if (b) jumpToMonth(b.dataset.ym);
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !box.hidden) closeDateJump(); });
  $("#view").addEventListener("click", (e) => {
    if (e.target.closest(".monthjump")) { e.preventDefault(); openDateJump(); }
  });
})();

// "Show small clusters" toggle: anonymous clusters below MIN_CLUSTER_SIZE
// are hidden by default (they were 59% of the People page in a real
// library). Persisted per browser.
function _peopleIncludeSmall() {
  try { return localStorage.getItem("pf.people.small") === "1"; } catch (e) { return false; }
}
let peopleHiddenSmall = 0;

async function loadPeople(q = null) {
  if (q !== null) peopleQ = q;
  // Reset paging on every fresh load (search change or first open).
  peopleOffset = 0;
  const small = _peopleIncludeSmall() ? "&include_small=1" : "";
  const data = await api(`/api/people?limit=${peoplePage}&offset=0${peopleQ ? `&q=${encodeURIComponent(peopleQ)}` : ""}${small}`);
  peopleTotal = data.total || 0;
  peopleHiddenSmall = data.hidden_small || 0;
  renderPeopleGrid(data.people || []);
  peopleOffset = (data.people || []).length;
  peopleGridCache = { q: peopleQ, total: peopleTotal };
  // Always render the sentinel: search results also load more.
  attachPeopleSentinel();
}

function attachPeopleSentinel() {
  // The grid is rendered, drop any old sentinel and attach a fresh one.
  const el = $("#view");
  if (!el) return;
  let s = $("#sentinel");
  if (!s) {
    s = document.createElement("div");
    s.id = "sentinel";
    s.style.height = "1px";
    el.appendChild(s);
  }
  sentinelObserver.observe(s);
}

async function loadMorePeople() {
  if (peopleLoading) return;
  // Only paginate the unfiltered grid; filtered result is bounded.
  if (peopleQ) return;
  if (peopleOffset === 0) return; // first page already loaded
  if (peopleTotal && peopleOffset >= peopleTotal) return;
  peopleLoading = true;
  try {
    const small = _peopleIncludeSmall() ? "&include_small=1" : "";
    const data = await api(`/api/people?limit=${peoplePage}&offset=${peopleOffset}${small}`);
    const more = data.people || [];
    if (more.length) {
      const grid = document.querySelector(".people-grid");
      if (grid) {
        peopleOffset += more.length;
        const frag = document.createElement("div");
        frag.innerHTML = more.map(personCardHtml).join("");
        bindPersonCards(more, frag);
        while (frag.firstChild) grid.appendChild(frag.firstChild);
      }
    }
    if (more.length < peoplePage) {
      const s = $("#sentinel");
      if (s) s.remove();
    }
  } finally {
    peopleLoading = false;
  }
}

function personCardHtml(p) {
  return `
    <div class="person" data-id="${p.id}">
      ${p.cover_url ? `<img loading="lazy" decoding="async" src="${p.cover_url}" alt="">` : '<div style="width:84px;height:84px;border-radius:50%;background:var(--panel2);margin:0 auto 8px"></div>'}
      <div class="name">${esc(p.name || "Unknown person")}</div>
      <div class="meta aka"${(p.aliases || []).length ? "" : " hidden"}>${esc((p.aliases || []).join(", "))}</div>
      <div class="meta">${p.photo_count} photos · ${p.face_count} faces</div>
      <button type="button" class="pedit" aria-expanded="false" aria-label="Edit ${esc(p.name || "this person")}"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg></button>
      <input class="rename" placeholder="Name" aria-label="Name" value="${esc(p.name || "")}">
      <div class="pactions" style="display:flex;gap:5px;justify-content:center">
        <button class="small pact cover-btn" data-id="${p.id}" title="Set cover photo" aria-label="Set cover photo"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg></button>
        <button class="small pact merge-btn" data-id="${p.id}" title="Merge into another person" aria-label="Merge into another person"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M6 21V9a9 9 0 0 0 9 9"/></svg></button>
        <button class="small pact person-sim-btn" data-id="${p.id}" title="Find similar people" aria-label="Find similar people"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3z"/></svg></button>
        ${p.name ? `<button class="small pact aka-btn" title="Other names" aria-label="Other names"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.6 13.4 13.4 20.6a2 2 0 0 1-2.8 0L3 13V3h10l7.6 7.6a2 2 0 0 1 0 2.8z"/><circle cx="7.5" cy="7.5" r="1"/></svg></button>` : ""}
        <button class="small pact person-map-btn" data-id="${p.id}" title="Show on map" aria-label="Show on map"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg></button>
      </div>
    </div>`;
}

function renderPeopleGrid(people) {
  const el = $("#view");
  if (!people.length && !peopleQ) {
    el.innerHTML = '<div class="empty">No people found yet.</div>';
    return;
  }
  el.innerHTML = `
    <div id="peopleheader" style="display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap">
      <span id="peopletotal" style="color:var(--muted);font-size:13px"></span>
      <label style="display:flex;align-items:center;gap:6px;color:var(--muted);font-size:13px;cursor:pointer">
        <input type="checkbox" id="peoplesmall" ${_peopleIncludeSmall() ? "checked" : ""}>
        Show small clusters${peopleHiddenSmall ? ` (${peopleHiddenSmall.toLocaleString()} hidden)` : ""}
      </label>
    </div>
    <div class="dups" id="dups">
      <button class="duphead" id="duphead">Suggested merges<span class="dupcount" id="dupcount" style="display:none"></span><span class="dupchev">&#9656;</span></button>
      <div class="dupbody" id="dupbody">
        <div class="duptoolbar">
          <label for="dupthreshold">Min. similarity %</label>
          <input id="dupthreshold" type="number" min="0" max="99" step="1" value="40">
        </div>
        <div class="smrows" id="smrows"><span class="smhint">Expand to check for suggested merges.</span></div>
        <div id="smmoreslot"></div>
      </div>
    </div>
    <details class="recentmerges" id="whois" hidden>
      <summary>Who is this? <span class="dupcount" id="whoiscount"></span></summary>
      <div id="whoislist"></div>
    </details>
    <details class="recentmerges" id="recentmerges">
      <summary>Recent merges</summary>
      <div id="recentmergelist"><span class="smhint">Loading…</span></div>
    </details>
    <div class="people-grid">${people.map(personCardHtml).join("")}</div>`;
  $("#recentmerges").addEventListener("toggle", (e) => { if (e.target.open) loadRecentMerges(); });
  $("#whoislist").addEventListener("click", onWhoisClick);
  if (!peopleQ) loadWhois();
  const total = $("#peopletotal");
  if (peopleQ) {
    total.textContent = `${people.length} of ${peopleTotal} matching`;
  } else {
    total.textContent = `${peopleTotal.toLocaleString()} people`;
  }
  $("#peoplesmall").addEventListener("change", (e) => {
    try { localStorage.setItem("pf.people.small", e.target.checked ? "1" : "0"); } catch (err) {}
    loadPeople();
  });
  $("#duphead").addEventListener("click", toggleDups);
  const savedDupThr = localStorage.getItem("dup_threshold");
  if (savedDupThr != null) $("#dupthreshold").value = savedDupThr;
  $("#dupthreshold").addEventListener("change", () => { loadSuggestedMerges(); });
  $("#dupthreshold").addEventListener("input", (e) => {
    const v = parseInt(e.target.value, 10);
    if (!isNaN(v)) e.target.value = Math.max(0, Math.min(99, v));
  });
  bindPersonCards(people);
}

function toggleDups() {
  const box = $("#dups");
  const willOpen = !box.classList.contains("open");
  box.classList.toggle("open");
  $("#duphead .dupchev").textContent = willOpen ? "\u25BE" : "\u25B6";
  if (willOpen && (box.dataset.dirty || !box.dataset.loaded)) loadSuggestedMerges();
}

function bindPersonCards(people, scope) {
  const el = scope || $("#view");
  el.querySelectorAll(".person").forEach((card) => {
    const pid = +card.dataset.id;
    card.querySelector(".rename").addEventListener("click", (e) => e.stopPropagation());
    const edit = card.querySelector(".pedit");
    if (edit) edit.addEventListener("click", (e) => {
      e.stopPropagation();
      const open = card.classList.toggle("editing");
      edit.setAttribute("aria-expanded", open ? "true" : "false");
      if (open) card.querySelector(".rename").focus({ preventScroll: true });
    });
    card.querySelector(".rename").addEventListener("keydown", async (e) => {
      if (e.key === "Enter") {
        e.stopPropagation();
        const name = e.target.value.trim();
        if (!name) return;
        const r = await api(`/api/people/${pid}/name`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }) });
        if (r.merged) {
          toast(`Merged into existing "…${name}" (auto-tagged ${r.assigned_similar || 0}).`, _undoAction(r.undo_id));
          patchAfterMerge(pid, r.target_id, r);
        } else {
          toast("Renamed.");
        }
      }
    });
    card.querySelector(".merge-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      openMergePicker(pid);
    });
    card.querySelector(".person-sim-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      openSimilarPeople(pid);
    });
    card.querySelector(".cover-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      const img = card.querySelector("img");
      openCoverPicker(pid, { name: card.querySelector(".name")?.textContent, cover_url: img ? img.src : "" });
    });
    card.querySelector(".aka-btn")?.addEventListener("click", async (e) => {
      e.stopPropagation();
      const line = card.querySelector(".aka");
      const typed = prompt("Other names, separated by commas:", line.textContent);
      if (typed === null) return;
      let r;
      try {
        r = await api(`/api/people/${pid}/aliases`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ aliases: typed.split(",") }) });
      } catch (err) { toast(err.message); return; }
      line.textContent = r.aliases.join(", ");
      line.hidden = !r.aliases.length;
      toast(r.aliases.length ? "Other names saved." : "Other names removed.");
    });
    card.querySelector(".person-map-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      showPersonMap(pid);
    });
    card.addEventListener("click", async () => {
      state.photoSource = { type: "person", id: pid };
      state.view = "photos";
      document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
      document.querySelector('nav a[data-view="photos"]').classList.add("active");
      hideDateRail();
      $("#mapwrap").style.display = "none";
      showLoader("Loading photos…");
      try {
        await loadPhotos();
      } catch (e) {
        toast("Error: " + e.message);
      } finally {
        hideLoader();
      }
    });
  });
}

function patchAfterMerge(srcId, targetId, r) {
  const grid = document.querySelector(".people-grid");
  if (!grid) { loadPeople(); return; }
  const src = grid.querySelector(`.person[data-id="${srcId}"]`);
  const tgt = grid.querySelector(`.person[data-id="${targetId}"]`);
  if (src) src.remove();
  if (tgt && r.photo_count != null) {
    tgt.querySelector(".meta").textContent = `${r.photo_count} photos · ${r.face_count} faces`;
  }
  loadSuggestedMerges();
}
let mpSrcId = null;
let mpPeople = [];
let mpSearchTimer = null;

async function openMergePicker(srcId) {
  mpSrcId = srcId;
  $("#mpsrcname").textContent = "Loading…";
  $("#mpsrcimg").src = "";
  $("#mergepick").classList.add("open");
  $("#mpsearch").value = "";
  $("#mpsearch").focus();
  // Pull a starter list of top people (paginated) for the initial render.
  mpPeople = [];
  try {
    const data = await api(`/api/people?limit=200&offset=0`);
    mpPeople = (data.people || []).filter((p) => p.id !== srcId);
    const src = data.people.find((p) => p.id === srcId);
    if (src) {
      $("#mpsrcimg").src = src.cover_url || "";
      $("#mpsrcname").textContent = src.name || "Unknown person";
    } else {
      $("#mpsrcname").textContent = `Person #${srcId}`;
    }
  } catch (e) {
    $("#mpsrcname").textContent = "Unknown person";
  }
  renderMergePickerList();
}

async function renderMergePickerList() {
  const q = $("#mpsearch").value.trim();
  if (q) {
    // Server-side name search (the in-memory `mpPeople` only has the top 200).
    try {
      const data = await api(`/api/people?q=${encodeURIComponent(q)}&limit=200`);
      mpPeople = (data.people || []).filter((p) => p.id !== mpSrcId);
    } catch (e) {}
  }
  const list = $("#mergepicklist");
  const filtered = q
    ? mpPeople
    : mpPeople;
  list.innerHTML = filtered.length
    ? filtered.map((p) => `
      <button class="mpitem" data-tid="${p.id}">
        ${p.cover_url ? `<img loading="lazy" decoding="async" src="${p.cover_url}" alt="">` : '<div style="width:42px;height:42px;border-radius:8px;background:var(--panel2);flex:none"></div>'}
        <div>
          <div class="mpname">${esc(p.name || "Unknown person")}</div>
          <div class="mpmeta">${p.photo_count} photos · ${p.face_count} faces · #${p.id}</div>
        </div>
      </button>`).join("")
    : '<div class="empty">' + (q ? "No matching people." : "No other people to merge into.") + '</div>';
  list.querySelectorAll(".mpitem").forEach((item) => item.addEventListener("click", async () => {
    const target = +item.dataset.tid;
    const r = await api(`/api/people/${mpSrcId}/merge`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ target_id: target }) });
    closeMergePicker();
    toast(`Merged into ${mpPeople.find((p) => p.id === target)?.name || "person " + target}. Auto-tagged ${r.assigned_similar || 0} faces.`, _undoAction(r.undo_id));
    patchAfterMerge(mpSrcId, target, r);
  }));
}

function closeMergePicker() {
  $("#mergepick").classList.remove("open");
  mpSrcId = null;
  mpPeople = [];
}

// --- cover photo picker -----------------------------------------------------
let cpPersonId = null;
let cpFaces = [];
let cpRetried = false;

async function openCoverPicker(personId, person) {
  cpPersonId = personId;
  cpRetried = false;
  $("#cpsrcname").textContent = person && person.name ? person.name : `Person #${personId}`;
  $("#cpsrcimg").src = person && person.cover_url ? person.cover_url : "";
  $("#coverpick").classList.add("open");
  $("#coverpickgrid").innerHTML = '<div class="empty">Loading faces…</div>';
  try {
    const data = await api(`/api/people/${personId}/faces?limit=500`);
    cpFaces = data.faces || [];
    renderCoverPicker();
  } catch (e) {
    $("#coverpickgrid").innerHTML = `<div class="empty">Error loading faces: ${esc(e.message)}</div>`;
  }
}

function renderCoverPicker() {
  const grid = $("#coverpickgrid");
  if (!cpFaces.length) {
    grid.innerHTML = '<div class="empty">No faces found for this person yet.</div>';
    return;
  }
  grid.innerHTML = cpFaces.map((f) => `
    <button class="coverpick-item${f.is_cover ? " current" : ""}${cpSplitSel.has(f.id) ? " splitsel" : ""}" data-fid="${f.id}">
      ${f.crop_url ? `<img loading="lazy" decoding="async" src="${f.crop_url}" alt="">` : '<div style="width:100%;aspect-ratio:1;background:var(--panel2)"></div>'}
      ${f.is_cover ? '<div class="cp-check">✓</div>' : ""}
    </button>`).join("");
  grid.querySelectorAll(".coverpick-item img").forEach((img) =>
    img.addEventListener("error", () => coverPickImgError(img), { once: true }));
  grid.querySelectorAll(".coverpick-item").forEach((item) => item.addEventListener("click", async () => {
    const faceId = +item.dataset.fid;
    if (cpSplitMode) {
      if (cpSplitSel.has(faceId)) cpSplitSel.delete(faceId); else cpSplitSel.add(faceId);
      item.classList.toggle("splitsel", cpSplitSel.has(faceId));
      item.setAttribute("aria-pressed", cpSplitSel.has(faceId) ? "true" : "false");
      _paintSplitBar();
      return;
    }
    try {
      const r = await api(`/api/people/${cpPersonId}/cover`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ face_id: faceId }) });
      toast("Cover photo updated.");
      cpFaces.forEach((f) => f.is_cover = (f.id === r.cover_face_id));
      renderCoverPicker();
      // Refresh the person card cover in place without a full reload.
      const card = document.querySelector(`.person[data-id="${cpPersonId}"]`);
      if (card) {
        const img = card.querySelector("img");
        if (img && r.cover_url) img.src = r.cover_url;
      }
    } catch (e) { toast("Error: " + e.message); }
  }));
}

// A crop <img> failed to load (e.g. expired signed URL in prod). Retry once
// with fresh signed URLs, then show an explicit error tile instead of a
// collapsed grey sliver.
function coverPickImgError(img) {
  if (cpRetried) {
    img.replaceWith(Object.assign(document.createElement("div"), {
      className: "coverpick-err",
      textContent: "unavailable",
    }));
    return;
  }
  cpRetried = true;
  api(`/api/people/${cpPersonId}/faces?limit=500`)
    .then((data) => { cpFaces = data.faces || []; renderCoverPicker(); })
    .catch(() => { cpFaces = []; renderCoverPicker(); });
}

let cpSplitMode = false;
const cpSplitSel = new Set();

function _paintSplitBar() {
  const n = cpSplitSel.size;
  $("#cpsplitcount").textContent = n ? `${n} face${n === 1 ? "" : "s"} selected` : "Tap the faces that are not this person.";
  $("#cpsplitgo").disabled = n === 0;
}

function _setSplitMode(on) {
  cpSplitMode = on;
  cpSplitSel.clear();
  $("#cpsplit").setAttribute("aria-pressed", on ? "true" : "false");
  $("#cpsplit").textContent = on ? "Cancel split" : "Split…";
  $("#cpsplitbar").hidden = !on;
  $("#coverpick").classList.toggle("splitting", on);
  $("#cpsplitname").value = "";
  _paintSplitBar();
  if (cpFaces.length) renderCoverPicker();
}

$("#cpsplit").addEventListener("click", () => _setSplitMode(!cpSplitMode));
$("#cpsplitgo").addEventListener("click", async () => {
  if (!cpSplitSel.size || !cpPersonId) return;
  const btn = $("#cpsplitgo");
  btn.disabled = true;
  try {
    const name = $("#cpsplitname").value.trim();
    const r = await api(`/api/people/${cpPersonId}/split`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ face_ids: [...cpSplitSel], ...(name ? { name } : {}) }),
    });
    cpFaces = cpFaces.filter((f) => !cpSplitSel.has(f.id));
    toast(`Moved ${r.moved} face${r.moved === 1 ? "" : "s"} to ${name ? `“${name}”` : "a new person"}.`);
    _setSplitMode(false);
    if (state.view === "people") loadPeople(peopleQ);
  } catch (e) {
    toast("Split failed: " + e.message);
    btn.disabled = false;
  }
});

function closeCoverPicker() {
  if (cpSplitMode) _setSplitMode(false);
  $("#coverpick").classList.remove("open");
  cpPersonId = null;
  cpFaces = [];
}

// --- similar-people merge assistant ----------------------------------------
let spTargetId = null;
let spPeople = [];
let spTotal = 0;
let spOffset = 0;

function spThresholdValue() {
  return Math.max(0, Math.min(99, parseInt($("#simthreshold").value || "40", 10) || 40));
}
function spAutoSelValue() {
  return Math.max(0, Math.min(99, parseInt($("#spautosel").value || "50", 10) || 50));
}

async function openSimilarPeople(personId) {
  spTargetId = personId;
  spPeople = [];
  spTotal = 0;
  spOffset = 0;
  $("#simpeople").classList.add("open");
  $("#sptargetname").textContent = "Loading…";
  $("#sptargetimg").src = "";
  $("#simmoreslot").innerHTML = "";
  $("#simpeoplelist").innerHTML = '<div class="empty">Loading similar people…</div>';
  const saved = localStorage.getItem("sp_threshold");
  if (saved != null) $("#simthreshold").value = saved;
  const savedAuto = localStorage.getItem("sp_autosel");
  if (savedAuto != null) $("#spautosel").value = savedAuto;
  try {
    const data = await api(`/api/people?limit=200&offset=0`);
    const src = (data.people || []).find((p) => p.id === personId);
    if (src) {
      $("#sptargetimg").src = src.cover_url || "";
      $("#sptargetname").textContent = src.name || "Unknown person";
    } else {
      $("#sptargetname").textContent = `Person #${personId}`;
    }
  } catch (e) {
    $("#sptargetname").textContent = `Person #${personId}`;
  }
  await loadSimilarPeople();
}

async function loadSimilarPeople() {
  if (spTargetId == null) return;
  const list = $("#simpeoplelist");
  const thr = spThresholdValue();
  localStorage.setItem("sp_threshold", String(thr));
  list.innerHTML = '<div class="empty">Loading similar people…</div>';
  try {
    const data = await api(`/api/people/${spTargetId}/similar?threshold=${(thr / 100).toFixed(2)}&limit=50&offset=0`);
    spPeople = data.similar || [];
    spTotal = data.total || 0;
    spOffset = spPeople.length;
  } catch (e) {
    spPeople = [];
    spTotal = 0;
    spOffset = 0;
    list.innerHTML = `<div class="empty">Unavailable: ${esc(String(e.message || e))}</div>`;
    return;
  }
  renderSimilarPeople();
}

function renderSimilarPeople() {
  const list = $("#simpeoplelist");
  if (!spPeople.length) {
    list.innerHTML = '<div class="empty">No people at or above this similarity.</div>';
    $("#simmoreslot").innerHTML = "";
    return;
  }
  const auto = spAutoSelValue();
  list.innerHTML = spPeople.map((p) => `
    <div class="spitem" data-id="${p.person_id}">
      <input type="checkbox" ${p.similarity * 100 >= auto ? "checked" : ""}>
      ${p.cover_url ? `<img loading="lazy" decoding="async" src="${p.cover_url}" alt="">` : '<div style="width:42px;height:42px;border-radius:8px;background:var(--panel2);flex:none"></div>'}
      <div>
        <div class="spname2">${esc(p.name || "Unknown person")}</div>
        <div class="spmeta">${p.photo_count} photos · ${p.face_count} faces · #${p.person_id}</div>
      </div>
      <span class="spbar"><i style="width:${Math.round(p.similarity * 100)}%"></i></span>
      <span class="spsim">${Math.round(p.similarity * 100)}%</span>
    </div>`).join("");
  const more = $("#simmoreslot");
  if (spOffset < spTotal) {
    more.innerHTML = `<button class="smmore" id="spmore">Show more ${Math.min(50, spTotal - spOffset)} of ${spTotal.toLocaleString()}</button>`;
    $("#spmore").addEventListener("click", loadMoreSimilar);
  } else {
    more.innerHTML = "";
  }
}

async function loadMoreSimilar() {
  if (spTargetId == null) return;
  const thr = spThresholdValue();
  const btn = $("#spmore");
  btn.disabled = true;
  btn.textContent = "Loading…";
  try {
    const data = await api(`/api/people/${spTargetId}/similar?threshold=${(thr / 100).toFixed(2)}&limit=50&offset=${spOffset}`);
    const more = data.similar || [];
    spPeople = spPeople.concat(more);
    spTotal = data.total || spTotal;
    spOffset = spPeople.length;
    renderSimilarPeople();
  } catch (e) {
    toast("Error loading more: " + e.message);
    btn.disabled = false;
    btn.textContent = "Show more";
  }
}

function closeSimilarPeople() {
  $("#simpeople").classList.remove("open");
  spTargetId = null;
  spPeople = [];
  spTotal = 0;
  spOffset = 0;
  $("#simmoreslot").innerHTML = "";
}

async function mergeSelectedSimilar() {
  if (spTargetId == null) return;
  const sourceIds = Array.from($("#simpeoplelist").querySelectorAll(".spitem"))
    .filter((el) => el.querySelector("input[type=checkbox]").checked)
    .map((el) => +el.dataset.id);
  if (!sourceIds.length) {
    toast("Select at least one person to merge.");
    return;
  }
  const btn = $("#spmerge");
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Merging…";
  try {
    const r = await api(`/api/people/${spTargetId}/merge_all`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_ids: sourceIds }),
    });
    if (r.merged_count === 0) {
      // Nothing was actually merged (e.g. the sources were already merged
      // away and only lingered in a stale cache). Tell the user and refresh
      // the candidate list so the ghosts disappear instead of re-rendering.
      toast("Nothing to merge — those people were already merged.");
      await loadSimilarPeople();
      return;
    }
    closeSimilarPeople();
    toast(`Merged ${r.merged_count} people into "${$("#sptargetname").textContent}". Auto-tagged ${r.assigned_similar || 0} faces.`, _undoAction(r.undo_id));
    refreshAfterBatchMerge(spTargetId, sourceIds, r);
  } catch (e) {
    toast("Error: " + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

function refreshAfterBatchMerge(targetId, sourceIds, r) {
  const grid = document.querySelector(".people-grid");
  if (!grid) { loadPeople(); return; }
  for (const sid of sourceIds) {
    const src = grid.querySelector(`.person[data-id="${sid}"]`);
    if (src) src.remove();
  }
  const tgt = grid.querySelector(`.person[data-id="${targetId}"]`);
  if (tgt && r.photo_count != null) {
    tgt.querySelector(".meta").textContent = `${r.photo_count} photos · ${r.face_count} faces`;
  }
  loadSuggestedMerges();
}

$("#simpeople").addEventListener("click", (e) => { if (e.target.id === "simpeople") closeSimilarPeople(); });
$("#spclose").addEventListener("click", closeSimilarPeople);
$("#simthreshold").addEventListener("change", loadSimilarPeople);
$("#simthreshold").addEventListener("input", (e) => {
  const v = parseInt(e.target.value, 10);
  if (!isNaN(v)) e.target.value = Math.max(0, Math.min(99, v));
});
$("#spautosel").addEventListener("change", () => {
  localStorage.setItem("sp_autosel", $("#spautosel").value);
  renderSimilarPeople();
});
$("#spautosel").addEventListener("input", (e) => {
  const v = parseInt(e.target.value, 10);
  if (!isNaN(v)) e.target.value = Math.max(0, Math.min(99, v));
});
$("#spchecknone").addEventListener("click", () => {
  const all = $("#simpeoplelist").querySelectorAll(".spitem input[type=checkbox]");
  const anyChecked = Array.from(all).some((cb) => cb.checked);
  all.forEach((cb) => { cb.checked = !anyChecked; });
  $("#spchecknone").textContent = anyChecked ? "Check all" : "Check none";
});
$("#spmerge").addEventListener("click", mergeSelectedSimilar);

let smPeople = [];
let smTotal = 0;
let smOffset = 0;

async function loadSuggestedMerges() {
  const box = $("#dups");
  if (!box) return;
  if (!box.classList.contains("open")) { box.dataset.dirty = "1"; return; }
  const rows = $("#smrows");
  const count = $("#dupcount");
  const thr = dupThresholdValue();
  localStorage.setItem("dup_threshold", String(thr));
  rows.innerHTML = '<span class="smhint">Loading suggested merges…</span>';
  try {
    const dd = await api(`/api/people/suggested-merges?threshold=${(thr / 100).toFixed(2)}&limit=50&offset=0`);
    box.dataset.loaded = "1";
    delete box.dataset.dirty;
    smPeople = dd.people || [];
    smTotal = dd.total || 0;
    smOffset = smPeople.length;
    const n = smTotal;
    if (count) { count.style.display = n ? "" : "none"; count.textContent = n; }
    renderSuggestedMerges();
  } catch (e) {
    box.dataset.loaded = "1";
    delete box.dataset.dirty;
    if (count) count.style.display = "none";
    rows.innerHTML = '<span class="smhint">Unavailable.</span>';
  }
}

function renderSuggestedMerges() {
  const rows = $("#smrows");
  if (!smPeople.length) {
    rows.innerHTML = '<span class="smhint">No suggested merges at or above this similarity.</span>';
    $("#smmoreslot").innerHTML = "";
    return;
  }
  rows.innerHTML = smPeople.map((p) => `
    <div class="smrow" data-id="${p.person_id}">
      ${p.cover_url ? `<img loading="lazy" decoding="async" src="${p.cover_url}" alt="">` : '<div style="width:42px;height:42px;border-radius:8px;background:var(--panel2);flex:none"></div>'}
      <div class="smname">${esc(p.name || "Unknown person")}</div>
      <div class="smmeta">${p.candidate_count} look-alikes · ${p.photo_count} photos</div>
      <span class="smbadge">${Math.round(p.top_scores[0] * 100)}%</span>
      <button class="small smreview" data-id="${p.person_id}">Review</button>
    </div>`).join("");
  rows.querySelectorAll(".smreview").forEach((b) => b.addEventListener("click", () => openSimilarPeople(+b.dataset.id)));
  const more = $("#smmoreslot");
  if (smOffset < smTotal) {
    more.innerHTML = `<button class="smmore" id="smmore">Show more ${Math.min(50, smTotal - smOffset)} of ${smTotal.toLocaleString()}</button>`;
    $("#smmore").addEventListener("click", smShowMore);
  } else {
    more.innerHTML = "";
  }
}

async function smShowMore() {
  const thr = dupThresholdValue();
  const btn = $("#smmore");
  btn.disabled = true;
  btn.textContent = "Loading…";
  try {
    const data = await api(`/api/people/suggested-merges?threshold=${(thr / 100).toFixed(2)}&limit=50&offset=${smOffset}`);
    const more = data.people || [];
    smPeople = smPeople.concat(more);
    smTotal = data.total || smTotal;
    smOffset = smPeople.length;
    renderSuggestedMerges();
  } catch (e) {
    toast("Error loading more: " + e.message);
    btn.disabled = false;
    btn.textContent = "Show more";
  }
}

function dupThresholdValue() {
  const el = $("#dupthreshold");
  return Math.max(0, Math.min(99, parseInt(el.value || "40", 10) || 40));
}

function showPlacePhotos(place) {
  state.view = "photos";
  state.photoSource = { type: "place", name: place };
  document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
  document.querySelector('nav a[data-view="photos"]').classList.add("active");
  state.q = "";
  $("#q").value = "";
  $("#mapwrap").style.display = "none";
  loadPhotos();
}

async function showPersonMap(pid) {
  state.view = "photos";
  state.photoSource = { type: "person", id: pid };
  document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
  document.querySelector('nav a[data-view="photos"]').classList.add("active");
  state.q = "";
  $("#q").value = "";
  hideDateRail();
  $("#memorieswrap").style.display = "none";
  showLoader("Loading map…");
  try {
    await initMap();
    const data = await api(`/api/people/${pid}/map?limit=1000`);
    markerGroup.clearLayers();
    if (!data.markers.length) {
      $("#mapwrap").style.display = "none";
      $("#view").innerHTML = '<div class="empty">No geotagged photos of this person yet.</div>';
      return;
    }
    $("#mapwrap").style.display = "";
    setTimeout(() => map.invalidateSize(), 50);
    for (const m of data.markers) {
      const img = m.thumb_url ? `<img loading="lazy" src="${m.thumb_url}" alt="">` : "";
      const pop = L.popup().setContent(
        `${img}<div class="pcity">${esc(m.city)}</div><div class="pcount">${m.count} photos</div>`
      );
      const marker = L.marker([m.lat, m.lng]).bindPopup(pop);
      markerGroup.addLayer(marker);
    }
    const group = L.featureGroup(markerGroup.getLayers());
    map.fitBounds(group.getBounds().pad(0.2));
    $("#view").innerHTML = "";
  } catch (e) {
    toast("Error: " + e.message);
  } finally {
    hideLoader();
  }
}

let _leafletLoading = null;
function loadLeaflet() {
  if (window.L && window.L.markerClusterGroup) return Promise.resolve();
  if (_leafletLoading) return _leafletLoading;
  const addCss = (href) => {
    const l = document.createElement("link");
    l.rel = "stylesheet";
    l.href = href;
    document.head.appendChild(l);
  };
  const addScript = (src) => new Promise((resolve, reject) => {
    const sc = document.createElement("script");
    sc.src = src;
    sc.onload = resolve;
    sc.onerror = () => reject(new Error("could not load " + src));
    document.head.appendChild(sc);
  });
  ["vendor/leaflet/leaflet.css", "vendor/markercluster/MarkerCluster.css",
   "vendor/markercluster/MarkerCluster.Default.css"].forEach(addCss);
  _leafletLoading = addScript("vendor/leaflet/leaflet.js")
    .then(() => addScript("vendor/markercluster/leaflet.markercluster.js"))
    .catch((e) => { _leafletLoading = null; throw e; });
  return _leafletLoading;
}

async function initMap() {
  await loadLeaflet();
  if (map) return;
  map = L.map("map", { worldCopyJump: true }).setView([46.2, 2.2], 5);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);
  markerGroup = L.markerClusterGroup();
  map.addLayer(markerGroup);
}

async function loadPlaces(q = null) {
  const data = await api(`/api/places?limit=500${q ? `&q=${encodeURIComponent(q)}` : ""}`);
  const el = $("#view");
  if (!data.places.length) {
    $("#mapwrap").style.display = "none";
    el.innerHTML = '<div class="empty">No places yet — GPS enrichment is still running or no photos have GPS.</div>';
    return;
  }
  $("#counts").textContent = q ? `${data.places.length} of ${data.total} matching` : `${data.places.length} places`;
  await initMap();
  $("#mapwrap").style.display = "";
  setTimeout(() => map.invalidateSize(), 50);
  markerGroup.clearLayers();
  const mdata = await api(`/api/map?limit=1000${q ? `&q=${encodeURIComponent(q)}` : ""}`);
  for (const m of mdata.markers) {
    const img = m.thumb_url ? `<img loading="lazy" src="${m.thumb_url}" alt="">` : "";
    const pop = L.popup().setContent(
      `${img}<div class="pcity">${esc(m.city)}</div><div class="pcount">${m.count} photos</div>` +
      `<button class="small" data-place="${esc(m.place)}">View photos</button>`
    );
    const marker = L.marker([m.lat, m.lng]).bindPopup(pop);
    marker.on("popupopen", () => {
      pop.getElement().querySelector("button[data-place]").addEventListener("click", () => {
        showPlacePhotos(m.place);
      });
    });
    markerGroup.addLayer(marker);
  }
  el.innerHTML = `<div class="places-grid">${data.places.map((p) => `
    <div class="placecard" data-place="${esc(p.place)}">
      <span class="city">${esc(p.city)}</span>
      <span class="count">${p.count} photos</span>
    </div>`).join("")}</div>`;
  el.querySelectorAll(".placecard").forEach((item) => item.addEventListener("click", async () => {
    showPlacePhotos(item.dataset.place);
  }));
}

async function loadUnassigned() {
  const data = await api("/api/faces/unassigned?limit=200");
  const el = $("#view");
  if (!data.faces.length) {
    el.innerHTML = '<div class="empty">No unassigned faces — great job!</div>';
    return;
  }
  $("#counts").textContent = `${data.faces.length} unassigned faces`;
  el.innerHTML = `<div class="facegrid">${data.faces.map((f) => `
    <div class="faceitem" data-id="${f.id}">
      <img loading="lazy" src="${f.crop_url}" alt="">
    </div>`).join("")}</div>`;
  el.querySelectorAll(".faceitem").forEach((item) => item.addEventListener("click", (e) => {
    e.stopPropagation();
    openFacePopover({ id: +item.dataset.id, person_id: null, person_name: null }, e.clientX, e.clientY);
  }));
}

document.querySelectorAll("nav a").forEach((a) => {
  a.addEventListener("click", async (e) => {
    e.preventDefault();
    // A view change always lands on the view itself, never under a photo
    // that was left open on top of the previous one.
    $("#detail").classList.remove("open");
    closePopover();
    document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
    a.classList.add("active");
    state.view = a.dataset.view;
    _resetFilters();
    // The count line belongs to the view: never carry "7 places" into
    // Albums or People. Views without their own count show library totals.
    $("#counts").textContent = "";
    if (["photos", "favorites", "archive", "people"].includes(state.view)) refresh();
    $("#q").value = "";
    state.q = "";
    peopleQ = "";
    $("#q").placeholder = searchPlaceholder();
    $("#memorieswrap").style.display = "none";
    $("#searchopts").hidden = true;
    if (state.view === "people") {
      hideDateRail(); $("#mapwrap").style.display = "none";
      loadPeople();
    }
    else if (state.view === "unassigned") {
      hideDateRail(); $("#mapwrap").style.display = "none";
      loadUnassigned();
    }
    else if (state.view === "places") {
      hideDateRail(); loadPlaces();
    }
    else if (state.view === "albums") {
      state.photoSource = { type: "all" };
      hideDateRail(); $("#mapwrap").style.display = "none";
      loadAlbums();
    }
    else if (state.view === "favorites" || state.view === "archive") {
      state.photoSource = { type: state.view };
      hideDateRail(); $("#mapwrap").style.display = "none";
      loadPhotos();
    }
    else if (state.view === "tags") {
      hideDateRail(); $("#mapwrap").style.display = "none";
      loadTagsIndex();
    }
    else if (state.view === "duplicates") {
      hideDateRail(); $("#mapwrap").style.display = "none"; $("#memorieswrap").style.display = "none";
      loadPhotoDuplicates();
    }
    else {
      $("#mapwrap").style.display = "none";
      state.photoSource = { type: "all" };
      state.beforeTs = null;
      loadPhotos();
      loadAnchors();
    }
  });
});

function searchPlaceholder() {
  if (state.view === "people") return "Search people by name…";
  if (state.view === "albums") return "Search albums by name…";
  if (state.view === "places") return "Search places by name…";
  return 'Search: "dog", "car", "Lille", "beach"...';
}

async function runSearch() {
  const prevQ = state.q;
  state.q = $("#q").value.trim();
  if (state.q !== prevQ) state.searchIgnore = [];
  if (!state.q) {
    if (state.view === "people") return loadPeople("");
    if (state.view === "albums") return loadAlbums("");
    if (state.view === "places") return loadPlaces("");
    state.photoSource = _filtersActive() ? { type: "filter" } : { type: "all" };
    state.beforeTs = null;
    setViewTitle();
    return loadPhotos();
  }
  if (state.view === "people") return loadPeople(state.q);
  if (state.view === "albums") return loadAlbums(state.q);
  if (state.view === "places") return loadPlaces(state.q);
  if (state.view !== "photos") {
    document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
    document.querySelector('nav a[data-view="photos"]').classList.add("active");
    state.view = "photos";
  }
  state.photoSource = { type: "all" };
  $("#mapwrap").style.display = "none";
  hideDateRail();
  setViewTitle();
  await loadPhotos();
}
$("#btn-search").addEventListener("click", runSearch);
$("#q").addEventListener("keydown", (e) => { if (e.key === "Enter") runSearch(); });

let searchDebounce = null;
$("#q").addEventListener("input", () => {
  clearTimeout(searchDebounce);
  searchDebounce = setTimeout(runSearch, 250);
});

// --- search by example (face) modal ----------------------------------------

let faceFile = null;
let facePreviewUrl = null;

function openFaceModal() {
  faceFile = null;
  $("#facemodal").classList.add("open");
  resetFaceDropzone();
}
function closeFaceModal() {
  $("#facemodal").classList.remove("open");
  if (facePreviewUrl) { URL.revokeObjectURL(facePreviewUrl); facePreviewUrl = null; }
  faceFile = null;
}
function resetFaceDropzone() {
  const dz = $("#facedropzone");
  dz.classList.remove("has-file");
  dz.innerHTML = `<div class="fzpick">Click to choose a photo</div><div class="fzhint">or drop an image here</div>`;
  $("#facesubmit").disabled = true;
}
function setFaceFile(f) {
  if (!f || !f.type || !f.type.startsWith("image/")) {
    toast("Please choose an image file."); return;
  }
  if (facePreviewUrl) URL.revokeObjectURL(facePreviewUrl);
  faceFile = f;
  facePreviewUrl = URL.createObjectURL(f);
  const dz = $("#facedropzone");
  dz.classList.add("has-file");
  dz.innerHTML = `<img alt="" src="${facePreviewUrl}"><button class="secondary fzclear" type="button">Choose a different photo</button>`;
  $("#facesubmit").disabled = false;
  dz.querySelector(".fzclear").addEventListener("click", (ev) => {
    ev.stopPropagation(); resetFaceDropzone(); faceFile = null;
  });
}

$("#btn-face").addEventListener("click", openFaceModal);
$("#faceclose").addEventListener("click", closeFaceModal);
$("#facemodal").addEventListener("click", (e) => { if (e.target.id === "facemodal") closeFaceModal(); });
$("#facedropzone").addEventListener("click", () => $("#facefileinput").click());
$("#facedropzone").addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("#facefileinput").click(); }
});
$("#facedropzone").addEventListener("dragover", (e) => { e.preventDefault(); $("#facedropzone").classList.add("dragover"); });
$("#facedropzone").addEventListener("dragleave", () => $("#facedropzone").classList.remove("dragover"));
$("#facedropzone").addEventListener("drop", (e) => {
  e.preventDefault(); $("#facedropzone").classList.remove("dragover");
  const f = e.dataTransfer?.files?.[0];
  if (f) setFaceFile(f);
});
const faceFileEl = document.createElement("input");
faceFileEl.type = "file";
faceFileEl.id = "facefileinput";
faceFileEl.accept = "image/*";
faceFileEl.style.display = "none";
faceFileEl.addEventListener("change", () => {
  const f = faceFileEl.files[0];
  if (f) setFaceFile(f);
  faceFileEl.value = "";
});
document.body.appendChild(faceFileEl);

$("#facesubmit").addEventListener("click", async () => {
  if (!faceFile) { toast("Pick a photo first."); return; }
  showLoader("Searching by face…");
  closeFaceModal();
  try {
    const fd = new FormData();
    fd.append("file", faceFile);
    // Through api() so the bearer token rides along: a bare fetch() got a
    // 401 outside demo mode and the UI blamed the photo ("no face found").
    let data;
    try {
      data = await api("/api/search/face", { method: "POST", body: fd });
    } catch (err) {
      toast("Search failed: " + (err.message || "No face found in that image."));
      return;
    }
    state.q = "";
    $("#q").value = "";
    state.photoSource = { type: "all" };
    state.view = "photos";
    document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
    document.querySelector('nav a[data-view="photos"]').classList.add("active");
    $("#mapwrap").style.display = "none";
    hideDateRail();
    $("#memorieswrap").style.display = "none";
    renderPhotos(data.results || [], false);
    state.photos = data.results || [];
    photoOffset = (data.results || []).length;
    photoDone = true;
    const sentinel = $("#sentinel"); if (sentinel) sentinel.remove();
    $("#counts").textContent = `${(data.results || []).length} matches by face`;
  } catch (err) {
    toast("Search failed: " + err.message);
  } finally {
    hideLoader();
  }
});

// --- bottom status bar + details overlay ----------------------------------

let lastStatus = null;
function fmtBytes(n) {
  if (n == null) return "—";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i === 0 ? 0 : 1)} ${u[i]}`;
}
function fmtRelative(ts) {
  if (!ts) return "never";
  const delta = Math.max(0, Date.now() / 1000 - ts);
  if (delta < 60) return `${Math.floor(delta)}s ago`;
  if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
  if (delta < 86400) return `${Math.floor(delta / 3600)}h ago`;
  return `${Math.floor(delta / 86400)}d ago`;
}
function fmtAbs(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString();
}
function pill(ok) { return `<span class="pill${ok ? " ok" : " bad"}">${ok ? "yes" : "no"}</span>`; }
function fmtAge(sec) {
  if (sec == null || sec < 0) return "never";
  if (sec < 60) return `${Math.floor(sec)}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h`;
  return `${Math.floor(sec / 86400)}d`;
}

function renderStatusBar(s) {
  const br = s.bridge || {};
  const dot = $("#sb-dot");
  const txt = $("#sb-bridge-text");
  if (br.loggedIn) { dot.className = "dot ok"; txt.textContent = "Proton: connected"; }
  else if (br.reachable) { dot.className = "dot bad"; txt.textContent = "bridge: not logged in"; }
  else { dot.className = "dot bad"; txt.textContent = "bridge: unreachable"; }

  const st = s.stats || {};
  const p = st.photos || {};
  const pendingTxt = p.pending ? ` · ${p.pending} pending` : "";
  $("#sb-progress-text").textContent =
    `${p.done || 0}/${p.active_total || p.total || 0} photos indexed${pendingTxt}`;

  $("#sb-counts-text").textContent =
    `${st.faces || 0} faces · ${st.people || 0} people`;

  const idx = s.indexer || {};
  $("#sb-sync").textContent = "sync: " + fmtRelative(idx.last_sync);
  if (idx.last_sync_error) $("#sb-sync").title = idx.last_sync_error;
}

function renderStatusModal(s) {
  const br = s.bridge || {};
  const p = (s.stats || {}).photos || {};
  const idx = s.indexer || {};
  const d = s.disk || {};
  const c = s.config || {};
  const threads = idx.threads || {};
  const threadRows = Object.keys(threads).length
    ? Object.entries(threads).map(([n, alive]) => `<tr><td class="k">${esc(n)}</td><td class="v">${pill(!!alive)}</td></tr>`).join("")
    : idx.remote
      ? `<tr><td class="k">—</td><td class="v">indexer runs in its own container</td></tr>`
      : `<tr><td class="k">—</td><td class="v">no threads registered (start() may not have run yet)</td></tr>`;
  $("#statusmodalbody").innerHTML = `
    <h4>Bridge</h4>
    <table>
      <tr><td class="k">Reachable</td><td class="v">${pill(!!br.reachable)}</td></tr>
      <tr><td class="k">Proton session</td><td class="v">${br.loggedIn ? "logged in" : "not logged in"}</td></tr>
    </table>
    <h4>Indexing</h4>
    <table>
      <tr><td class="k">Photos indexed</td><td class="v">${p.done || 0} / ${p.active_total || p.total || 0}${p.orphan ? ` <span title="Photos marked 'deleted' — kept as historical record">(+${p.orphan} orphan)</span>` : ""}</td></tr>
      <tr><td class="k">Displayable</td><td class="v">${p.done_with_thumb || 0}</td></tr>
      <tr><td class="k">Without preview (videos)</td><td class="v">${p.done_without_thumb_videos || 0}</td></tr>
      ${p.done_without_thumb_other ? `<tr><td class="k">Without preview (other)</td><td class="v">${p.done_without_thumb_other}</td></tr>` : ""}
      <tr><td class="k">Stuck in full-res (videos)</td><td class="v">${p.stuck_fullres || 0}</td></tr>
      <tr><td class="k">Pending</td><td class="v">${p.pending || 0}</td></tr>
      <tr><td class="k">By status</td><td class="v">${esc(JSON.stringify(p.by_status || {}))}</td></tr>
      <tr><td class="k">Faces</td><td class="v">${(s.stats || {}).faces || 0}</td></tr>
      <tr><td class="k">CLIP embeddings</td><td class="v">${(s.stats || {}).clips || 0}</td></tr>
      <tr><td class="k">People</td><td class="v">${(s.stats || {}).people || 0}</td></tr>
    </table>
    <h4>Background jobs</h4>
    <table>
      <tr><td class="k">Indexer started</td><td class="v">${fmtAbs(idx.started_at)}</td></tr>
      <tr><td class="k">Last sync</td><td class="v">${fmtAbs(idx.last_sync)} <span style="color:var(--muted)">(${fmtRelative(idx.last_sync)})</span></td></tr>
      <tr><td class="k">Last sync error</td><td class="v">${esc(idx.last_sync_error || "—")}</td></tr>
      <tr><td class="k">Last cluster</td><td class="v">${fmtAbs(idx.last_cluster)} <span style="color:var(--muted)">(${fmtRelative(idx.last_cluster)})</span></td></tr>
      <tr><td class="k">Last GPS enrichment</td><td class="v">${fmtAbs(idx.last_gps)} <span style="color:var(--muted)">(${fmtRelative(idx.last_gps)})</span></td></tr>
      <tr><td class="k">Pending queue</td><td class="v">live: ${idx.pending_in_queue || 0} <span style="color:var(--muted)">· db: ${idx.pending_db ?? p.pending ?? 0}</span></td></tr>
      ${threadRows}
      ${idx.proxy_ok === false ? `<tr><td class="k">Indexer status proxy</td><td class="v"><span style="color:var(--bad)">unreachable</span> <span style="color:var(--muted)">(${esc(idx.proxy_error || "error")} — indexer container may be down or not listening on the compose network)</span></td></tr>` : ""}
    </table>
    <h4>Storage</h4>
    <table>
      <tr><td class="k">Thumbnails</td><td class="v">${fmtBytes(d.thumb_dir_bytes || 0)}</td></tr>
      <tr><td class="k">SQLite index</td><td class="v">${fmtBytes(d.db_bytes || 0)}</td></tr>
    </table>
    <h4>Config</h4>
    <table>
      <tr><td class="k">sync_interval</td><td class="v">${c.sync_interval || 0}s</td></tr>
      <tr><td class="k">cluster_interval</td><td class="v">${c.cluster_interval || 0}s</td></tr>
      <tr><td class="k">gps_interval</td><td class="v">${c.gps_interval || 0}s</td></tr>
      <tr><td class="k">workers</td><td class="v">${c.workers || 0}</td></tr>
      <tr><td class="k">face_sim_threshold</td><td class="v">${c.face_sim_threshold}</td></tr>
      <tr><td class="k">min_cluster_size</td><td class="v">${c.min_cluster_size}</td></tr>
      <tr><td class="k">photos_dir</td><td class="v">${esc(c.photos_dir || "—")}</td></tr>
    </table>
    <h4>Snapshot</h4>
    <table>
      <tr><td class="k">Fetched at</td><td class="v">${fmtAbs(s.now)}</td></tr>
    </table>
    ${render2FASection()}`;
  wire2FAHandlers();
}

// --- 2FA self-service ------------------------------------------------------

let _2faSetup = null;      // { secret, otpauth_uri } while enrollment is in progress
let _2faDisableOpen = false;

function render2FASection() {
  const enabled = !!(_me && _me.totp_enabled);
  let body;
  if (_2faSetup) {
    const qr = qrcode(0, "M");
    qr.addData(_2faSetup.otpauth_uri);
    qr.make();
    body = `
      <div class="sec2fa">
        <div class="hint">Scan this QR code with your authenticator app (e.g. Google Authenticator, 1Password, Ente Auth).</div>
        <div class="adminactions">
          <div class="qr">${qr.createSvgTag({ cellSize: 4, margin: 0, scalable: true })}</div>
        </div>
        <div class="hint">Or enter this secret manually:</div>
        <div class="secret">${esc(_2faSetup.secret)}</div>
        <label>
          <span>Confirm with a 6-digit code</span>
          <input type="text" id="sec2fa-confirm-code" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="123456">
        </label>
        <div class="adminactions">
          <button class="small" id="sec2fa-confirm">Activate 2FA</button>
          <button class="small secondary" id="sec2fa-cancel">Cancel</button>
        </div>
      </div>`;
  } else if (enabled) {
    body = `
      <div class="sec2fa">
        <div class="hint">Two-factor authentication is <b>on</b> for your account. A 6-digit code is required at every login.</div>
        <div class="adminactions">
          ${_2faDisableOpen
            ? `<label>
                <span>Confirm with a 6-digit code</span>
                <input type="text" id="sec2fa-disable-code" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="123456">
              </label>
              <button class="small" id="sec2fa-disable-confirm">Disable 2FA</button>
              <button class="small secondary" id="sec2fa-disable-cancel">Cancel</button>`
            : `<button class="small secondary" id="sec2fa-disable-start">Disable 2FA</button>`}
        </div>
      </div>`;
  } else {
    body = `
      <div class="sec2fa">
        <div class="hint">Two-factor authentication is <b>off</b>. Enable it to require a 6-digit code from an authenticator app at every login.</div>
        <div class="adminactions">
          <input type="password" id="sec2fa-enable-pw" autocomplete="current-password" placeholder="Current password" aria-label="Current password">
          <button class="small" id="sec2fa-enable">Enable 2FA</button>
        </div>
      </div>`;
  }
  return `
    <h4>Security</h4>
    ${body}`;
}

function wire2FAHandlers() {
  const enableBtn = $("#sec2fa-enable");
  if (enableBtn) enableBtn.addEventListener("click", async () => {
    const password = $("#sec2fa-enable-pw").value;
    if (!password) { toast("Enter your current password"); return; }
    enableBtn.disabled = true;
    try {
      _2faSetup = await api("/api/auth/2fa/setup", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ password }) });
      renderStatusModal(lastStatus);
    } catch (e) { toast("Setup failed: " + (e.message || e)); }
    finally { enableBtn.disabled = false; }
  });

  const cancelBtn = $("#sec2fa-cancel");
  if (cancelBtn) cancelBtn.addEventListener("click", () => {
    _2faSetup = null;
    renderStatusModal(lastStatus);
  });

  const confirmBtn = $("#sec2fa-confirm");
  if (confirmBtn) confirmBtn.addEventListener("click", async () => {
    const code = $("#sec2fa-confirm-code").value.trim();
    if (!/^[0-9]{6}$/.test(code)) { toast("Enter your 6-digit code"); return; }
    confirmBtn.disabled = true;
    try {
      const r = await api("/api/auth/2fa/confirm", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ code }) });
      _2faSetup = null;
      if (_me) _me.totp_enabled = true;
      toast("2FA enabled");
      renderStatusModal(lastStatus);
    } catch (e) { toast("Confirmation failed: " + (e.message || e)); }
    finally { confirmBtn.disabled = false; }
  });

  const disableStartBtn = $("#sec2fa-disable-start");
  if (disableStartBtn) disableStartBtn.addEventListener("click", () => {
    _2faDisableOpen = true;
    renderStatusModal(lastStatus);
  });

  const disableCancelBtn = $("#sec2fa-disable-cancel");
  if (disableCancelBtn) disableCancelBtn.addEventListener("click", () => {
    _2faDisableOpen = false;
    renderStatusModal(lastStatus);
  });

  const disableConfirmBtn = $("#sec2fa-disable-confirm");
  if (disableConfirmBtn) disableConfirmBtn.addEventListener("click", async () => {
    const code = $("#sec2fa-disable-code").value.trim();
    if (!/^[0-9]{6}$/.test(code)) { toast("Enter your 6-digit code"); return; }
    disableConfirmBtn.disabled = true;
    try {
      const r = await api("/api/auth/2fa/disable", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ code }) });
      _2faDisableOpen = false;
      if (_me) _me.totp_enabled = false;
      toast("2FA disabled");
      renderStatusModal(lastStatus);
    } catch (e) { toast("Disable failed: " + (e.message || e)); }
    finally { disableConfirmBtn.disabled = false; }
  });
}

function openStatusModal() {
  $("#statusmodal").classList.add("open");
  if (lastStatus) {
    renderStatusModal(lastStatus);
  }
}
function closeStatusModal() { $("#statusmodal").classList.remove("open"); }
function toggleStatusModal() {
  if ($("#statusmodal").classList.contains("open")) closeStatusModal();
  else openStatusModal();
}

$("#statusclose").addEventListener("click", closeStatusModal);
$("#statusmodal").addEventListener("click", (e) => { if (e.target.id === "statusmodal") closeStatusModal(); });
for (const id of ["sb-bridge", "sb-progress", "sb-counts", "sb-hint"]) {
  const el = document.getElementById(id);
  if (el) el.addEventListener("click", () => openStatusModal());
}

// --- admin modal ------------------------------------------------------------

let adminOverview = null;
let adminChecks = null;
let adminBackups = [];
let adminSchedule = { enabled: false, hour: 3, minute: 0, keep: 7 };
let adminSync = { config: {} };
let adminUsers = [];
let adminBusy = false;
let adminEditId = null;

function openAdminModal() {
  $("#adminmodal").classList.add("open");
  renderAdminModal();
}
function closeAdminModal() { $("#adminmodal").classList.remove("open"); }
function toggleAdminModal() {
  if ($("#adminmodal").classList.contains("open")) closeAdminModal();
  else openAdminModal();
}

function pillFor(level, okLevels) {
  const ok = okLevels.includes(level);
  return `<span class="pill ${ok ? "ok" : "bad"}">${esc(level)}</span>`;
}

async function renderAdminModal() {
  const body = $("#adminmodalbody");
  body.innerHTML = `<div class="empty">Loading…</div>`;
  [adminOverview, adminBackups, adminSchedule, adminUsersWrap, adminSync] = await Promise.all([
    adminFetch("/api/admin/overview"),
    adminFetch("/api/admin/backups"),
    adminFetch("/api/admin/schedule"),
    adminFetch("/api/admin/users"),
    adminFetch("/api/admin/sync"),
  ]);
  adminUsers = (adminUsersWrap && adminUsersWrap.users) || [];
  body.innerHTML =
    renderAdminOverviewSection() +
    renderAdminChecksSection() +
    renderAdminBackupSection() +
    renderAdminScheduleSection() +
    renderAdminSyncSection() +
    renderAdminUsersSection();
  wireAdminHandlers();
}

function renderAdminOverviewSection() {
  const o = adminOverview || {};
  const s = o.server || {};
  const d = o.disk || {};
  const b = o.backup || {};
  return `
    <h4>Server</h4>
    <table>
      <tr><td class="k">Role</td><td class="v">${esc(_me ? _me.role : "—")}</td></tr>
      <tr><td class="k">Hostname</td><td class="v">${esc(s.hostname || "—")}</td></tr>
      <tr><td class="k">App version</td><td class="v">${esc(s.app_version || "—")}</td></tr>
      <tr><td class="k">Python</td><td class="v">${esc(s.python || "—")}</td></tr>
      <tr><td class="k">Uptime</td><td class="v">${esc(fmtDuration(s.uptime_sec || 0))}</td></tr>
      <tr><td class="k">Data dir</td><td class="v">${esc(d.path || "—")}</td></tr>
      <tr><td class="k">Data size</td><td class="v">${esc(fmtBytes(d.data_bytes || 0))}</td></tr>
      <tr><td class="k">Last backup</td><td class="v">${b.last_name ? `${esc(b.last_name)} · ${esc(fmtAbs(b.last_ts))}` : "<span class='pill bad'>none</span>"}</td></tr>
      <tr><td class="k">Backup count</td><td class="v">${(adminBackups || []).length} / keep ${(adminSchedule || {}).keep}</td></tr>
    </table>
    <h4>Maintenance</h4>
    <div class="admin-actions" style="display:flex;gap:8px;flex-wrap:wrap">
      <button class="secondary admin-prune-small" type="button" title="Drop anonymous clusters below MIN_CLUSTER_SIZE; their faces return to the unassigned queue">Prune small unnamed clusters…</button>
      <button class="secondary admin-compact-db" type="button" title="VACUUM the SQLite index to reclaim free pages (run while the indexer is idle)">Compact index…</button>
    </div>`;
}

function renderAdminChecksSection() {
  const items = adminChecks || null;
  const running = !items;
  let rows = "";
  let bridgeCacheRow = null;
  if (items) {
    for (const c of items.checks) {
      const klass = c.ok ? "ok" : "bad";
      // Cache row gets a button — the other checks are read-only.
      if (c.name === "Bridge cache") {
        bridgeCacheRow = { row: c, klass };
        continue;
      }
      rows += `<tr>
        <td class="k">${esc(c.name)}</td>
        <td class="v"><span class="pill ${klass}">${esc(c.status)}</span></td>
        <td class="v">${esc(c.detail || "")}</td>
      </tr>`;
    }
  }
  let bridgeBlock = "";
  if (bridgeCacheRow) {
    const c = bridgeCacheRow.row;
    bridgeBlock = `
    <tr>
      <td class="k">${esc(c.name)}</td>
      <td class="v"><span class="pill ${bridgeCacheRow.klass}">${esc(c.status)}</span></td>
      <td class="v">
        <div>${esc(c.detail || "")}</div>
        <div class="adminactions" style="margin-top:.4rem">
          <button class="small admin-clear-bridge-cache">Clear bridge cache</button>
          <span class="hint">Unlinks the SDK caches and restarts the bridge.</span>
        </div>
      </td>
    </tr>`;
  }
  return `
    <h4>Server checks</h4>
    <div class="adminactions">
      <button id="admin-run-checks" class="small">${running ? "Running…" : "Run checks now"}</button>
      <span class="hint">${items ? `last run ${fmtRelative(items.ts)}` : ""}</span>
    </div>
    ${items ? `<table class="admin-checks">${rows}${bridgeBlock}</table>` : `<div class="empty">Click "Run checks now" to evaluate.</div>`}`;
}

function renderAdminBackupSection() {
  const backupsDisabled = adminBackups === null;
  let rows = "";
  if (adminBackups === null) {
    rows = `<tr><td colspan="4" class="empty">Backups disabled in demo mode.</td></tr>`;
  } else if (adminBackups.length === 0) {
    rows = `<tr><td colspan="4" class="empty">No backups yet.</td></tr>`;
  } else {
    for (const b of adminBackups) {
      rows += `<tr>
        <td class="v bk-name">${esc(b.name)}</td>
        <td class="v bk-size">${esc(fmtBytes(b.size_bytes))}</td>
        <td class="v bk-date">${esc(fmtAbs(b.ts))}</td>
        <td class="v bk-act"><button class="small admin-del-backup" data-name="${esc(b.name)}">Delete</button></td>
      </tr>`;
    }
  }
  return `
    <h4>Backup</h4>
    <div class="adminactions">
      <button id="admin-trigger-backup" class="small" ${backupsDisabled ? "disabled title='Backups disabled in demo mode'" : ""}>Create backup now</button>
      <button id="admin-prune-backups" class="small secondary" ${backupsDisabled ? "disabled title='Backups disabled in demo mode'" : ""}>Prune to keep ${(adminSchedule || {}).keep}</button>
      <span class="hint">Backups are SQLite VACUUM snapshots in the data dir.</span>
    </div>
    <table class="admin-backups">${rows}</table>`;
}

function renderAdminScheduleSection() {
  const s = adminSchedule || {};
  return `
    <h4>Schedule</h4>
    <div class="chkrow"><label><input type="checkbox" id="admin-sched-enabled" ${s.enabled ? "checked" : ""}> Enable daily auto-backup</label></div>
    <div class="userform">
      <label>Hour (0-23) <input type="number" id="admin-sched-hour" min="0" max="23" value="${s.hour || 0}"></label>
      <label>Minute (0-59) <input type="number" id="admin-sched-minute" min="0" max="59" value="${s.minute || 0}"></label>
      <label>Keep <input type="number" id="admin-sched-keep" min="1" max="365" value="${s.keep || 7}"></label>
    </div>
    <div class="adminactions">
      <button id="admin-save-schedule" class="small">Save schedule</button>
    </div>`;
}

function renderAdminSyncSection() {
  const s = adminSync || {};
  const cfg = s.config || {};
  const lastSync = s.last_sync ? fmtAbs(s.last_sync) : "—";
  const lastFull = cfg.last_full_scan ? fmtAbs(cfg.last_full_scan) : "—";
  const lastErr = s.last_sync_error ? esc(s.last_sync_error) : "—";
  const tipInt = s.tip_interval || 300;
  return `
    <h4>Indexer sync</h4>
    <div class="chkrow"><label><input type="checkbox" id="admin-sync-enabled" ${cfg.enabled ? "checked" : ""}> Auto-scan enabled</label></div>
    <div class="userform">
      <label>Tip-check interval (s) <input type="number" id="admin-sync-tip-interval" min="1" value="${tipInt}"></label>
      <label>Tip size <input type="number" id="admin-sync-tip-size" min="1" value="${cfg.tip_size || 10}"></label>
      <label>Full scan interval (s, 0 = manual only) <input type="number" id="admin-sync-full-interval" min="0" value="${cfg.full_scan_interval || 0}"></label>
      <label>Deletion threshold (%) <input type="number" id="admin-sync-threshold" min="1" max="99" value="${Math.round((cfg.deletion_threshold || 0.1) * 100)}"></label>
    </div>
    <div class="adminactions">
      <button id="admin-sync-now" class="small">Sync now</button>
      <button id="admin-save-sync" class="small">Save sync settings</button>
    </div>
    <table>
      <tr><td class="k">Last sync</td><td class="v">${lastSync}</td></tr>
      <tr><td class="k">Last full scan</td><td class="v">${lastFull}</td></tr>
      <tr><td class="k">Last error</td><td class="v">${lastErr}</td></tr>
    </table>`;
}

function renderAdminUsersSection() {
  const usersDisabled = adminUsersWrap === null;
  let rows = "";
  for (const u of adminUsers) {
    const tfa = u.totp_enabled
      ? `<span class="pill ok">on</span> <button class="small admin-2fa-disable-user" data-id="${u.id}" data-name="${esc(u.username)}">Disable</button>`
      : `<span class="pill">off</span>`;
    const editing = adminEditId === u.id;
    rows += `<tr class="admin-user-row">
      <td class="v u-name">${esc(u.username)}</td>
      <td class="v u-display">${esc(u.display_name || "")}</td>
      <td class="v u-role">${pillFor(u.role, ["read", "write", "admin"])}</td>
      <td class="v u-2fa" data-label="2FA">${tfa}</td>
      <td class="v u-created" data-label="Created">${esc(fmtRelative(u.created_at))}</td>
      <td class="v u-actions">
        <button class="small admin-edit-user" data-id="${u.id}">${editing ? "Cancel" : "Edit"}</button>
        <button class="small admin-logout-user" data-id="${u.id}">Revoke</button>
        <button class="small secondary admin-del-user" data-id="${u.id}">Delete</button>
      </td>
    </tr>`;
    if (editing) {
      rows += `<tr class="admin-edit-row" data-id="${u.id}">
        <td colspan="6">
          <div class="userform">
            <span class="hint">Editing <b>${esc(u.username)}</b></span>
            <input type="text" id="admin-edit-display" placeholder="display name" value="${esc(u.display_name || "")}">
            <input type="password" id="admin-edit-password" placeholder="new password (blank = keep)" autocomplete="new-password">
            <select id="admin-edit-role">
              <option value="read" ${u.role === "read" ? "selected" : ""}>read</option>
              <option value="write" ${u.role === "write" ? "selected" : ""}>write</option>
              <option value="admin" ${u.role === "admin" ? "selected" : ""}>admin</option>
            </select>
            <button class="small" id="admin-save-user">Save</button>
            <button class="small secondary" id="admin-cancel-edit">Cancel</button>
          </div>
        </td>
      </tr>`;
    }
  }
  return `
    <h4>Users</h4>
    <div class="userform">
      <input type="text" id="admin-new-username" placeholder="username">
      <input type="text" id="admin-new-display" placeholder="display name (optional)">
      <input type="password" id="admin-new-password" placeholder="password" autocomplete="new-password">
      <select id="admin-new-role">
        <option value="read">read</option>
        <option value="write" selected>write</option>
        <option value="admin">admin</option>
      </select>
      <button class="small" id="admin-create-user" ${usersDisabled ? "disabled title='User management disabled in demo mode'" : ""}>Create</button>
    </div>
    <table class="admin-users">
      <thead>
        <tr>
          <th>Username</th>
          <th>Display name</th>
          <th>Role</th>
          <th>2FA</th>
          <th>Created</th>
          <th>Actions</th>
        </tr>
      </thead>
      <tbody>${usersDisabled ? `<tr><td colspan="6" class="empty">User management disabled in demo mode.</td></tr>` : (rows || `<tr><td colspan="6" class="empty">No users.</td></tr>`)}</tbody>
    </table>`;
}

function wireAdminHandlers() {
  const $ = (s, r = document) => r.querySelector(s);

  const pruneBtn = $(".admin-prune-small");
  if (pruneBtn) {
    pruneBtn.addEventListener("click", async () => {
      if (adminBusy) return;
      adminBusy = true;
      try {
        const dry = await api("/api/admin/people/prune-small", { method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify({ dry_run: true }) });
        if (!dry.candidate_count) { toast(`No anonymous clusters below ${dry.min_photos} photos.`); return; }
        if (!confirm(`Delete ${dry.candidate_count.toLocaleString()} anonymous clusters with fewer than ${dry.min_photos} photos?\n\nTheir faces go back to the unassigned queue and are regrouped by the next clustering run. Named people are not touched.`)) return;
        const r = await api("/api/admin/people/prune-small", { method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify({}) });
        toast(`Pruned ${r.deleted.toLocaleString()} clusters.`);
        peopleGridCache = null;
      } catch (e) { toast("Prune failed: " + (e.message || e)); }
      finally { adminBusy = false; }
    });
  }
  const compactBtn = $(".admin-compact-db");
  if (compactBtn) {
    compactBtn.addEventListener("click", async () => {
      if (adminBusy) return;
      if (!confirm("Compact the SQLite index now? This takes the write lock for the duration — run it while the indexer is idle.")) return;
      adminBusy = true;
      compactBtn.disabled = true;
      toast("Compacting index…");
      try {
        const r = await api("/api/admin/db/compact", { method: "POST" });
        toast(`Index compacted: ${fmtBytes(r.before_bytes)} → ${fmtBytes(r.after_bytes)}`);
      } catch (e) { toast("Compact failed: " + (e.message || e)); }
      finally { adminBusy = false; compactBtn.disabled = false; }
    });
  }

  $("#admin-run-checks").addEventListener("click", async () => {
    if (adminBusy) return;
    adminBusy = true;
    $("#admin-run-checks").textContent = "Running…";
    try {
      adminChecks = await api("/api/admin/checks", { method: "POST" });
      $("#adminmodalbody").innerHTML =
        renderAdminOverviewSection() +
        renderAdminChecksSection() +
        renderAdminBackupSection() +
        renderAdminScheduleSection() +
        renderAdminSyncSection() +
        renderAdminUsersSection();
      wireAdminHandlers();
    } catch (e) { toast("Checks failed: " + (e.message || e)); }
    finally { adminBusy = false; }
  });

  const clearBtn = $(".admin-clear-bridge-cache");
  if (clearBtn) {
    clearBtn.addEventListener("click", async () => {
      if (adminBusy) return;
      if (!confirm(
        "Clear the bridge SDK cache and restart the proton-bridge container?\n\n" +
        "Use this when the admin check shows Bridge cache = stale AND /full " +
        "downloads are hanging. The bridge will be unavailable for ~5-10 " +
        "seconds while compose restarts it."
      )) return;
      adminBusy = true;
      clearBtn.disabled = true;
      toast("Clearing bridge cache…");
      try {
        const r = await api("/api/admin/bridge/cache/clear", { method: "POST" });
        const failed = (r.failed || []).length;
        if (failed > 0) {
          toast(`Bridge cache cleared (${(r.removed || []).length} files); ${failed} failed to unlink — check bridge logs`);
        } else {
          toast(`Bridge cache cleared (${(r.removed || []).length} files); restarting…`);
        }
      } catch (e) {
        toast("Bridge cache clear failed: " + (e.message || e));
        adminBusy = false;
        clearBtn.disabled = false;
        return;
      }
      // Wait a moment for compose to respawn the bridge, then refresh
      // the checks panel — the bridge-cache row will go healthy and the
      // new mtimes will be visible.
      setTimeout(async () => {
        try {
          adminChecks = await api("/api/admin/checks", { method: "POST" });
        } catch { /* bridge may still be restarting — show stale row */ }
        $("#adminmodalbody").innerHTML =
          renderAdminOverviewSection() +
          renderAdminChecksSection() +
          renderAdminBackupSection() +
          renderAdminScheduleSection() +
          renderAdminUsersSection();
        wireAdminHandlers();
        adminBusy = false;
      }, 8000);
    });
  }

  $("#admin-trigger-backup").addEventListener("click", async () => {
    if (adminBusy) return;
    adminBusy = true;
    toast("Creating backup…");
    try {
      const r = await api("/api/admin/backup", { method: "POST" });
      toast(`Backup created: ${r.name}`);
      adminBackups = await api("/api/admin/backups");
      $("#adminmodalbody").innerHTML =
        renderAdminOverviewSection() +
        renderAdminChecksSection() +
        renderAdminBackupSection() +
        renderAdminScheduleSection() +
        renderAdminSyncSection() +
        renderAdminUsersSection();
      wireAdminHandlers();
    } catch (e) { toast("Backup failed: " + (e.message || e)); }
    finally { adminBusy = false; }
  });

  $("#admin-prune-backups").addEventListener("click", async () => {
    if (adminBusy) return;
    if (!confirm(`Keep only the ${adminSchedule.keep} most recent backups?`)) return;
    adminBusy = true;
    try {
      const r = await api("/api/admin/backups/prune", { method: "POST" });
      toast(`Pruned: ${r.removed} removed, ${r.kept} kept`);
      adminBackups = await api("/api/admin/backups");
      $("#adminmodalbody").innerHTML =
        renderAdminOverviewSection() +
        renderAdminChecksSection() +
        renderAdminBackupSection() +
        renderAdminScheduleSection() +
        renderAdminSyncSection() +
        renderAdminUsersSection();
      wireAdminHandlers();
    } catch (e) { toast("Prune failed: " + (e.message || e)); }
    finally { adminBusy = false; }
  });

  document.querySelectorAll(".admin-del-backup").forEach((b) =>
    b.addEventListener("click", async () => {
      if (!confirm(`Delete backup ${b.dataset.name}?`)) return;
      try {
        await api(`/api/admin/backups/${encodeURIComponent(b.dataset.name)}`, { method: "DELETE" });
        adminBackups = await api("/api/admin/backups");
        renderAdminModal();
      } catch (e) { toast("Delete failed: " + (e.message || e)); }
    })
  );

  $("#admin-save-schedule").addEventListener("click", async () => {
    const body = JSON.stringify({
      enabled: $("#admin-sched-enabled").checked,
      hour: parseInt($("#admin-sched-hour").value, 10),
      minute: parseInt($("#admin-sched-minute").value, 10),
      keep: parseInt($("#admin-sched-keep").value, 10),
    });
    try {
      adminSchedule = await api("/api/admin/schedule", { method: "PUT", headers: { "content-type": "application/json" }, body });
      toast("Schedule saved");
      renderAdminModal();
    } catch (e) { toast("Save failed: " + (e.message || e)); }
  });

  $("#admin-save-sync").addEventListener("click", async () => {
    const body = JSON.stringify({
      enabled: $("#admin-sync-enabled").checked,
      tip_size: parseInt($("#admin-sync-tip-size").value, 10),
      full_scan_interval: parseInt($("#admin-sync-full-interval").value, 10),
      deletion_threshold: parseInt($("#admin-sync-threshold").value, 10) / 100,
    });
    try {
      adminSync = await api("/api/admin/sync", { method: "PUT", headers: { "content-type": "application/json" }, body });
      toast("Sync settings saved");
      renderAdminModal();
    } catch (e) { toast("Save failed: " + (e.message || e)); }
  });

  $("#admin-sync-now").addEventListener("click", async () => {
    try {
      await api("/api/admin/sync/trigger", { method: "POST" });
      toast("Sync triggered");
    } catch (e) { toast("Trigger failed: " + (e.message || e)); }
  });

  $("#admin-create-user").addEventListener("click", async () => {
    const obj = {
      username: $("#admin-new-username").value.trim(),
      display_name: $("#admin-new-display").value.trim(),
      password: $("#admin-new-password").value,
      role: $("#admin-new-role").value,
    };
    if (!obj.username || !obj.password) { toast("Username and password are required"); return; }
    try {
      await api("/api/admin/users", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(obj) });
      toast(`User ${obj.username} created`);
      $("#admin-new-username").value = "";
      $("#admin-new-display").value = "";
      $("#admin-new-password").value = "";
      adminUsers = await api("/api/admin/users");
      renderAdminModal();
    } catch (e) { toast("Create failed: " + (e.message || e)); }
  });

  document.querySelectorAll(".admin-edit-user").forEach((b) =>
    b.addEventListener("click", async () => {
      const id = parseInt(b.dataset.id, 10);
      adminEditId = adminEditId === id ? null : id;
      await renderAdminModal();
      if (adminEditId !== null) {
        const row = document.querySelector(`.admin-edit-row[data-id="${id}"]`);
        if (row) row.scrollIntoView({ block: "nearest" });
      }
    })
  );

  const cancelEditBtn = $("#admin-cancel-edit");
  if (cancelEditBtn) cancelEditBtn.addEventListener("click", () => {
    adminEditId = null;
    renderAdminModal();
  });

  const saveUserBtn = $("#admin-save-user");
  if (saveUserBtn) saveUserBtn.addEventListener("click", async () => {
    const u = adminUsers.find((x) => x.id === adminEditId);
    if (!u) { toast("No user selected"); return; }
    const obj = {
      display_name: $("#admin-edit-display").value.trim(),
      role: $("#admin-edit-role").value,
    };
    const pw = $("#admin-edit-password").value;
    if (pw) obj.password = pw;
    try {
      await api(`/api/admin/users/${u.id}`, { method: "PATCH", headers: { "content-type": "application/json" }, body: JSON.stringify(obj) });
      toast(`User ${u.username} updated`);
      adminEditId = null;
      adminUsers = await api("/api/admin/users");
      renderAdminModal();
    } catch (e) { toast("Update failed: " + (e.message || e)); }
  });

  document.querySelectorAll(".admin-logout-user").forEach((b) =>
    b.addEventListener("click", async () => {
      try {
        await api(`/api/admin/users/${b.dataset.id}/logout`, { method: "POST" });
        toast("Tokens revoked");
      } catch (e) { toast("Revoke failed: " + (e.message || e)); }
    })
  );

  document.querySelectorAll(".admin-2fa-disable-user").forEach((b) =>
    b.addEventListener("click", async () => {
      const u = adminUsers.find((x) => x.id === parseInt(b.dataset.id, 10));
      if (!u || !u.totp_enabled) return;
      if (!confirm(
        `Force-disable 2FA for user ${u.username}?\n\n` +
        "Only do this as a recovery path (e.g. they lost their authenticator device). " +
        "They'll be able to log in with just their password and re-enroll."
      )) return;
      try {
        await api(`/api/admin/users/${b.dataset.id}/2fa/disable`, { method: "POST" });
        toast(`2FA disabled for ${u.username}`);
        adminUsers = await api("/api/admin/users");
        renderAdminModal();
      } catch (e) { toast("Disable failed: " + (e.message || e)); }
    })
  );

  document.querySelectorAll(".admin-del-user").forEach((b) =>
    b.addEventListener("click", async () => {
      const u = adminUsers.find((x) => x.id === parseInt(b.dataset.id, 10));
      if (!u) return;
      if (!confirm(`Delete user ${u.username}?`)) return;
      try {
        await api(`/api/admin/users/${b.dataset.id}`, { method: "DELETE" });
        toast(`User ${u.username} deleted`);
        adminUsers = await api("/api/admin/users");
        renderAdminModal();
      } catch (e) { toast("Delete failed: " + (e.message || e)); }
    })
  );
}

// --- User menu (bottom-left account chip) ----------------------------------

let _umView = "menu";        // "menu" | "password" | "2fa"
let _um2faSetup = null;      // { secret, otpauth_uri } while enrolling
let _um2faDisableOpen = false;

function positionUserMenu() {
  const chip = $("#userchip");
  const menu = $("#usermenu");
  const r = chip.getBoundingClientRect();
  menu.style.visibility = "hidden";
  menu.classList.add("open");
  const mh = menu.offsetHeight;
  const mw = menu.offsetWidth;
  // Vertical: open downward when there is room, otherwise upward; always keep it on screen.
  let top;
  const spaceBelow = window.innerHeight - r.bottom;
  if (spaceBelow < mh + 8 && r.top > mh + 8) top = r.top - mh - 6;
  else top = Math.max(8, Math.min(r.bottom + 6, window.innerHeight - mh - 8));
  // Horizontal: keep it inside the window, anchored to the chip edge.
  let left = Math.max(8, r.left);
  if (left + mw > window.innerWidth - 8) left = Math.max(8, window.innerWidth - mw - 8);
  menu.style.top = top + "px";
  menu.style.left = left + "px";
  menu.style.visibility = "";
}
function openUserMenu() {
  _umView = "menu";
  _um2faSetup = null;
  _um2faDisableOpen = false;
  renderUserMenu();
  positionUserMenu();
  $("#userchip").setAttribute("aria-expanded", "true");
}
function closeUserMenu() {
  const menu = $("#usermenu");
  if (menu) menu.classList.remove("open");
  const chip = $("#userchip");
  if (chip) chip.setAttribute("aria-expanded", "false");
}
function toggleUserMenu() {
  if ($("#usermenu").classList.contains("open")) closeUserMenu();
  else openUserMenu();
}

function renderUserMenu() {
  const menu = $("#usermenu");
  const enabled = !!(_me && _me.totp_enabled);
  let body;
  if (_umView === "password") {
    body = `
      <div class="um-head">Change password</div>
      <div class="um-form">
        <label><span>Current password</span>
          <input type="password" id="um-pw-current" autocomplete="current-password">
        </label>
        <label><span>New password</span>
          <input type="password" id="um-pw-new" autocomplete="new-password" minlength="8">
        </label>
        <div class="um-actions">
          <button class="small" id="um-pw-save">Save</button>
          <button class="small secondary" id="um-back">Back</button>
        </div>
      </div>`;
  } else if (_umView === "2fa") {
    if (_um2faSetup) {
      const qr = qrcode(0, "M");
      qr.addData(_um2faSetup.otpauth_uri);
      qr.make();
      body = `
        <div class="um-head">Enable 2FA</div>
        <div class="sec2fa">
          <div class="hint">Scan this QR with your authenticator app.</div>
          <div class="adminactions"><div class="qr">${qr.createSvgTag({ cellSize: 4, margin: 0, scalable: true })}</div></div>
          <div class="hint">Or enter this secret manually:</div>
          <div class="secret">${esc(_um2faSetup.secret)}</div>
          <label><span>Confirm with a 6-digit code</span>
            <input type="text" id="um-2fa-code" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="123456">
          </label>
          <div class="um-actions">
            <button class="small" id="um-2fa-confirm">Activate 2FA</button>
            <button class="small secondary" id="um-back">Cancel</button>
          </div>
        </div>`;
    } else if (enabled) {
      body = `
        <div class="um-head">Two-factor authentication</div>
        <div class="sec2fa">
          <div class="hint">2FA is <b>on</b> for your account. A 6-digit code is required at every login.</div>
          ${_um2faDisableOpen
            ? `<label><span>Confirm with a 6-digit code</span>
                <input type="text" id="um-2fa-code" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="123456">
              </label>
              <div class="um-actions">
                <button class="small" id="um-2fa-disable-confirm">Disable 2FA</button>
                <button class="small secondary" id="um-2fa-disable-cancel">Cancel</button>
              </div>`
            : `<div class="um-actions">
                <button class="small secondary" id="um-2fa-disable-start">Disable 2FA</button>
                <button class="small secondary" id="um-back">Back</button>
              </div>`}
        </div>`;
    } else {
      body = `
        <div class="um-head">Two-factor authentication</div>
        <div class="sec2fa">
          <div class="hint">2FA is <b>off</b>. Enable it to require a 6-digit code from an authenticator app at every login.</div>
          <div class="um-actions">
            <input type="password" id="um-2fa-enable-pw" autocomplete="current-password" placeholder="Current password" aria-label="Current password">
            <button class="small" id="um-2fa-enable">Enable 2FA</button>
            <button class="small secondary" id="um-back">Back</button>
          </div>
        </div>`;
    }
  } else {
    body = `
      <div class="um-head">${esc(_me ? (_me.display_name || _me.username) : "")} · ${esc(_me ? _me.role : "")}</div>
      <button class="um-item" id="um-password" role="menuitem">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
        Change password
      </button>
      <button class="um-item" id="um-2fa" role="menuitem">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/><circle cx="12" cy="16" r="1.4"/></svg>
        ${enabled ? "Disable 2FA" : "Enable 2FA"}
      </button>
      <button class="um-item" id="um-lang" role="menuitem" data-noi18n>
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>
        ${window.pfI18n && window.pfI18n.lang === "fr" ? "English" : "Français"}
      </button>
      <div class="um-sep"></div>
      <button class="um-item danger" id="um-signout" role="menuitem">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5"/><path d="M21 12H9"/></svg>
        Sign out
      </button>`;
  }
  menu.innerHTML = body;
  wireUserMenuHandlers();
  if (menu.classList.contains("open")) positionUserMenu();
}

function wireUserMenuHandlers() {
  const back = $("#um-back");
  if (back) back.addEventListener("click", () => { _umView = "menu"; renderUserMenu(); });

  const pwBtn = $("#um-password");
  if (pwBtn) pwBtn.addEventListener("click", () => { _umView = "password"; renderUserMenu(); });

  const tfaBtn = $("#um-2fa");
  if (tfaBtn) tfaBtn.addEventListener("click", () => { _umView = "2fa"; renderUserMenu(); });

  const langBtn = $("#um-lang");
  if (langBtn && window.pfI18n) langBtn.addEventListener("click", () => {
    window.pfI18n.setLang(window.pfI18n.lang === "fr" ? "en" : "fr");
  });

  const signoutBtn = $("#um-signout");
  if (signoutBtn) signoutBtn.addEventListener("click", async () => {
    closeUserMenu();
    await logout();
    location.reload();
  });

  const pwSave = $("#um-pw-save");
  if (pwSave) pwSave.addEventListener("click", async () => {
    const current = $("#um-pw-current").value;
    const next = $("#um-pw-new").value;
    if (!current) { toast("Enter your current password"); return; }
    if (next.length < 8) { toast("New password must be at least 8 characters"); return; }
    pwSave.disabled = true;
    try {
      const r = await api("/api/auth/password", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ current_password: current, new_password: next }) });
      toast(`Password changed (${r.revoked_sessions} other session${r.revoked_sessions === 1 ? "" : "s"} signed out)`);
      _umView = "menu";
      renderUserMenu();
    } catch (e) { toast("Password change failed: " + (e.message || e)); }
    finally { pwSave.disabled = false; }
  });

  const tfaEnable = $("#um-2fa-enable");
  if (tfaEnable) tfaEnable.addEventListener("click", async () => {
    const password = $("#um-2fa-enable-pw").value;
    if (!password) { toast("Enter your current password"); return; }
    tfaEnable.disabled = true;
    try {
      _um2faSetup = await api("/api/auth/2fa/setup", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ password }) });
      renderUserMenu();
    } catch (e) { toast("Setup failed: " + (e.message || e)); }
    finally { tfaEnable.disabled = false; }
  });

  const tfaConfirm = $("#um-2fa-confirm");
  if (tfaConfirm) tfaConfirm.addEventListener("click", async () => {
    const code = $("#um-2fa-code").value.trim();
    if (!/^[0-9]{6}$/.test(code)) { toast("Enter your 6-digit code"); return; }
    tfaConfirm.disabled = true;
    try {
      await api("/api/auth/2fa/confirm", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ code }) });
      _um2faSetup = null;
      if (_me) _me.totp_enabled = true;
      toast("2FA enabled");
      _umView = "menu";
      renderUserMenu();
    } catch (e) { toast("Confirmation failed: " + (e.message || e)); }
    finally { tfaConfirm.disabled = false; }
  });

  const tfaDisableStart = $("#um-2fa-disable-start");
  if (tfaDisableStart) tfaDisableStart.addEventListener("click", () => { _um2faDisableOpen = true; renderUserMenu(); });

  const tfaDisableCancel = $("#um-2fa-disable-cancel");
  if (tfaDisableCancel) tfaDisableCancel.addEventListener("click", () => { _um2faDisableOpen = false; renderUserMenu(); });

  const tfaDisableConfirm = $("#um-2fa-disable-confirm");
  if (tfaDisableConfirm) tfaDisableConfirm.addEventListener("click", async () => {
    const code = $("#um-2fa-code").value.trim();
    if (!/^[0-9]{6}$/.test(code)) { toast("Enter your 6-digit code"); return; }
    tfaDisableConfirm.disabled = true;
    try {
      await api("/api/auth/2fa/disable", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ code }) });
      _um2faDisableOpen = false;
      if (_me) _me.totp_enabled = false;
      toast("2FA disabled");
      _umView = "menu";
      renderUserMenu();
    } catch (e) { toast("Disable failed: " + (e.message || e)); }
    finally { tfaDisableConfirm.disabled = false; }
  });
}

$("#userchip").addEventListener("click", (e) => {
  e.stopPropagation();
  toggleUserMenu();
});
$("#userchip").addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleUserMenu(); }
});
document.addEventListener("click", (e) => {
  const menu = $("#usermenu");
  if (!menu || !menu.classList.contains("open")) return;
  // If the click target was removed from the DOM (menu re-rendered during
  // the same click), treat it as an inside-click, not an outside-click.
  if (!e.target.isConnected) return;
  if (!e.target.closest("#usermenu") && !e.target.closest("#userchip")) {
    closeUserMenu();
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && $("#usermenu").classList.contains("open")) closeUserMenu();
});

$("#btn-admin").addEventListener("click", () => {
  if (!(_me && _me.role === "admin" && _me.admin_area !== false)) { toast("Admin only"); return; }
  toggleAdminModal();
});
$("#adminclose").addEventListener("click", closeAdminModal);
$("#adminmodal").addEventListener("click", (e) => { if (e.target.id === "adminmodal") closeAdminModal(); });

document.addEventListener("keydown", (e) => {
  // Don't hijack typing in inputs.
  const tag = (e.target && e.target.tagName) || "";
  const isTyping = tag === "INPUT" || tag === "TEXTAREA" || (e.target && e.target.isContentEditable);
  if (isTyping) return;
  if (e.key === "?" || (e.key === "i" && !e.ctrlKey && !e.metaKey && !e.altKey)) {
    e.preventDefault();
    toggleStatusModal();
  } else if (e.key === "Escape") {
    if ($("#statusmodal").classList.contains("open")) closeStatusModal();
    else if ($("#adminmodal").classList.contains("open")) closeAdminModal();
    else if ($("#facemodal").classList.contains("open")) closeFaceModal();
  } else if ((e.key === "n" || e.key === "N" || e.key === "p" || e.key === "P") && !e.ctrlKey && !e.metaKey && !e.altKey
             && $("#detail").classList.contains("open") && !$("#lightbox").classList.contains("open")) {
    e.preventDefault();
    if (e.key === "n" || e.key === "N") { if (!$("#dfaces").hidden) setFaceLayer(!_faceLayerOn); }
    else if ($("#dimg").dataset.uid) startSlideshow($("#dimg").dataset.uid);
  } else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
    const detailOpen = $("#detail").classList.contains("open");
    const lbOpen = $("#lightbox").classList.contains("open");
    if (detailOpen || lbOpen) {
      e.preventDefault();
      _goNav(e.key === "ArrowLeft" ? -1 : 1);
    }
  }
});

async function refresh() {
  try {
    let s = await api("/api/status");
    // No stats block means the server did not accept the access token (it
    // answers 200 with reachability only). Any authed call runs the
    // refresh-on-401 path; then ask again.
    if (!s.stats) {
      await api("/api/auth/me");
      s = await api("/api/status");
      if (!s.stats) throw new Error("status unavailable");
    }
    lastStatus = s;
    const p = s.stats.photos;
    $("#counts").textContent = (() => {
      const parts = [
        `${p.done}/${p.active_total || p.total} photos indexed`,
        `${p.done_with_thumb} displayable`,
      ];
      // 'Without preview' should be split: videos that completed (real
      // poster extraction failed) vs other media. Hide either when 0 to
      // avoid noise. Same for stuck_fullres and orphan so the footer
      // stays scannable.
      if (p.done_without_thumb_videos) parts.push(`${p.done_without_thumb_videos} without preview (videos)`);
      else if (p.done_without_thumb_other) parts.push(`${p.done_without_thumb_other} without preview`);
      if (p.stuck_fullres) parts.push(`${p.stuck_fullres} stuck in full-res (videos)`);
      if (p.orphan) parts.push(`${p.orphan} orphan`);
      parts.push(`${s.stats.people} people`, `${s.stats.faces} faces`);
      return parts.join(" · ");
    })();
    renderStatusBar(s);
    if ($("#statusmodal").classList.contains("open")) {
      // Don't clobber a 2FA code the user is mid-typing (e.g. enrollment
      // confirm or disable proof) when the 60s poll refreshes the modal.
      const ae = document.activeElement;
      const editing = ae && ae.closest && ae.closest("#statusmodalbody") && (ae.tagName === "INPUT" || ae.tagName === "SELECT" || ae.tagName === "TEXTAREA");
      if (!editing) {
        renderStatusModal(s);
      }
    }
  } catch (e) {
    lastStatus = null;
    $("#sb-dot").className = "dot bad";
    $("#sb-bridge-text").textContent = "API unreachable";
    $("#sb-progress-text").textContent = "—";
    $("#sb-counts-text").textContent = "—";
    $("#sb-sync").textContent = "sync: —";
  }
}

$("#dclose").addEventListener("click", closeDetail);
$("#lbclose").addEventListener("click", () => $("#lightbox").classList.remove("open"));
$("#dprev").addEventListener("click", () => _goNav(-1));
$("#dnext").addEventListener("click", () => _goNav(1));
$("#lbprev").addEventListener("click", () => _goNav(-1));
$("#lbnext").addEventListener("click", () => _goNav(1));

// Horizontal swipe to move prev/next in the photo viewer (mobile).
function _wireSwipe(el) {
  let sx = 0, sy = 0, tracking = false;
  el.addEventListener("touchstart", (e) => {
    const t = e.changedTouches[0];
    sx = t.clientX; sy = t.clientY; tracking = true;
  }, { passive: true });
  el.addEventListener("touchmove", (e) => {
    if (!tracking) return;
    const t = e.changedTouches[0];
    const dx = t.clientX - sx, dy = t.clientY - sy;
    // Cancel once the gesture is clearly vertical (scroll/pinch); keep tracking horizontal swipes.
    if (Math.abs(dy) > Math.abs(dx) && Math.abs(dy) > 12) tracking = false;
  }, { passive: true });
  el.addEventListener("touchend", (e) => {
    if (!tracking) return;
    tracking = false;
    const t = e.changedTouches[0];
    const dx = t.clientX - sx, dy = t.clientY - sy;
    if (Math.abs(dx) < 48 || Math.abs(dx) <= Math.abs(dy)) return;
    _goNav(dx < 0 ? 1 : -1);
  }, { passive: true });
}
_wireSwipe($("#lightbox"));

// Detail swipe: the photo follows the finger, then slides away and the next one
// slides in (see _playEnter). Vertical gestures are left to the page scroll.
function _wireDetailSwipe(el) {
  let sx = 0, sy = 0, t0 = 0, dx = 0, py = 0, pull = false, axis = null, on = false;
  const hasNeighbor = (dir) => _navIdx + dir >= 0 && _navIdx + dir < _navUids.length;
  el.addEventListener("touchstart", (e) => {
    if (e.touches.length !== 1) { on = false; return; }
    const t = e.touches[0];
    sx = t.clientX; sy = t.clientY; t0 = e.timeStamp; dx = 0; py = 0; axis = null; on = true;
    // Only when the sheet is scrolled to its top; otherwise the gesture scrolls.
    pull = $("#detail").scrollTop <= 0;
    el.style.transition = "none";
  }, { passive: true });
  el.addEventListener("touchmove", (e) => {
    if (!on) return;
    const t = e.touches[0];
    dx = t.clientX - sx;
    const dy = t.clientY - sy;
    if (!axis) {
      if (Math.max(Math.abs(dx), Math.abs(dy)) < 8) return;
      axis = Math.abs(dx) > Math.abs(dy) * 1.2 ? "x" : "y";
    }
    if (axis === "y") {
      // Pull the photo down from the top of the sheet to close it.
      if (!pull) return;
      py = Math.max(0, dy);
      el.style.transform = `translate3d(0,${py * 0.9}px,0) scale(${1 - Math.min(0.12, py / 2400)})`;
      el.style.opacity = String(1 - Math.min(0.55, py / 520));
      return;
    }
    const dir = dx < 0 ? 1 : -1;
    const off = hasNeighbor(dir) ? dx : dx * 0.22;
    el.style.transform = `translate3d(${off}px,0,0)`;
    el.style.opacity = String(1 - Math.min(0.5, Math.abs(off) / (el.offsetWidth * 1.4)));
  }, { passive: true });
  const finish = (e, cancelled) => {
    if (!on) return;
    on = false;
    if (axis === "y") {
      const vy = py / Math.max(1, e.timeStamp - t0);
      if (pull && !cancelled && (py > 120 || (py > 40 && vy > 0.6))) {
        el.style.transition = "transform .18s cubic-bezier(.4,0,1,1), opacity .18s ease-in";
        el.style.transform = "translate3d(0,60%,0) scale(.9)";
        el.style.opacity = "0";
        setTimeout(() => { closeDetail(); el.style.transition = "none"; el.style.transform = ""; el.style.opacity = "1"; }, 170);
      } else {
        el.style.transition = "transform .28s cubic-bezier(.22,1,.36,1), opacity .2s";
        el.style.transform = "";
        el.style.opacity = "1";
      }
      return;
    }
    if (axis !== "x") { el.style.transition = ""; return; }
    const dir = dx < 0 ? 1 : -1;
    const v = Math.abs(dx) / Math.max(1, e.timeStamp - t0);
    const commit = !cancelled && hasNeighbor(dir) && (Math.abs(dx) > el.offsetWidth * 0.2 || v > 0.45);
    if (commit) {
      el.style.transition = "transform .16s cubic-bezier(.4,0,1,1), opacity .16s ease-in";
      el.style.transform = `translate3d(${-dir * 40}%,0,0)`;
      el.style.opacity = "0";
      setTimeout(() => _goNav(dir), 150);
    } else {
      el.style.transition = "transform .28s cubic-bezier(.22,1,.36,1), opacity .2s";
      el.style.transform = "";
      el.style.opacity = "1";
    }
  };
  el.addEventListener("touchend", (e) => finish(e, false), { passive: true });
  el.addEventListener("touchcancel", (e) => finish(e, true), { passive: true });
}
_wireDetailSwipe($("#dslide"));
$("#dfaces").addEventListener("click", () => setFaceLayer(!_faceLayerOn));
_paintFaceToggle();

// ----- Slideshow ("play") -----
// A full-screen, hands-free album player: crossfade + slow Ken Burns, a hairline
// progress bar, caption with place/date, tap to reveal controls, swipe to skip.
const SHOW_SPEEDS = [3000, 5000, 8000];
const SHOW_ORIGINS = ["30% 40%", "70% 35%", "50% 60%", "35% 65%", "65% 55%"];
const SHOW_SPEED_KEY = "pf.show.ms";
let _show = null;
let _wakeLock = null;

async function _holdAwake() {
  try { if (navigator.wakeLock) _wakeLock = await navigator.wakeLock.request("screen"); } catch (e) {}
}
function _releaseAwake() {
  try { if (_wakeLock) _wakeLock.release(); } catch (e) {}
  _wakeLock = null;
}

function _showCtrl(visible) {
  const el = $("#show");
  clearTimeout(_show && _show.ctrlTimer);
  el.classList.toggle("ctrl", visible);
  if (visible && _show && _show.playing) _show.ctrlTimer = setTimeout(() => el.classList.remove("ctrl"), 2800);
}

function _showPaint() {
  const el = $("#show");
  el.classList.toggle("paused", !_show.playing);
  const tg = $("#showtoggle");
  tg.setAttribute("aria-label", _show.playing ? "Pause" : "Play");
  tg.title = _show.playing ? "Pause (Space)" : "Play (Space)";
  $("#showspeed").textContent = `${_show.ms / 1000}s`;
}

function _showRestartBar() {
  const bar = $("#showbar");
  bar.style.animation = "none";
  void bar.offsetWidth;
  bar.style.animation = `showprog ${_show.ms}ms linear forwards`;
}

async function _showGo(i) {
  const s = _show;
  if (!s) return;
  const n = s.items.length;
  i = ((i % n) + n) % n;
  const tok = ++s.tok;
  const it = s.items[i];
  const pre = new Image();
  pre.src = it.thumb_url;
  try { await pre.decode(); } catch (e) {
    if (tok !== s.tok) return;
    if (++s.failed >= n) { toast("Couldn't load these photos"); stopSlideshow(); return; }
    return _showGo(i + (s.dir || 1));
  }
  if (tok !== s.tok) return;
  s.failed = 0;
  s.i = i;
  const old = s.front;
  const next = old === $("#showA") ? $("#showB") : $("#showA");
  next.classList.remove("on", "kb");
  next.src = it.thumb_url;
  next.style.transformOrigin = SHOW_ORIGINS[Math.floor(Math.random() * SHOW_ORIGINS.length)];
  next.style.setProperty("--kb", `${s.ms + 2400}ms`);
  void next.offsetWidth;
  next.classList.add("on", "kb");
  old.classList.remove("on");
  s.front = next;
  $("#showpos").textContent = `${i + 1} / ${n}`;
  const place = it.place ? String(it.place) : "";
  const date = it.capture_time ? fmtDate(it.capture_time) : "";
  $("#showcapmain").textContent = place || date;
  $("#showcapsub").textContent = place ? date : "";
  const cap = $("#showcap");
  cap.classList.remove("in");
  void cap.offsetWidth;
  cap.classList.add("in");
  _showRestartBar();
  const ahead = new Image();
  ahead.src = s.items[(i + 1) % n].thumb_url;
}

function startSlideshow(fromUid) {
  const items = (state.photos || []).filter((p) => p.kind !== "video" && p.thumb_url);
  if (!items.length) { toast("No photos to play"); return; }
  let i = fromUid ? items.findIndex((p) => p.uid === fromUid) : 0;
  if (i < 0) i = 0;
  let ms = 5000;
  try { ms = +localStorage.getItem(SHOW_SPEED_KEY) || 5000; } catch (e) {}
  if (!SHOW_SPEEDS.includes(ms)) ms = 5000;
  _show = { items, i, ms, playing: true, tok: 0, failed: 0, dir: 1, front: $("#showB"), ctrlTimer: 0 };
  const el = $("#show");
  $("#showA").classList.remove("on", "kb");
  $("#showB").classList.remove("on", "kb");
  el.hidden = false;
  requestAnimationFrame(() => el.classList.add("open"));
  _showPaint();
  _showCtrl(true);
  _holdAwake();
  _showGo(i);
}

function stopSlideshow() {
  const s = _show;
  if (!s) return;
  _show = null;
  s.tok++;
  clearTimeout(s.ctrlTimer);
  const el = $("#show");
  el.classList.remove("open", "ctrl", "paused");
  el.hidden = true;
  $("#showbar").style.animation = "none";
  _releaseAwake();
  // Leave the photo sheet on whatever was showing last, so "stop" lands in context.
  const last = s.items[s.i];
  if ($("#detail").classList.contains("open") && last && last.uid !== $("#dimg").dataset.uid) openDetail(last.uid);
}

function _showStep(dir, auto) {
  if (!_show) return;
  _show.dir = dir;
  _showGo(_show.i + dir);
  if (!auto) _showCtrl(true);
}

function _showToggle() {
  if (!_show) return;
  _show.playing = !_show.playing;
  _showPaint();
  _showCtrl(true);
}

$("#btn-play").addEventListener("click", () => startSlideshow(null));
$("#showclose").addEventListener("click", stopSlideshow);
$("#showprev").addEventListener("click", () => _showStep(-1));
$("#shownext").addEventListener("click", () => _showStep(1));
$("#showtoggle").addEventListener("click", _showToggle);
$("#showspeed").addEventListener("click", () => {
  if (!_show) return;
  _show.ms = SHOW_SPEEDS[(SHOW_SPEEDS.indexOf(_show.ms) + 1) % SHOW_SPEEDS.length];
  try { localStorage.setItem(SHOW_SPEED_KEY, String(_show.ms)); } catch (e) {}
  _showPaint();
  _showRestartBar();
  _showCtrl(true);
});
$("#showbar").addEventListener("animationend", (e) => {
  if (e.animationName === "showprog" && _show && _show.playing) _showStep(1, true);
});
$("#show").addEventListener("click", (e) => {
  if (!_show || e.target.closest("button")) return;
  _showCtrl(!$("#show").classList.contains("ctrl"));
});
(function () {
  const el = $("#show");
  let sx = 0, sy = 0;
  el.addEventListener("touchstart", (e) => { sx = e.changedTouches[0].clientX; sy = e.changedTouches[0].clientY; }, { passive: true });
  el.addEventListener("touchend", (e) => {
    if (!_show) return;
    const dx = e.changedTouches[0].clientX - sx, dy = e.changedTouches[0].clientY - sy;
    if (Math.abs(dx) > 48 && Math.abs(dx) > Math.abs(dy) * 1.3) _showStep(dx < 0 ? 1 : -1);
    else if (dy > 90 && Math.abs(dy) > Math.abs(dx) * 1.5) stopSlideshow();
  }, { passive: true });
})();
document.addEventListener("keydown", (e) => {
  if (!_show) return;
  const k = e.key;
  if (k === "Escape") stopSlideshow();
  else if (k === "ArrowRight") _showStep(1);
  else if (k === "ArrowLeft") _showStep(-1);
  else if (k === " ") _showToggle();
  else return;
  e.preventDefault();
  e.stopImmediatePropagation();
}, true);
document.addEventListener("visibilitychange", () => {
  if (!_show) return;
  if (document.hidden) { if (_show.playing) _showToggle(); }
  else if (_show.playing) _holdAwake();
});
$("#lightbox").addEventListener("click", (e) => { if (e.target.id === "lightbox") $("#lightbox").classList.remove("open"); });
$("#mpclose").addEventListener("click", closeMergePicker);
$("#cpclose").addEventListener("click", closeCoverPicker);
$("#coverpick").addEventListener("click", (e) => { if (e.target.id === "coverpick") closeCoverPicker(); });
$("#mpsearch").addEventListener("input", () => {
  clearTimeout(mpSearchTimer);
  mpSearchTimer = setTimeout(renderMergePickerList, 200);
});
$("#mergepick").addEventListener("click", (e) => { if (e.target.id === "mergepick") closeMergePicker(); });
document.addEventListener("click", (e) => {
  if ($("#popover").classList.contains("open") && !$("#popover").contains(e.target)) closePopover();
});

if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("sw.js").catch(() => {});
  });
}
// ---- Routing: views live in the URL hash --------------------------------
// #/people, #/places … so a reload stays on the view, links are shareable
// and the browser/phone back gesture walks through views and closes
// overlays. Views are still switched by the nav click handler above; this
// only mirrors `state` into history and replays history into nav clicks.
const SECONDARY_VIEWS = new Set(["favorites", "archive", "tags", "duplicates", "unassigned"]);
let _routeKey = "";
let _routing = false;

function _routeKeyNow() {
  const src = state.photoSource || {};
  return [state.view, src.type || "", src.id || src.name || ""].join("|");
}
function _hashView() {
  const m = /^#\/([a-z]+)/.exec(location.hash);
  return m && document.querySelector('nav a[data-view="' + m[1] + '"]') ? m[1] : null;
}
function _paintMoreTab() {
  const more = $("#nav-more");
  if (more) more.classList.toggle("active", SECONDARY_VIEWS.has(state.view));
}
function _routeSync() {
  _paintMoreTab();
  const key = _routeKeyNow();
  if (key === _routeKey) return;
  _routeKey = key;
  if (!_routing) history.pushState({ key }, "", "#/" + state.view);
}
// history.back() is asynchronous. When the app itself pops an overlay entry
// it parks what should happen next here, and the popstate handler runs it
// instead of treating the event as a user navigation.
let _afterPop = null;
function _popOwnEntry(after) {
  _afterPop = after || (() => {});
  history.back();
}
function closeDetail() {
  $("#detail").classList.remove("open");
  closePopover();
  if (history.state && history.state.overlay === "detail") _popOwnEntry();
}
// Back gesture/button: close the topmost overlay only.
function _closeOverlaysForBack() {
  if (!$("#moresheet").hidden) { closeMoreSheet(true); return true; }
  if ($("#lightbox").classList.contains("open")) {
    $("#lightbox").classList.remove("open");
    // The entry just consumed belonged to the photo underneath; put it back.
    if ($("#detail").classList.contains("open")) history.pushState({ overlay: "detail", key: _routeKey }, "", location.hash);
    return true;
  }
  if ($("#detail").classList.contains("open")) { $("#detail").classList.remove("open"); closePopover(); return true; }
  return false;
}
window.addEventListener("popstate", () => {
  if (_afterPop) { const next = _afterPop; _afterPop = null; next(); return; }
  if (_closeOverlaysForBack()) return;
  const view = _hashView() || "photos";
  if (view === state.view && _routeKeyNow() === (history.state && history.state.key)) return;
  _routing = true;
  try {
    document.querySelector('nav a[data-view="' + view + '"]').click();
    _routeKey = _routeKeyNow();
  } finally { _routing = false; }
  _paintMoreTab();
  setViewTitle();
});
// Any click may have changed the view (nav, an album, a person, a place…).
document.addEventListener("click", () => setTimeout(_routeSync, 0));

// ---- More sheet (phone): everything that does not fit the tab bar --------
let _moreReturnFocus = null;
function openMoreSheet() {
  const sheet = $("#moresheet");
  if (!sheet.hidden) return;
  _moreReturnFocus = document.activeElement;
  $("#ms-account-label").textContent = _me ? `Account · ${_me.display_name || _me.username}` : "Account";
  sheet.querySelectorAll(".ms-item[data-go]").forEach((b) => b.classList.toggle("current", b.dataset.go === state.view));
  sheet.hidden = false;
  $("#nav-more").setAttribute("aria-expanded", "true");
  history.pushState({ overlay: "more", key: _routeKey }, "", location.hash);
  const first = sheet.querySelector(".ms-item:not([hidden])");
  if (first) first.focus({ preventScroll: true });
}
function closeMoreSheet(fromHistory, after) {
  const sheet = $("#moresheet");
  if (sheet.hidden) { if (after) after(); return; }
  sheet.hidden = true;
  $("#nav-more").setAttribute("aria-expanded", "false");
  if (_moreReturnFocus && _moreReturnFocus.focus) _moreReturnFocus.focus({ preventScroll: true });
  // Drop the sheet's own history entry, then continue: an action picked in
  // the sheet must be recorded after that entry is gone.
  if (!fromHistory && history.state && history.state.overlay === "more") _popOwnEntry(after);
  else if (after) after();
}
$("#nav-more").addEventListener("click", (e) => { e.stopPropagation(); openMoreSheet(); });
$("#moresheet").addEventListener("click", (e) => {
  const item = e.target.closest(".ms-item");
  if (!item) { if (e.target.id === "moresheet") closeMoreSheet(); return; }
  const run = () => {
    if (item.dataset.go) { document.querySelector('nav a[data-view="' + item.dataset.go + '"]').click(); return; }
    const act = item.dataset.act;
    if (act === "face") openFaceModal();
    else if (act === "theme") $("#btn-theme").click();
    else if (act === "status") openStatusModal();
    else if (act === "admin") $("#btn-admin").click();
    else if (act === "account") openUserMenu();
    setTimeout(_routeSync, 0);
  };
  closeMoreSheet(false, run);
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#moresheet").hidden) closeMoreSheet();
});

// Sticky month headings sit right under the top bar, whose height changes
// with the viewport (it wraps to two rows on phones, plus the safe area).
(() => {
  const bar = document.getElementById("topbar");
  if (!bar || !window.ResizeObserver) return;
  const set = () => document.documentElement.style.setProperty("--topbar-h", Math.round(bar.getBoundingClientRect().height) + "px");
  new ResizeObserver(set).observe(bar);
  set();
})();

// ----- Combined filters (people together, place, tag, dates, favorites) -----
const _filters = { people: [], place: "", tag: "", kind: "", from: "", to: "", fav: false };

// Proton's own photo categories, as the SDK names them.
const KIND_LABELS = {
  Favorites: "Proton favorites", Screenshots: "Screenshots", Videos: "Videos", LivePhotos: "Live Photos",
  MotionPhotos: "Motion photos", Selfies: "Selfies", Portraits: "Portraits", Bursts: "Bursts",
  Panoramas: "Panoramas", Raw: "RAW",
};

function _filtersActive() {
  const f = _filters;
  return !!(f.people.length || f.place || f.tag || f.kind || f.from || f.to || f.fav);
}

function _monthStart(v) { const [y, m] = v.split("-").map(Number); return Math.floor(Date.UTC(y, m - 1, 1) / 1000); }
function _monthEnd(v) { const [y, m] = v.split("-").map(Number); return Math.floor(Date.UTC(y, m, 1) / 1000) - 1; }

function _filterQS() {
  if (!_filtersActive()) return "";
  const f = _filters, parts = [];
  for (const p of f.people) parts.push(`person=${encodeURIComponent(p.id)}`);
  if (f.place) parts.push(`place=${encodeURIComponent(f.place)}`);
  if (f.tag) parts.push(`tag=${encodeURIComponent(f.tag)}`);
  if (f.kind) parts.push(`kind=${encodeURIComponent(f.kind)}`);
  if (f.from) parts.push(`date_from=${_monthStart(f.from)}`);
  if (f.to) parts.push(`date_to=${_monthEnd(f.to)}`);
  if (f.fav) parts.push("only_favorites=1");
  return "&" + parts.join("&");
}

function _renderFilterChips() {
  const box = $("#filterchips");
  const f = _filters, chips = [];
  for (const p of f.people) chips.push([`person:${p.id}`, p.name]);
  if (f.place) chips.push(["place", f.place]);
  if (f.tag) chips.push(["tag", "#" + f.tag]);
  if (f.kind) chips.push(["kind", KIND_LABELS[f.kind] || f.kind]);
  if (f.from || f.to) chips.push(["dates", `${f.from || "…"} → ${f.to || "…"}`]);
  if (f.fav) chips.push(["fav", "Favorites"]);
  box.hidden = !chips.length;
  box.innerHTML = chips.map(([k, label]) =>
    `<span class="fchip">${esc(label)}<button type="button" data-k="${esc(k)}" aria-label="Remove filter ${esc(label)}">&times;</button></span>`
  ).join("") + (chips.length ? '<button type="button" class="fclearall" data-k="save" data-write>Save search</button><button type="button" class="fclearall" data-k="all">Clear all</button>' : "");
  const n = chips.length;
  $("#filtercount").hidden = !n;
  $("#filtercount").textContent = n ? ` · ${n}` : "";
  $("#btn-filter").classList.toggle("on", n > 0);
}

function _resetFilters() {
  Object.assign(_filters, { people: [], place: "", tag: "", kind: "", from: "", to: "", fav: false });
  _renderFilterChips();
  closeFilterPanel();
}

async function _applyFilters() {
  _renderFilterChips();
  closeFilterPanel();
  if (state.view !== "photos") {
    document.querySelectorAll("nav a").forEach((x) => x.classList.remove("active"));
    document.querySelector('nav a[data-view="photos"]').classList.add("active");
    state.view = "photos";
  }
  state.beforeTs = null;
  state.photoSource = _filtersActive() ? { type: "filter" } : { type: "all" };
  $("#mapwrap").style.display = "none";
  if (_filtersActive()) hideDateRail();
  setViewTitle();
  await loadPhotos();
}

function _paintPanelPeople() {
  $("#f-people").innerHTML = _filters.people.map((p) =>
    `<span class="fchip">${esc(p.name)}<button type="button" data-pid="${esc(String(p.id))}" aria-label="Remove ${esc(p.name)}">&times;</button></span>`
  ).join("");
}

function openFilterPanel() {
  const panel = $("#filterpanel");
  $("#f-place").value = _filters.place;
  $("#f-from").value = _filters.from;
  $("#f-to").value = _filters.to;
  $("#f-fav").checked = _filters.fav;
  _paintPanelPeople();
  api("/api/tags").then((d) => {
    const sel = $("#f-tag");
    const tags = (d.tags || []).map((t) => (typeof t === "string" ? t : t.tag || t.name)).filter(Boolean);
    sel.innerHTML = '<option value="">Any</option>' + tags.map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join("");
    sel.value = _filters.tag;
  }).catch(() => {});
  api("/api/kinds").then((d) => {
    const kinds = d.kinds || [];
    $("#f-kind-row").hidden = !kinds.length;
    $("#f-kind").innerHTML = '<option value="">All types</option>' + kinds.map((k) =>
      `<option value="${esc(k.name)}">${esc(KIND_LABELS[k.name] || k.name)}</option>`).join("");
    $("#f-kind").value = _filters.kind;
  }).catch(() => {});
  _loadSavedSearches();
  panel.hidden = false;
  $("#btn-filter").setAttribute("aria-expanded", "true");
  $("#f-person").focus();
}

let _savedSearches = [];

async function _loadSavedSearches() {
  try { _savedSearches = (await api("/api/searches")).searches || []; } catch (e) { _savedSearches = []; }
  $("#f-saved-row").hidden = !_savedSearches.length;
  $("#f-saved").innerHTML = _savedSearches.map((s) =>
    `<span class="fchip"><button type="button" class="fopen" data-open="${s.id}" data-noi18n>${esc(s.name)}</button>` +
    `<button type="button" data-del="${s.id}" aria-label="Delete saved search" title="Delete saved search">&times;</button></span>`).join("");
}

async function _saveSearch() {
  const suggested = [state.q, ..._filters.people.map((p) => p.name), _filters.place, _filters.tag].filter(Boolean).join(" ");
  const name = (prompt("Name this search:", suggested) || "").trim();
  if (!name) return;
  const query = { ..._filters, q: state.q || "", people: _filters.people.map((p) => p.id) };
  try {
    await api("/api/searches", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ name, query }) });
    toast("Search saved. Find it under Filters.");
  } catch (e) { toast("Error: " + e.message); }
}

function _openSavedSearch(saved) {
  const { q, people, place, tag, kind, from, to, fav } = saved.query;
  Object.assign(_filters, { people: people.map((p) => ({ id: p.id, name: p.name || "Unknown person" })), place, tag, kind, from, to, fav });
  if (q !== state.q) state.searchIgnore = [];
  state.q = q;
  $("#q").value = q;
  _applyFilters();
}

function closeFilterPanel() {
  const panel = $("#filterpanel");
  if (!panel || panel.hidden) return;
  panel.hidden = true;
  $("#f-person-sugg").hidden = true;
  $("#btn-filter").setAttribute("aria-expanded", "false");
}

(() => {
  let personDebounce = null;
  $("#btn-filter").addEventListener("click", () => ($("#filterpanel").hidden ? openFilterPanel() : closeFilterPanel()));
  $("#f-apply").addEventListener("click", () => {
    _filters.place = $("#f-place").value.trim();
    _filters.tag = $("#f-tag").value;
    _filters.kind = $("#f-kind").value;
    _filters.from = $("#f-from").value;
    _filters.to = $("#f-to").value;
    _filters.fav = $("#f-fav").checked;
    _applyFilters();
  });
  $("#f-clear").addEventListener("click", () => {
    Object.assign(_filters, { people: [], place: "", tag: "", kind: "", from: "", to: "", fav: false });
    _applyFilters();
  });
  $("#f-saved").addEventListener("click", async (e) => {
    const open = e.target.closest("[data-open]"), del = e.target.closest("[data-del]");
    if (open) _openSavedSearch(_savedSearches.find((s) => s.id === +open.dataset.open));
    if (!del) return;
    e.stopPropagation(); // the chip is redrawn: the outside-click handler would close the panel
    try { await api(`/api/searches/${del.dataset.del}`, { method: "DELETE" }); } catch (err) { toast("Error: " + err.message); }
    _loadSavedSearches();
  });
  $("#s-save").addEventListener("click", _saveSearch);
  $("#f-people").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-pid]");
    if (!b) return;
    _filters.people = _filters.people.filter((p) => String(p.id) !== b.dataset.pid);
    _paintPanelPeople();
  });
  $("#f-person").addEventListener("input", (e) => {
    clearTimeout(personDebounce);
    const q = e.target.value.trim();
    const sugg = $("#f-person-sugg");
    if (!q) { sugg.hidden = true; return; }
    personDebounce = setTimeout(async () => {
      try {
        const d = await api(`/api/people?q=${encodeURIComponent(q)}&limit=8`);
        const taken = new Set(_filters.people.map((p) => p.id));
        const rows = (d.people || []).filter((p) => p.name && !taken.has(p.id));
        sugg.innerHTML = rows.map((p) =>
          `<button type="button" data-pid="${esc(String(p.id))}" data-name="${esc(p.name)}">${esc(p.name)}</button>`
        ).join("") || '<div class="fempty">No named person matches</div>';
        sugg.hidden = false;
      } catch (err) { sugg.hidden = true; }
    }, 200);
  });
  $("#f-person-sugg").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-pid]");
    if (!b || _filters.people.length >= 5) return;
    _filters.people.push({ id: Number(b.dataset.pid), name: b.dataset.name });
    $("#f-person").value = "";
    $("#f-person-sugg").hidden = true;
    _paintPanelPeople();
    $("#f-person").focus();
  });
  $("#filterchips").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-k]");
    if (!b) return;
    const k = b.dataset.k;
    if (k === "save") return void _saveSearch();
    if (k === "all") Object.assign(_filters, { people: [], place: "", tag: "", kind: "", from: "", to: "", fav: false });
    else if (k.startsWith("person:")) _filters.people = _filters.people.filter((p) => `person:${p.id}` !== k);
    else if (k === "place") _filters.place = "";
    else if (k === "tag") _filters.tag = "";
    else if (k === "kind") _filters.kind = "";
    else if (k === "dates") { _filters.from = ""; _filters.to = ""; }
    else if (k === "fav") _filters.fav = false;
    _applyFilters();
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeFilterPanel(); });
  document.addEventListener("click", (e) => {
    const panel = $("#filterpanel");
    if (panel.hidden || panel.contains(e.target) || e.target.closest("#btn-filter")) return;
    closeFilterPanel();
  });
})();

function setViewTitle() {
  const t = document.getElementById("viewtitle");
  if (!t) return;
  const playBtn = document.getElementById("btn-play");
  if (playBtn) playBtn.hidden = state.view !== "photos";
  const src = state.photoSource || {};
  if (src.type === "album" && src.name) { t.textContent = src.name; return; }
  if (src.type === "filter") { t.textContent = "Filtered photos"; return; }
  const a = document.querySelector('nav a[data-view="' + state.view + '"]');
  t.textContent = (a && (a.dataset.label || a.textContent.trim())) || "Photos";
}

(async () => {
  if (!await bootAuth()) return;
  // Nocturne UI glue: theme toggle, view title, user chip.
  const THEME_KEY = "pf.theme";
  const themeNow = () => {
    const a = document.documentElement.getAttribute("data-theme");
    if (a === "light" || a === "dark") return a;
    return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  };
  const themeBtn = document.getElementById("btn-theme");
  if (themeBtn) {
    const paintIcon = () => themeBtn.classList.toggle("light", themeNow() === "light");
    paintIcon();
    themeBtn.addEventListener("click", () => {
      document.documentElement.setAttribute("data-theme", themeNow() === "light" ? "dark" : "light");
      try { localStorage.setItem(THEME_KEY, document.documentElement.getAttribute("data-theme")); } catch (e) {}
      paintIcon();
    });
  }
  document.addEventListener("click", (e) => {
    if (e.target && e.target.closest && e.target.closest("a[data-view]")) setViewTitle();
  });
  setViewTitle();
  if (_me) {
    const who = document.getElementById("rail-who");
    const role = document.getElementById("rail-role");
    if (who) who.textContent = _me.display_name || _me.username || "demo";
    if (role) role.textContent = _me.role || "user";
    const av = document.getElementById("rail-avatar");
    if (av) av.textContent = ((_me.display_name || _me.username || "d"))[0].toUpperCase();
  }
  await refresh();
  const startView = _hashView();
  if (startView && startView !== "photos") {
    _routing = true;
    try { document.querySelector('nav a[data-view="' + startView + '"]').click(); } finally { _routing = false; }
    setViewTitle();
  } else {
    await loadPhotos();
    loadAnchors();
  }
  _routeKey = _routeKeyNow();
  history.replaceState({ key: _routeKey }, "", "#/" + state.view);
  _paintMoreTab();
  setInterval(refresh, 60000);
})();

document.getElementById("loginform").addEventListener("submit", doLoginSubmit);
document.getElementById("login-signout").addEventListener("click", async () => {
  await logout();
  location.reload();
});
