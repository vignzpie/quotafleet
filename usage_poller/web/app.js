/* usage-poller dashboard. Plain JS, no dependencies, no external requests.
 * Talks only to this server's /api/*. Charts are inline SVG built here.
 * Note: the page runs under a strict CSP (no inline styles/scripts), so styles are set
 * through classes or element.style, never through style="" attributes. */
"use strict";

const REFRESH_MS = 60_000;
const SVGNS = "http://www.w3.org/2000/svg";
const PALETTE = 8;
const TOKEN = new URLSearchParams(location.search).get("token");
// The server answered ?token= with an HttpOnly session cookie, so drop the token from the address bar
// (history, bookmarks, screenshots). TOKEN is still sent as a Bearer header from this page.
if (TOKEN && window.history && history.replaceState) {
  const u = new URL(location.href);
  u.searchParams.delete("token");
  history.replaceState(null, "", u.pathname + u.search + u.hash);
}

const state = {
  config: null,
  status: null,
  account: null,
  runs: [],
  weeks: [],
  daily: [],
  devices: [],
  dailySource: [],
  dailyMode: "device",
  expanded: new Set(),
  showAllEvents: false,
  errors: {},
  lastUpdated: null,
  colors: new Map(),
  srcColors: new Map(),
  names: new Map(),
};

// ------------------------------------------------------------------ helpers

function $(id) { return document.getElementById(id); }

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "text") el.textContent = v;
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid) el.append(kid);
  return el;
}

function clear(el, ...kids) { el.replaceChildren(...kids.filter(Boolean)); return el; }

function num(v) { return typeof v === "number" && isFinite(v) ? v : null; }

function fmtPct(v, digits = 0) {
  v = num(v);
  if (v == null) return "–";
  return (Math.abs(v) < 10 && digits === 0 && v !== Math.round(v) ? v.toFixed(1) : v.toFixed(digits)) + "%";
}

const usdFmt = new Intl.NumberFormat(undefined, { style: "currency", currency: "USD", currencyDisplay: "narrowSymbol", maximumFractionDigits: 0 });
const usdFmt2 = new Intl.NumberFormat(undefined, { style: "currency", currency: "USD", currencyDisplay: "narrowSymbol", minimumFractionDigits: 2, maximumFractionDigits: 2 });
function fmtUsd(v, cents = false) { v = num(v); return v == null ? "–" : (cents || Math.abs(v) < 10 ? usdFmt2 : usdFmt).format(v); }

function parseTs(t) {
  if (!t) return null;
  const d = new Date(t);
  return isNaN(d) ? null : d;
}

const dayTimeFmt = new Intl.DateTimeFormat(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" });
const dateFmt = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
const dateTimeFmt = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const weekdayFmt = new Intl.DateTimeFormat(undefined, { weekday: "short" });
const timeFmt = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });

function fmtDuration(ms) {
  const neg = ms < 0;
  let m = Math.round(Math.abs(ms) / 60000);
  const d = Math.floor(m / 1440); m -= d * 1440;
  const hr = Math.floor(m / 60); m -= hr * 60;
  const out = d ? `${d}d ${hr}h` : hr ? `${hr}h ${m}m` : `${m}m`;
  return neg ? `-${out}` : out;
}

function relTime(t) {
  const d = parseTs(t);
  if (!d) return "never";
  const ms = Date.now() - d.getTime();
  if (ms < 0) return "in " + fmtDuration(-ms);
  if (ms < 60_000) return "just now";
  if (ms < 3600_000) return Math.round(ms / 60000) + " min ago";
  if (ms < 86400_000) return Math.round(ms / 3600000) + " h ago";
  return Math.round(ms / 86400000) + " d ago";
}

let hubFmt = null, hubFmtTz = null;
function hubDate(d) {  // YYYY-MM-DD in the hub's timezone
  const tz = (state.config && state.config.timezone) || "";
  if (!hubFmt || hubFmtTz !== tz) {
    try { hubFmt = new Intl.DateTimeFormat("en-CA", { timeZone: tz || undefined, year: "numeric", month: "2-digit", day: "2-digit" }); }
    catch (_) { hubFmt = new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", day: "2-digit" }); }
    hubFmtTz = tz;
  }
  return hubFmt.format(d);
}

function niceMax(v, step = 10) { return Math.max(step, Math.ceil(v / step) * step); }

function niceStep(max, ticks = 5) {
  const raw = max / ticks;
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  for (const m of [1, 2, 2.5, 5, 10]) if (raw <= m * p) return m * p;
  return 10 * p;
}

function emptyState(title, detail) {
  return h("div", { class: "empty" }, h("strong", { text: title }), detail ? h("span", {}, ...detail) : null);
}

function code(t) { return h("code", { text: t }); }

function errorNote(msg) { return h("div", { class: "error-note", text: msg }); }

// ------------------------------------------------------------------ data

async function api(path) {
  const headers = { Accept: "application/json" };
  if (TOKEN) headers.Authorization = "Bearer " + TOKEN;
  const res = await fetch(path, { headers, credentials: "same-origin", cache: "no-store" });
  if (!res.ok) {
    let msg = `${res.status} ${res.statusText}`;
    try { const j = await res.json(); if (j && j.error) msg = `${res.status}: ${j.error}`; } catch (_) { /* not JSON */ }
    const err = new Error(msg); err.status = res.status; throw err;
  }
  return res.json();
}

function qs(params) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v != null && v !== "") p.set(k, v);
  const s = p.toString();
  return s ? "?" + s : "";
}

function cur() { return (state.status && state.account && state.status[state.account]) || null; }

function deviceName(id) { return state.names.get(id) || id; }

function colorIndex(id) {
  if (!state.colors.has(id)) state.colors.set(id, state.colors.size % PALETTE);
  return state.colors.get(id);
}

function srcColor(src) {
  if (!state.srcColors.has(src)) state.srcColors.set(src, state.srcColors.size % PALETTE);
  return state.srcColors.get(src);
}

function rebuildColors() {
  const ids = new Set();
  for (const d of state.devices) ids.add(d.id);
  for (const d of (state.config && state.config.devices) || []) ids.add(d.id);
  const st = cur();
  for (const d of (st && st.devices) || []) ids.add(d.id);
  for (const r of state.runs) for (const k of Object.keys(r.by_device || {})) ids.add(k);
  for (const r of state.daily) if (r.device) ids.add(r.device);
  const sorted = [...ids].sort();
  state.colors = new Map(sorted.map((id, i) => [id, i % PALETTE]));
  const srcs = new Set();
  for (const r of state.dailySource) if (r.source) srcs.add(r.source);
  for (const d of (st && st.devices) || []) for (const k of Object.keys(d.sources || {})) srcs.add(k);
  state.srcColors = new Map([...srcs].sort().map((k, i) => [k, i % PALETTE]));
  state.names = new Map();
  for (const d of (state.config && state.config.devices) || []) state.names.set(d.id, d.name);
  for (const d of state.devices) if (d.name) state.names.set(d.id, d.name);
  for (const d of (st && st.devices) || []) if (d.name) state.names.set(d.id, d.name);
}

// The current weekly cycle: from status.week (server, known even before the first poll) or the latest poll.
function weekInfo(st) {
  const w = (st && st.week) || {};
  const latest = st && st.latest;
  const start = parseTs(w.week_start) || parseTs(latest && latest.week_start);
  const resets = w.week_start ? parseTs(w.resets_at) : parseTs(latest && latest.resets_at);
  return { start, resets, startDate: w.start_date || (start ? hubDate(start) : null),
    basis: w.basis || (latest ? "poll" : null) };
}

function sameReset(a, b) {
  const x = parseTs(a), y = b instanceof Date ? b : parseTs(b);
  return !!x && !!y && Math.abs(x - y) <= 3600_000;
}

async function loadDailySource(since) {
  try { state.dailySource = await api("/api/daily" + qs({ since, group: "source" })); delete state.errors.dailySource; }
  catch (e) { state.dailySource = []; state.errors.dailySource = e.message || String(e); }
}

async function refresh() {
  const btn = $("refresh");
  btn.disabled = true;
  state.errors = {};
  try {
    if (!state.config) {
      try { state.config = await api("/api/config"); }
      catch (e) { state.config = { accounts: [], devices: [], window_labels: {} }; if (e.status === 401) throw e; }
    }
    state.status = await api("/api/status");
    const accounts = Object.keys(state.status);
    if (!state.account || !accounts.includes(state.account)) state.account = accounts[0] || null;
    renderAccountTabs(accounts);
    const st = cur();
    const wk = weekInfo(st);
    const since30 = hubDate(new Date(Date.now() - 29 * 86400_000));
    const sinceDaily = wk.startDate && wk.startDate < since30 ? wk.startDate : since30;
    const jobs = {
      runs: wk.start ? api("/api/runs" + qs({ account: state.account, since: wk.start.toISOString() })) : Promise.resolve([]),
      weeks: api("/api/weeks" + qs({ account: state.account, limit: 12 })),
      daily: api("/api/daily" + qs({ since: sinceDaily, group: "device" })),
      devices: api("/api/devices"),
    };
    if (state.dailyMode === "source") jobs.dailySource = api("/api/daily" + qs({ since: since30, group: "source" }));
    const keys = Object.keys(jobs);
    const results = await Promise.allSettled(Object.values(jobs));
    results.forEach((r, i) => {
      if (r.status === "fulfilled") state[keys[i]] = Array.isArray(r.value) ? r.value : [];
      else { state[keys[i]] = []; state.errors[keys[i]] = r.reason.message || String(r.reason); }
    });
    state.lastUpdated = new Date();
    banner(null);
  } catch (e) {
    state.errors.status = e.message || String(e);
    banner(e.status === 401
      ? "Not authorized. This dashboard needs its read token: open it as /?token=… (it is then remembered for this browser session)."
      : `Couldn't load data from the server (${state.errors.status}). Showing the last data received; retrying every minute.`);
  } finally {
    btn.disabled = false;
  }
  renderAll();
}

function banner(msg) {
  const b = $("banner");
  if (!msg) { b.hidden = true; b.textContent = ""; return; }
  b.textContent = msg; b.hidden = false;
}

function selectAccount(a) {
  if (a === state.account) return;
  state.account = a; state.runs = [];
  refresh();
}

function renderAccountTabs(accounts) {
  const wrap = $("account-tabs");
  const sub = document.querySelector(".brand .sub");
  if (sub) sub.textContent = accounts.length > 1 ? `all devices, ${accounts.length} accounts` : "all devices, one account";
  wrap.hidden = accounts.length < 2;
  if (accounts.length < 2) { clear(wrap); return; }
  clear(wrap, ...accounts.map(a => {
    const b = h("button", { type: "button", role: "tab", class: "tab", "aria-selected": String(a === state.account), text: a });
    b.addEventListener("click", () => selectAccount(a));
    return b;
  }));
}

const STALE_POLL_MS = 15 * 60_000;

function renderAll() {
  rebuildColors();
  const parts = [renderHeadroom, renderHeadline, renderWeekChart, renderDevices, renderWindows, renderDaily, renderWeeks, renderEvents, renderMeta];
  for (const fn of parts) {
    try { fn(); } catch (e) { console.error(fn.name, e); }
  }
}

// "Updated HH:MM" (stale-colored if the last poll is old), document title and favicon.
function renderMeta() {
  const st = cur();
  const latest = st && st.latest;
  const up = $("updated");
  up.textContent = state.lastUpdated ? "Updated " + timeFmt.format(state.lastUpdated) : "";
  const polled = latest && parseTs(latest.ts);
  const stale = !!polled && Date.now() - polled.getTime() > STALE_POLL_MS;
  up.classList.toggle("stale-text", stale);
  up.title = polled ? `Last poll ${dateTimeFmt.format(polled)} (${relTime(latest.ts)})` + (stale ? " — older than 15 min" : "") : "";
  const p = headlinePct(st);
  document.title = p != null ? `${Math.round(p)}% · Claude usage` : "Claude usage";
  setFavicon(p);
}

function headlinePct(st) {
  const latest = st && st.latest;
  if (latest) return num(latest.account_pct) ?? num(latest.local_pct);
  const loc = localWeekPct(st);
  return loc > 0 ? loc : null;
}

function localWeekPct(st) {
  const lim = st && num(st.limit_usd);
  if (!lim) return null;
  return 100 * ((st.devices || []).reduce((a, d) => a + (num(d.week_usd) || 0), 0)) / lim;
}

let lastFavicon = null;
function setFavicon(p) {
  const key = p == null ? "none" : String(Math.round(p));
  if (key === lastFavicon) return;
  lastFavicon = key;
  const v = p == null ? 0 : Math.max(0, Math.min(100, p));
  const color = p == null ? "#9a9ca1" : p >= 100 ? "#c0392b" : p >= 80 ? "#d08a2e" : "#c15f3c";
  const r = 11, c = 2 * Math.PI * r, dash = (c * v / 100).toFixed(2);
  const svg = `<svg xmlns="${SVGNS}" viewBox="0 0 32 32">` +
    `<circle cx="16" cy="16" r="${r}" fill="none" stroke="#9a9ca1" stroke-opacity=".35" stroke-width="7"/>` +
    (v > 0 ? `<circle cx="16" cy="16" r="${r}" fill="none" stroke="${color}" stroke-width="7" stroke-dasharray="${dash} ${c.toFixed(2)}" transform="rotate(-90 16 16)"/>` : "") +
    `</svg>`;
  $("favicon").setAttribute("href", "data:image/svg+xml," + encodeURIComponent(svg));
}

// ------------------------------------------------------------------ headroom (several accounts)

function headroomRow(id, st) {
  const hr = (st && st.headroom && typeof st.headroom === "object" && !Array.isArray(st.headroom)) ? st.headroom : {};
  const latest = (st && st.latest) || {};
  const wk = weekInfo(st);
  const f = (st && st.forecast) || {};
  const win = ((st && st.windows) || {}).week || {};
  const pct = num(hr.used_pct) ?? num(hr.account_pct) ?? num(hr.pct) ?? num(latest.account_pct) ?? num(win.used_pct);
  const resets = parseTs(hr.resets_at) || wk.resets || parseTs(win.resets_at);
  let h100 = num(hr.hours_to_100);
  if (h100 == null && !("hours_to_100" in hr)) h100 = num(f.hours_to_100);
  return { id, pct, resets, h100, hasForecast: Object.keys(f).length > 0 || "hours_to_100" in hr };
}

function renderHeadroom() {
  const card = $("headroom-card"), box = $("headroom");
  const ids = Object.keys(state.status || {});
  card.hidden = ids.length < 2;
  if (ids.length < 2) { clear(box); return; }
  const now = Date.now();
  // status()["headroom"] may also come as a list of per-account rows; prefer it when present
  const rows = ids.map(id => {
    const st = state.status[id];
    const list = Array.isArray(st && st.headroom) ? st.headroom : null;
    const own = list && list.find(x => x && (x.account === id || x.id === id));
    return headroomRow(id, own ? Object.assign({}, st, { headroom: own }) : st);
  });
  clear(box, h("table", { class: "headroom" },
    h("thead", {}, h("tr", {}, h("th", { text: "Account" }), h("th", { text: "Used" }), h("th", { class: "r", text: "Resets in" }),
      h("th", { class: "r", text: "Hours to 100%" }))),
    h("tbody", {}, rows.map(r => {
      const fill = h("div", { class: "fill" + (r.pct >= 100 ? " bad" : r.pct >= 80 ? " warn" : "") });
      fill.style.width = Math.max(0, Math.min(100, r.pct || 0)) + "%";
      const tr = h("tr", { class: "clickable" + (r.id === state.account ? " selected" : ""), tabindex: "0", title: "Show this account" },
        h("td", {}, h("strong", { text: r.id }), r.id === state.account ? h("span", {}, " ", h("span", { class: "badge current", text: "shown" })) : null),
        h("td", {}, h("div", { class: "mini" }, h("span", { class: "num", text: fmtPct(r.pct) }), h("div", { class: "track" }, fill))),
        h("td", { class: "r", text: r.resets ? (r.resets > now ? fmtDuration(r.resets - now) : "due") : "–" }),
        h("td", { class: "r", text: r.pct != null && r.pct >= 100 ? "at limit" : r.h100 != null ? r.h100.toFixed(1) + " h"
          : r.hasForecast ? "not before reset" : "–" }));
      tr.addEventListener("click", () => selectAccount(r.id));
      tr.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); selectAccount(r.id); } });
      return tr;
    }))));
}

// ------------------------------------------------------------------ a. headline

function arcPath(cx, cy, r, from, to) {
  // angles in fractions of the half circle, 0 = left, 1 = right
  const a0 = Math.PI * (1 - from), a1 = Math.PI * (1 - to);
  const x0 = cx + r * Math.cos(a0), y0 = cy - r * Math.sin(a0);
  const x1 = cx + r * Math.cos(a1), y1 = cy - r * Math.sin(a1);
  return `M${x0.toFixed(2)},${y0.toFixed(2)} A${r},${r} 0 0 1 ${x1.toFixed(2)},${y1.toFixed(2)}`;
}

function renderGauge(acct, local) {
  const g = $("gauge");
  const cx = 100, cy = 100, r = 80;
  const kids = [s("path", { class: "gauge-track", d: arcPath(cx, cy, r, 0, 1) })];
  const clamp = v => Math.max(0, Math.min(1, v / 100));
  if (acct != null && acct >= 100) {
    kids.push(s("path", { class: "gauge-over", d: arcPath(cx, cy, r, 0, 1) }));
  } else {
    const total = acct != null ? acct : local;
    const loc = Math.min(local != null ? local : 0, total != null ? total : 0);
    if (total != null && total > 0.3) {
      // draw the total (other = gray), then the local share on top of it
      kids.push(s("path", { class: acct != null ? "gauge-other" : "gauge-local", d: arcPath(cx, cy, r, 0, Math.max(clamp(total), 0.005)) }));
      if (acct != null && loc > 0.3) kids.push(s("path", { class: "gauge-local", d: arcPath(cx, cy, r, 0, Math.max(clamp(loc), 0.005)) }));
    }
  }
  for (const t of [25, 50, 75]) {
    const a = Math.PI * (1 - t / 100);
    const x0 = cx + (r - 13) * Math.cos(a), y0 = cy - (r - 13) * Math.sin(a);
    const x1 = cx + (r - 18) * Math.cos(a), y1 = cy - (r - 18) * Math.sin(a);
    kids.push(s("line", { class: "gauge-tick", x1: x0, y1: y0, x2: x1, y2: y1 }));
  }
  kids.push(s("text", { class: "gauge-text", x: cx - r, y: cy + 16, "text-anchor": "middle", text: "0" }));
  kids.push(s("text", { class: "gauge-text", x: cx + r, y: cy + 16, "text-anchor": "middle", text: "100%" }));
  clear(g, ...kids);
  g.setAttribute("aria-label", acct != null ? `Account at ${fmtPct(acct)} of weekly limit` : "No account data");
}

function renderHeadline() {
  const st = cur();
  const latest = st && st.latest;
  const fc = $("forecast"), reset = $("reset"), split = $("split"), note = $("limit-note");
  fc.className = "forecast";
  fc.title = "";
  if (!latest) {
    const loc = localWeekPct(st);
    const wk = weekInfo(st);
    if (loc != null && loc > 0) {
      $("pct").textContent = fmtPct(loc, 1);
      renderGauge(null, loc);
      fc.textContent = "No polls yet — known devices only, from daily totals.";
      const now = Date.now();
      reset.textContent = wk.resets ? `Resets in ${fmtDuration(wk.resets - now)} · ${dayTimeFmt.format(wk.resets)} (estimated)`
        : "Week boundaries unknown until the first poll; showing the last 7 days.";
      clear(split, splitItem("b-local", "Known devices", fmtPct(loc, 1),
        fmtUsd((st.devices || []).reduce((a, d) => a + (num(d.week_usd) || 0), 0))));
    } else {
      $("pct").textContent = "–";
      renderGauge(null, null);
      fc.textContent = state.errors.status ? "No data — the server couldn't be reached." : "No polls yet.";
      clear(reset, "Run ", code("usage-poller poll"), " (or install the background job with ", code("usage-poller install poll"), ") and this page fills in within a minute.");
      clear(split);
    }
    note.textContent = st && st.limit_usd ? `100% ≈ ${fmtUsd(st.limit_usd)} (${st.limit_source || "configured"})` : "";
    return;
  }
  // Prefer the server's consistent snapshot (live local totals + latest account %) over the raw last poll.
  const snap = (st && st.snapshot) || {};
  const acct = num(snap.account_pct) ?? num(latest.account_pct);
  const local = num(snap.local_pct) ?? num(latest.local_pct);
  const other = num(snap.other_pct) ?? num(latest.other_pct);
  $("pct").textContent = acct != null ? fmtPct(acct) : fmtPct(local, 1);
  renderGauge(acct, local);

  const f = st.forecast || {};
  const now = Date.now();
  if (acct != null && acct >= 100) {
    fc.textContent = "Weekly limit reached.";
    fc.classList.add("bad");
  } else if (acct == null) {
    fc.textContent = "Account-wide % unavailable — showing your known devices only.";
  } else if (f.hits_100_at) {
    const at = parseTs(f.hits_100_at);
    fc.textContent = `At this pace: 100% on ${dayTimeFmt.format(at)}` + (num(f.hours_to_100) != null ? ` (in ${fmtDuration(f.hours_to_100 * 3600_000)})` : "") + ".";
    fc.classList.add(num(f.hours_to_100) != null && f.hours_to_100 < 24 ? "bad" : "warn");
  } else if (num(f.projected_pct_at_reset) != null) {
    fc.textContent = `At this pace: ≈${Math.round(f.projected_pct_at_reset)}% at reset.`;
    if (f.projected_pct_at_reset >= 90) fc.classList.add("warn");
  } else {
    fc.textContent = "Not enough data for a forecast yet.";
  }
  if (num(f.pace_pct_per_hour) != null) fc.title = `Pace ${f.pace_pct_per_hour.toFixed(2)}%/h over the last ${f.basis_hours ?? "?"} h (${f.method || "forecast"})`;

  const resetAt = parseTs(latest.resets_at);
  const polled = parseTs(latest.ts);
  const bits = [];
  if (resetAt) bits.push(resetAt.getTime() > now ? `Resets in ${fmtDuration(resetAt - now)} · ${dayTimeFmt.format(resetAt)}` : `Reset was due ${dayTimeFmt.format(resetAt)} — waiting for a new poll`);
  if (polled) bits.push(`last poll ${relTime(latest.ts)}`);
  reset.textContent = bits.join(" · ");
  if (polled && now - polled.getTime() > 2 * 3600_000) reset.append(" ", h("span", { class: "badge stale", text: "stale" }));

  clear(split,
    splitItem("b-local", "Known devices", `${fmtPct(local, 1)}`, fmtUsd(num(snap.local_usd) ?? latest.local_usd)),
    acct != null ? splitItem("b-other", "Other devices + web", other != null ? fmtPct(Math.max(other, 0), 1) : "–",
      other != null && other < -2 ? "local exceeds account — check limit" : null) : null);

  const limit = num(st.limit_usd) ?? num(latest.limit_usd);
  const src = st.limit_source || "configured";
  const cal = st.calibration || {};
  let txt = limit != null ? `100% ≈ ${fmtUsd(limit)} (${src})` : "";
  const calUsd = num(cal.limit_usd) ?? num(cal.estimate_usd);
  if (calUsd != null && src !== "calibrated") txt += ` · calibrated estimate ${fmtUsd(calUsd)}`;
  note.textContent = txt;
}

function splitItem(cls, label, value, sub) {
  return h("div", { class: "item" },
    h("span", { class: "label" }, h("span", { class: "sw " + cls }), label),
    h("span", { class: "value", text: value }),
    sub ? h("span", { class: "muted small", text: sub }) : null);
}

// ------------------------------------------------------------------ tooltip

function showTip(evt, head, rows, total) {
  const tip = $("tooltip");
  clear(tip, h("div", { class: "t-head", text: head }),
    ...rows.map(r => h("div", { class: "row" + (r.total ? " total" : "") },
      h("span", { class: "k" }, r.cls ? h("span", { class: "sw " + r.cls }) : null, r.k),
      h("span", { class: "v", text: r.v }))),
    total ? h("div", { class: "row total" }, h("span", { class: "k", text: total.k }), h("span", { class: "v", text: total.v })) : null);
  tip.hidden = false;
  const pad = 14, w = tip.offsetWidth, ht = tip.offsetHeight;
  let x = evt.clientX + pad, y = evt.clientY + pad;
  if (x + w > window.innerWidth - 8) x = evt.clientX - w - pad;
  if (y + ht > window.innerHeight - 8) y = evt.clientY - ht - pad;
  tip.style.left = Math.max(8, x) + "px";
  tip.style.top = Math.max(8, y) + "px";
}

function hideTip() { $("tooltip").hidden = true; }

// ------------------------------------------------------------------ b. week chart

function legendItem(cls, label) { return h("span", {}, h("span", { class: "sw " + cls }), label); }

// Cumulative $ per device at the end of each local day of the week (from usage_daily), starting at 0 at week start.
function dailyWeekPoints(startDate, t0, tEnd, onlyDevs) {
  const byDate = new Map();
  for (const r of state.daily || []) {
    if (!r.device || !r.date || r.date < startDate) continue;
    if (onlyDevs && !onlyDevs.has(r.device)) continue;
    const m = byDate.get(r.date) || new Map();
    m.set(r.device, (m.get(r.device) || 0) + (num(r.cost_usd) || 0));
    byDate.set(r.date, m);
  }
  const pts = [{ t: t0, byDev: {}, src: "daily" }];
  if (!byDate.size || tEnd <= t0) return pts;
  // walk the week in 15-min steps to find local (hub timezone) midnights
  const ends = [];
  let day = hubDate(new Date(t0));
  for (let t = t0 + 900_000; ; t += 900_000) {
    if (t >= tEnd) { ends.push([day, tEnd]); break; }
    const d = hubDate(new Date(t));
    if (d !== day) { ends.push([day, t]); day = d; }
  }
  const acc = {};
  for (const [d, t] of ends) {
    for (const [dev, v] of byDate.get(d) || []) acc[dev] = (acc[dev] || 0) + v;
    pts.push({ t, byDev: Object.assign({}, acc), src: "daily" });
  }
  // a day dated before the week's first local day (week starts mid-day) is already counted by date >= startDate
  return pts;
}

function renderWeekChart() {
  const box = $("week-chart"), legend = $("week-legend");
  const st = cur();
  clear(legend);
  const wk = weekInfo(st);
  $("h-chart").textContent = wk.basis === "rolling" ? "Last 7 days, by device" : "This week, by device";
  if (!st || !wk.start) {
    clear(box, emptyState("Nothing to chart yet", ["The chart fills in once devices report usage or ", code("usage-poller poll"), " has run."]));
    return;
  }
  if (state.errors.runs) { clear(box, errorNote("Couldn't load this week's polls: " + state.errors.runs)); return; }
  const now = Date.now();
  const t0 = wk.start.getTime();
  const t1 = wk.resets ? Math.max(wk.resets.getTime(), t0 + 3600_000) : t0 + 7 * 86400_000;
  const runs = state.runs.filter(r => wk.resets ? sameReset(r.resets_at, wk.resets) : (parseTs(r.ts) || 0) >= wk.start);
  const lim0 = num(st.limit_usd) || 1;

  // poll points (fine-grained), with daily-total points before the first poll and after a stale last poll
  const pollPts = runs.map(r => ({ t: parseTs(r.ts).getTime(), byDev: r.by_device || {}, acct: num(r.account_pct),
    lim: num(r.limit_usd) || lim0, src: "poll", r }));
  // usage_daily is not per account: once this account has polls, keep to the devices its polls count
  const polledDevs = pollPts.length ? new Set(pollPts.flatMap(p => Object.keys(p.byDev))) : null;
  const dayPts = dailyWeekPoints(wk.startDate, t0, Math.min(now, t1), polledDevs);
  let raw;
  if (pollPts.length) {
    const first = pollPts[0].t, last = pollPts[pollPts.length - 1];
    raw = dayPts.filter(p => p.t < first).concat(pollPts);
    const dl = dayPts[dayPts.length - 1];
    if (now - last.t > 2 * 3600_000 && dl.t > last.t + 3600_000) {
      const merged = Object.assign({}, last.byDev);
      let more = false;
      for (const [k, v] of Object.entries(dl.byDev)) if (v > (merged[k] || 0) + 0.005) { merged[k] = v; more = true; }
      if (more) raw.push({ t: dl.t, byDev: merged, src: "daily" });
    }
  } else raw = dayPts;
  const usedDaily = raw.some(p => p.src === "daily" && Object.keys(p.byDev).length);
  if (raw.length < 2 && !pollPts.length) {
    clear(box, emptyState("No usage this week yet", ["It fills in after the next collection or poll."]));
    return;
  }

  // device order: biggest this week at the bottom
  const lastP = raw[raw.length - 1];
  const devs = [...new Set(raw.flatMap(p => Object.keys(p.byDev)))]
    .sort((a, b) => (lastP.byDev[b] || 0) - (lastP.byDev[a] || 0) || a.localeCompare(b));
  const pts = raw.map(p => {
    const lim = p.lim || lim0;
    let acc = 0;
    const stack = devs.map(d => { const v = 100 * (p.byDev[d] || 0) / lim; const y0 = acc; acc += v; return [y0, acc, v]; });
    const a = p.src === "poll" ? p.acct : null;
    const other = a != null ? Math.max(0, a - acc) : null;
    return Object.assign({}, p, { stack, local: acc, other, acct: a, top: a != null ? Math.max(a, acc) : acc });
  });
  const hasAcct = pts.some(p => p.acct != null);

  // y axis: 100% or the data, never the projection
  const ymax = niceMax(Math.max(100, ...pts.map(p => p.top)) * 1.04, 10);
  const W = Math.max(320, box.clientWidth || 800), H = 280;
  const m = { l: 40, r: 12, t: 14, b: 26 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const x = t => m.l + (Math.max(t0, Math.min(t1, t)) - t0) / (t1 - t0) * iw;
  const y = v => m.t + ih - Math.max(0, Math.min(v, ymax)) / ymax * ih;

  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Stacked chart of this week's usage by device" });
  const grid = s("g", { class: "grid" }), axis = s("g", { class: "axis" });
  const step = niceStep(ymax, 5);
  for (let v = 0; v <= ymax + 1e-9; v += step) {
    grid.append(s("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }));
    axis.append(s("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end", text: v + "%" }));
  }
  const d = new Date(t0); d.setHours(24, 0, 0, 0);
  for (; d.getTime() < t1; d.setDate(d.getDate() + 1)) {
    const xx = x(d.getTime());
    grid.append(s("line", { x1: xx, x2: xx, y1: m.t, y2: m.t + ih }));
    if (xx < W - m.r - 30) axis.append(s("text", { x: xx + 4, y: H - 8, text: `${weekdayFmt.format(d)} ${d.getDate()}` }));
  }
  svg.append(grid, axis);

  const areaPath = (sub, lo, hi) => {
    let top = "", bot = "";
    sub.forEach((p, i) => { top += (i ? "L" : "M") + x(p.t).toFixed(1) + "," + y(hi(p)).toFixed(1); });
    for (let i = sub.length - 1; i >= 0; i--) bot += "L" + x(sub[i].t).toFixed(1) + "," + y(lo(sub[i])).toFixed(1);
    return top + bot + "Z";
  };
  const single = pts.length === 1;
  devs.forEach((dev, i) => {
    const cls = "area f" + colorIndex(dev);
    if (single) {
      const p = pts[0];
      svg.append(s("rect", { class: cls, x: x(p.t) - 3, width: 6, y: y(p.stack[i][1]), height: Math.max(0, y(p.stack[i][0]) - y(p.stack[i][1])) }));
    } else svg.append(s("path", { class: cls, d: areaPath(pts, p => p.stack[i][0], p => p.stack[i][1]) }));
  });
  // "other devices + web" band: only over runs of consecutive polls that have an account %
  const segs = [];
  let segCur = null;
  for (const p of pts) {
    if (p.acct != null) { if (!segCur) segs.push(segCur = []); segCur.push(p); } else segCur = null;
  }
  for (const seg of segs) if (seg.length > 1) svg.append(s("path", { class: "area f-other", d: areaPath(seg, p => p.local, p => p.local + (p.other || 0)) }));

  // 100% line
  svg.append(s("line", { class: "limit-line", x1: m.l, x2: W - m.r, y1: y(100), y2: y(100) }));
  svg.append(s("text", { x: m.l + 4, y: y(100) - 4, text: "limit" }));

  // account line + projection, clipped at 100%
  for (const seg of segs) {
    svg.append(s("path", { class: "account-line", d: seg.map((p, i) => (i ? "L" : "M") + x(p.t).toFixed(1) + "," + y(p.acct).toFixed(1)).join("") }));
  }
  const f = st.forecast || {};
  const proj = num(f.projected_pct_at_reset);
  const ap = pts.filter(p => p.acct != null);
  const lp = ap[ap.length - 1];
  if (lp && lp === pts.filter(p => p.src === "poll").slice(-1)[0] && lp.acct < 100 && wk.resets) {
    let hit = parseTs(f.hits_100_at);
    let hitT = hit ? hit.getTime() : null;
    if (hitT == null && proj != null && proj > 100 && proj > lp.acct) hitT = lp.t + (100 - lp.acct) / (proj - lp.acct) * (t1 - lp.t);
    if (hitT != null && hitT >= lp.t && hitT <= t1 + 60_000) {
      const hx = x(hitT), hy = y(100);
      svg.append(s("path", { class: "projection", d: `M${x(lp.t).toFixed(1)},${y(lp.acct).toFixed(1)}L${hx.toFixed(1)},${hy.toFixed(1)}` }));
      svg.append(s("circle", { class: "hit-dot", cx: hx, cy: hy, r: 4 }));
      const right = hx > W - m.r - 130;
      svg.append(s("text", { class: "hit-label", x: right ? hx - 7 : hx + 7, y: hy - 7, "text-anchor": right ? "end" : "start",
        text: `100% at ${dayTimeFmt.format(new Date(hitT))}` }));
    } else if (proj != null && proj <= 100) {
      svg.append(s("path", { class: "projection", d: `M${x(lp.t).toFixed(1)},${y(lp.acct).toFixed(1)}L${x(t1).toFixed(1)},${y(proj).toFixed(1)}` }));
      svg.append(s("text", { x: x(t1) - 4, y: Math.max(m.t + 10, y(proj) - 6), "text-anchor": "end", text: `≈${Math.round(proj)}% at reset` }));
    }
  }
  const nowX = x(Math.min(now, t1));
  svg.append(s("line", { class: "now-line", x1: nowX, x2: nowX, y1: m.t, y2: m.t + ih }));

  // hover
  const hoverLine = s("line", { class: "hover-line", y1: m.t, y2: m.t + ih, visibility: "hidden" });
  const hoverDot = s("circle", { class: "hover-dot", r: 4, visibility: "hidden" });
  const overlay = s("rect", { x: m.l, y: m.t, width: iw, height: ih, fill: "transparent" });
  svg.append(hoverLine, hoverDot, overlay);
  const onMove = evt => {
    const rect = svg.getBoundingClientRect();
    const mx = (evt.clientX - rect.left) * (W / rect.width);
    let best = 0, bd = Infinity;
    for (let i = 0; i < pts.length; i++) { const dd = Math.abs(x(pts[i].t) - mx); if (dd < bd) { bd = dd; best = i; } }
    const p = pts[best];
    hoverLine.setAttribute("x1", x(p.t)); hoverLine.setAttribute("x2", x(p.t)); hoverLine.setAttribute("visibility", "visible");
    const yy = p.acct != null ? p.acct : p.local;
    hoverDot.setAttribute("cx", x(p.t)); hoverDot.setAttribute("cy", y(yy)); hoverDot.setAttribute("visibility", "visible");
    const rows = devs.map((dv, i) => ({ k: deviceName(dv), cls: "b" + colorIndex(dv), v: `${p.stack[i][2].toFixed(1)}% · ${fmtUsd(p.byDev[dv] || 0)}` }))
      .filter((_, i) => p.stack[i][2] > 0.05).reverse();
    if (p.other != null) rows.unshift({ k: "Other devices + web", cls: "b-other", v: p.other.toFixed(1) + "%" });
    const head = dateTimeFmt.format(new Date(p.t)) + (p.src === "daily" ? " · daily totals" : "");
    showTip(evt, head, rows, { k: p.acct != null ? "Account" : "Known devices", v: fmtPct(p.acct != null ? p.acct : p.local, 1) });
  };
  overlay.addEventListener("mousemove", onMove);
  overlay.addEventListener("mouseleave", () => { hideTip(); hoverLine.setAttribute("visibility", "hidden"); hoverDot.setAttribute("visibility", "hidden"); });
  clear(box, svg);

  clear(legend,
    ...devs.slice().reverse().map(dv => legendItem("b" + colorIndex(dv), deviceName(dv))),
    hasAcct ? legendItem("b-other", "Other devices + web") : null,
    hasAcct ? legendItem("b-line", "Account %") : null,
    usedDaily ? h("span", { class: "muted", title: "Before the first poll (or after the last), device bands come from each day's usage totals",
      text: pollPts.length ? "· daily totals outside polls" : "· from daily totals (no polls yet)" }) : null);
}

// ------------------------------------------------------------------ c. devices

function renderDevices() {
  const box = $("devices");
  const st = cur();
  const devs = (st && st.devices) || [];
  if (!devs.length) {
    clear(box, state.errors.status ? errorNote("Device list unavailable.")
      : emptyState("No devices yet", ["Add ", code("[[devices]]"), " to config.toml, or push from another machine with ", code("usage-poller push"), "."]));
    return;
  }
  const limit = num(st.limit_usd) || 0;
  const pctOf = v => limit ? fmtPct(100 * (num(v) || 0) / limit, 1) : "–";
  const rows = [];
  for (const d of devs) {
    const srcs = Object.entries(d.sources || {}).filter(([, v]) => num(v) != null).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    const open = state.expanded.has(d.id);
    const name = h("span", { class: "dev-name" }, h("span", { class: "sw b" + colorIndex(d.id) }), d.name || d.id);
    let first = name;
    if (srcs.length) {
      const btn = h("button", { type: "button", class: "expander", "aria-expanded": String(open),
        title: open ? "Hide sources" : "Show $ this week per source" },
        h("span", { class: "chev", "aria-hidden": "true", text: "▸" }), name,
        h("span", { class: "muted small", text: ` ${srcs.length} source${srcs.length > 1 ? "s" : ""}` }));
      btn.addEventListener("click", () => {
        if (state.expanded.has(d.id)) state.expanded.delete(d.id); else state.expanded.add(d.id);
        renderDevices();
      });
      first = btn;
    }
    rows.push(h("tr", {},
      h("td", {}, first),
      h("td", {}, h("span", { class: "badge", title: d.kind === "pushed" ? "pushes to the hub" : d.kind === "unregistered" ? "seen in usage data only" : "collected by the hub", text: d.kind || "collected" })),
      h("td", { class: "r", text: fmtUsd(d.week_usd) }),
      h("td", { class: "r", text: pctOf(d.week_usd) }),
      h("td", { class: "r" }, h("span", { title: d.last_seen || "", text: relTime(d.last_seen) }),
        d.stale ? h("span", {}, " ", h("span", { class: "badge stale", title: "no fresh data from this device", text: "stale" })) : null)));
    if (open) for (const [src, v] of srcs) {
      rows.push(h("tr", { class: "sub-row" },
        h("td", { colspan: "2" }, h("span", { class: "src-name", text: src })),
        h("td", { class: "r", text: fmtUsd(v, true) }),
        h("td", { class: "r", text: pctOf(v) }),
        h("td", {})));
    }
  }
  clear(box, h("table", {},
    h("thead", {}, h("tr", {}, h("th", { text: "Device" }), h("th", { text: "Kind" }), h("th", { class: "r", text: "This week" }),
      h("th", { class: "r", text: "% of limit" }), h("th", { class: "r", text: "Last seen" }))),
    h("tbody", {}, rows)));
}

// ------------------------------------------------------------------ d. past weeks

function renderWeeks() {
  const box = $("weeks");
  if (state.errors.weeks) { clear(box, errorNote("Couldn't load past weeks: " + state.errors.weeks)); return; }
  const weeks = state.weeks || [];
  if (!weeks.length) { clear(box, emptyState("No history yet", ["Each finished week shows up here."])); return; }
  const st = cur();
  const curReset = weekInfo(st).resets;
  const scale = Math.max(100, ...weeks.map(w => num(w.final_account_pct) ?? num(w.local_pct) ?? 0));
  const rows = weeks.map(w => {
    const start = parseTs(w.week_start), end = parseTs(w.resets_at);
    const label = start && end ? `${dateFmt.format(start)} – ${dateFmt.format(end)}` : (start ? dateFmt.format(start) : "?");
    const fin = num(w.final_account_pct), loc = num(w.local_pct) || 0;
    const isCur = curReset && sameReset(w.resets_at, curReset);
    const labelTd = h("td", {}, label, isCur ? h("span", {}, " ", h("span", { class: "badge current", text: "now" })) : null);
    if (fin == null) {  // local-only week: no account % was known
      return h("tr", { class: "local-only" }, labelTd,
        h("td", { class: "r", title: "known devices only", text: fmtPct(loc, 1) }),
        h("td", {}, h("span", { class: "badge", title: "This week has no account-wide % — only known devices' $", text: "local only" }),
          h("span", { class: "muted small", text: " no account data" })),
        h("td", { class: "r", text: fmtUsd(w.local_usd) }));
    }
    const oth = Math.max(0, num(w.other_pct) ?? fin - loc);
    const bar = h("div", { class: "splitbar", title: `known devices ${fmtPct(loc, 1)} · other ${fmtPct(oth, 1)}` });
    const a = h("div", { class: "b-local" }); a.style.width = (100 * Math.min(loc, scale) / scale) + "%";
    const b = h("div", { class: "b-other" }); b.style.width = (100 * Math.min(oth, scale - Math.min(loc, scale)) / scale) + "%";
    const cap = h("div", { class: "cap" }); cap.style.left = (100 * 100 / scale) + "%";
    bar.append(a, b, cap);
    return h("tr", {}, labelTd,
      h("td", { class: "r", text: fmtPct(fin) }),
      h("td", {}, bar),
      h("td", { class: "r", text: fmtUsd(w.local_usd) }));
  });
  clear(box, h("table", {},
    h("thead", {}, h("tr", {}, h("th", { text: "Week" }), h("th", { class: "r", text: "Final" }),
      h("th", {}, h("span", { class: "legend" }, legendItem("b-local", "known"), legendItem("b-other", "other"))),
      h("th", { class: "r", text: "Known $" }))),
    h("tbody", {}, rows)));
}

// ------------------------------------------------------------------ e. daily

function setDailyMode(mode) {
  if (mode === state.dailyMode) return;
  state.dailyMode = mode;
  for (const b of document.querySelectorAll(".seg button")) b.setAttribute("aria-pressed", String(b.dataset.mode === mode));
  if (mode === "source") {
    loadDailySource(hubDate(new Date(Date.now() - 29 * 86400_000))).then(() => { rebuildColors(); renderDaily(); });
  }
  renderDaily();
}

function renderDaily() {
  const box = $("daily-chart"), legend = $("daily-legend");
  clear(legend);
  const bySource = state.dailyMode === "source";
  const err = bySource ? state.errors.dailySource : state.errors.daily;
  if (err) { clear(box, errorNote("Couldn't load daily usage: " + err)); return; }
  const key = bySource ? "source" : "device";
  const rows = (bySource ? state.dailySource : state.daily) || [];
  const cls = k => bySource ? srcColor(k) : colorIndex(k);
  const label = k => bySource ? k : deviceName(k);
  if (!rows.length) { clear(box, emptyState("No daily usage recorded yet", ["Devices' daily $ appear here after the first collection."])); return; }
  const days = [];
  for (let i = 29; i >= 0; i--) days.push(hubDate(new Date(Date.now() - i * 86400_000)));
  const byDay = new Map(days.map(d => [d, new Map()]));
  const totals = new Map();
  for (const r of rows) {
    if (!byDay.has(r.date) || r[key] == null) continue;
    const m = byDay.get(r.date);
    m.set(r[key], (m.get(r[key]) || 0) + (num(r.cost_usd) || 0));
    totals.set(r[key], (totals.get(r[key]) || 0) + (num(r.cost_usd) || 0));
  }
  const keys = [...totals.keys()].sort((a, b) => totals.get(b) - totals.get(a));
  const st = cur();
  const limit = st && num(st.limit_usd);
  const dayShare = limit ? limit / 7 : null;
  const maxDay = Math.max(1, ...days.map(d => [...byDay.get(d).values()].reduce((a, b) => a + b, 0)));
  const ymax = Math.max(maxDay, dayShare && dayShare < maxDay * 1.6 ? dayShare : 0) * 1.08;
  const step = niceStep(ymax, 4);
  const top = Math.ceil(ymax / step) * step;

  const W = Math.max(320, box.clientWidth || 800), H = 220;
  const m = { l: 48, r: 8, t: 10, b: 24 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const bw = iw / days.length;
  const y = v => m.t + ih - v / top * ih;
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Daily usage by ${key}, last 30 days` });
  const grid = s("g", { class: "grid" }), axis = s("g", { class: "axis" });
  for (let v = 0; v <= top + 1e-9; v += step) {
    grid.append(s("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }));
    axis.append(s("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end", text: usdFmt.format(v) }));
  }
  svg.append(grid, axis);
  const labelEvery = Math.ceil(days.length / Math.max(1, Math.floor(iw / 48)));
  days.forEach((day, i) => {
    const g = s("g", { class: "bar-group" });
    const x0 = m.l + i * bw + bw * 0.15, w = Math.max(1, bw * 0.7);
    let acc = 0;
    const m2 = byDay.get(day);
    for (const k of keys) {
      const v = m2.get(k) || 0;
      if (v <= 0) continue;
      g.append(s("rect", { class: "bar f" + cls(k), x: x0, width: w, y: y(acc + v), height: Math.max(0.5, y(acc) - y(acc + v)) }));
      acc += v;
    }
    g.append(s("rect", { x: m.l + i * bw, width: bw, y: m.t, height: ih, fill: "transparent" }));
    const dt = new Date(day + "T12:00:00");
    g.addEventListener("mousemove", evt => showTip(evt, `${weekdayFmt.format(dt)} ${dateFmt.format(dt)}`,
      keys.filter(k => (m2.get(k) || 0) > 0).map(k => ({ k: label(k), cls: "b" + cls(k), v: fmtUsd(m2.get(k), true) })),
      { k: "Total", v: fmtUsd(acc, true) + (dayShare ? ` · ${fmtPct(100 * acc / limit, 1)}` : "") }));
    g.addEventListener("mouseleave", hideTip);
    svg.append(g);
    if (i % labelEvery === 0 || i === days.length - 1) {
      if (i === days.length - 1 || days.length - 1 - i >= labelEvery * 0.6)
        axis.append(s("text", { x: m.l + i * bw + bw / 2, y: H - 7, "text-anchor": "middle", text: dateFmt.format(dt) }));
    }
  });
  if (dayShare && dayShare <= top) {
    svg.append(s("line", { class: "limit-line", x1: m.l, x2: W - m.r, y1: y(dayShare), y2: y(dayShare) }));
    svg.append(s("text", { x: W - m.r - 2, y: y(dayShare) - 4, "text-anchor": "end", text: "limit ÷ 7" }));
  }
  clear(box, svg);
  clear(legend, ...keys.map(k => legendItem("b" + cls(k), label(k))));
}

// ------------------------------------------------------------------ f. other windows

const DEFAULT_WINDOW_LABELS = { week: "Weekly (all models)", week_fable: "Weekly · Fable", week_opus: "Weekly · Opus",
  week_sonnet: "Weekly · Sonnet", five_hour: "5-hour session", extra_usage: "Extra usage" };
const WINDOW_ORDER = ["five_hour", "week_fable", "week_opus", "week_sonnet", "extra_usage"];

function renderWindows() {
  const box = $("windows");
  const st = cur();
  const wins = (st && st.windows) || {};
  const names = Object.keys(wins).filter(n => n !== "week")
    .sort((a, b) => ((WINDOW_ORDER.indexOf(a) + 1) || 99) - ((WINDOW_ORDER.indexOf(b) + 1) || 99) || a.localeCompare(b));
  if (!names.length) {
    clear(box, emptyState("No other limit windows reported", ["The 5-hour and per-model weekly limits show here when the account source reports them."]));
    return;
  }
  const labels = Object.assign({}, DEFAULT_WINDOW_LABELS, (state.config && state.config.window_labels) || {});
  const now = Date.now();
  clear(box, h("div", { class: "meters" }, names.map(n => {
    const w = wins[n] || {};
    const v = num(w.used_pct);
    const fill = h("div", { class: "fill" + (v >= 100 ? " bad" : v >= 80 ? " warn" : "") });
    fill.style.width = Math.max(0, Math.min(100, v || 0)) + "%";
    const r = parseTs(w.resets_at);
    const foot = r ? (r.getTime() > now ? `resets in ${fmtDuration(r - now)} · ${dayTimeFmt.format(r)}` : `reset due ${dayTimeFmt.format(r)}`)
      : (w.ts ? `as of ${relTime(w.ts)}` : "");
    return h("div", { class: "meter" },
      h("div", { class: "m-head" }, h("span", { text: labels[n] || n.replace(/_/g, " ") }), h("span", { class: "v", text: fmtPct(v) })),
      h("div", { class: "track" }, fill),
      foot ? h("div", { class: "m-foot", text: foot }) : null);
  })));
}

// ------------------------------------------------------------------ g. anomalies & alerts

const EVENTS_SHOWN = 10;

// Dedupe rows ("(covered by 90%)") and anything marked suppressed are bookkeeping, not alerts.
function isNoise(a) {
  const msg = String((a && a.message) || "");
  return msg.startsWith("(") || !!(a && a.suppressed) || (a && a.kind === "suppressed");
}

function renderEvents() {
  const box = $("events"), toggle = $("events-toggle");
  const st = cur();
  toggle.hidden = true;
  if (!st) { clear(box, emptyState("Nothing to report", [])); return; }
  const items = [];
  for (const a of st.anomalies || []) items.push({ ts: a.ts, kind: a.kind || "anomaly", cls: "stale", msg: a.message || JSON.stringify(a) });
  for (const a of st.alerts || []) if (!isNoise(a)) items.push({ ts: a.ts, kind: "alert", cls: "current", msg: a.message || JSON.stringify(a) });
  const latest = st.latest;
  for (const e of (latest && latest.errors) || []) items.push({ ts: latest.ts, kind: "poll warning", cls: "", msg: e });
  if (st.error) items.push({ ts: st.now, kind: "server", cls: "stale", msg: st.error });
  items.sort((a, b) => String(b.ts || "").localeCompare(String(a.ts || "")));
  if (!items.length) { clear(box, emptyState("All quiet", ["No anomalies, alerts or poll warnings this week."])); return; }
  if (items.length > EVENTS_SHOWN) {
    toggle.hidden = false;
    toggle.textContent = state.showAllEvents ? "Show newest " + EVENTS_SHOWN : `Show all (${items.length})`;
    toggle.setAttribute("aria-expanded", String(state.showAllEvents));
  }
  const shown = state.showAllEvents ? items : items.slice(0, EVENTS_SHOWN);
  clear(box, h("ul", { class: "events" }, shown.map(it => {
    const d = parseTs(it.ts);
    return h("li", {},
      h("span", { class: "when", title: it.ts || "", text: d ? dateTimeFmt.format(d) : "" }),
      h("span", { class: "badge kind " + it.cls, text: it.kind }),
      h("span", { text: it.msg }));
  })));
}

// ------------------------------------------------------------------ boot

let resizeTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => { try { renderWeekChart(); renderDaily(); } catch (e) { console.error(e); } }, 150);
});

document.addEventListener("DOMContentLoaded", () => {
  $("refresh").addEventListener("click", refresh);
  for (const b of document.querySelectorAll(".seg button")) b.addEventListener("click", () => setDailyMode(b.dataset.mode));
  $("events-toggle").addEventListener("click", () => { state.showAllEvents = !state.showAllEvents; renderEvents(); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden && state.lastUpdated && Date.now() - state.lastUpdated > REFRESH_MS) refresh(); });
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
  // keep relative times ("3 min ago", countdown) fresh between data refreshes
  setInterval(() => { try { renderHeadroom(); renderHeadline(); renderDevices(); renderWindows(); renderMeta(); } catch (_) { /* ignore */ } }, 30_000);
});
