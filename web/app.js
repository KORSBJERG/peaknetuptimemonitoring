"use strict";

const icons = {
  activity: '<path d="M2 12h5l3-7 4 14 3-7h5"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  monitor: '<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8m-4-4v4"/>',
  alert: '<path d="M11 4 2.7 18a1.3 1.3 0 0 0 1.1 2h16.4a1.3 1.3 0 0 0 1.1-2L13 4a1.2 1.2 0 0 0-2 0ZM12 9v4m0 3h.01"/>',
  flask: '<path d="M9 3h6m-5 0v7l-5 8a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-8V3M7 15h10"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
  globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a13 13 0 0 1 0 18 13 13 0 0 1 0-18Z"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  check: '<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>',
  gauge: '<path d="M4 17a9 9 0 1 1 16 0M12 14l4-5"/><circle cx="12" cy="14" r="1.5"/>',
};
const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const icon = (name) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icons[name]}</svg>`;
const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[char]));
const labels = {up: "Operational", down: "Down", confirming: "Confirming failure", paused: "Paused", maintenance: "Maintenance", pending: "Pending", unknown: "Check error"};
const kindLabel = {http: "HTTP(S)", ping: "Ping"};
const colors = {up: "#26a978", down: "#d9554d", confirming: "#d18c34", paused: "#c08b35", maintenance: "#427d97", pending: "#879991", unknown: "#7e69ab"};
const pages = {
  overview: ["Overview", "See how your websites and network endpoints are performing."],
  monitors: ["Monitors", "Configure checks for your websites, APIs, and network devices."],
  incidents: ["Incidents", "Review service outages and when they recovered."],
};
const blank = {monitors: [], hourly: [], incidents: [], uptime: null};
const rendered = new WeakMap();
const hour = 3600;
let live = null;
let view = "overview";
let filter = "all";
let range = 24;
let editId = null;
let detailId = null;
let deleteId = null;
let chartPoints = [];
let toastTimer;
let refreshId = 0;
let showSample = localStorage.getItem("peaknet-sample") !== "off";

$$("[data-icon]").forEach((element) => { element.innerHTML = icon(element.dataset.icon); });

function sampleData() {
  const current = Math.floor(Date.now() / 1000);
  const lastHour = Math.floor(current / hour) * hour;
  const examples = [
    ["Customer Portal", "http", "https://portal.example.com", "up", 142],
    ["Core Router", "ping", "router.example.net", "up", 18],
    ["Public API", "http", "https://api.example.com/health", "up", 94],
    ["Office Gateway", "ping", "gateway.example.net", "down", null],
    ["Main Website", "http", "https://www.example.com", "up", 173],
    ["Backup Node", "ping", "backup.example.net", "paused", 27],
    ["Status Page", "http", "https://status.example.com", "up", 115],
    ["DNS Resolver", "ping", "dns.example.net", "up", 12],
  ];
  const monitors = examples.map(([name, kind, target, status, latency], index) => {
    const history = Array.from({length: 28}, (_, point) => {
      const down = status === "down" && point >= 21;
      return {
        checked_at: current - (28 - point) * 60 - index * 3,
        status: down ? "down" : "up",
        latency: down ? null : (latency ?? 33) + (point + index) % 7 - 3,
        message: down ? "No ICMP echo reply" : kind === "ping" ? "ICMP echo reply" : "HTTP 200",
      };
    });
    return {
      id: -(index + 1), name, kind, target, status, interval: 60, paused: status === "paused",
      checked_at: history.at(-1).checked_at, latency, message: history.at(-1).message, history,
    };
  });
  const series = [127, 118, 124, 107, 119, 111, 131, 126, 160, 143, 155, 137, 146, 122, 123, 135, 166, 154, 137, 130, 154, 142, 122, 130];
  const hourly = Array.from({length: 168}, (_, index) => ({
    hour: lastHour - (167 - index) * hour,
    latency: series[index % 24] + (index < 144 ? ((index * 17) % 29) - 14 : 0),
  }));
  return {
    monitors, hourly, uptime: 0.9927,
    incidents: [
      {monitor_id: -4, name: "Office Gateway", kind: "ping", reason: "No ICMP echo reply", opened_at: current - 7 * 60, resolved_at: null},
      {monitor_id: -3, name: "Public API", kind: "http", reason: "HTTP 503", opened_at: current - 98500, resolved_at: current - 97900},
    ],
  };
}

const sample = sampleData();
const csvStorage = "peaknet-csv-monitors";
let localMonitors = [];
try {
  localMonitors = parseMonitorCsv(localStorage.getItem(csvStorage) ?? "");
} catch {
  // The browser may have no saved CSV or may restrict local storage.
}
const inSample = () => live !== null && live.monitors.length === 0 && showSample && !localMonitors.length;
const data = () => inSample() ? sample : (live ?? {
  ...blank,
  monitors: localMonitors.map((monitor, index) => ({
    ...monitor, id: -(index + 1), status: "pending", history: [], csv: true,
  })),
});
function statusOf(monitor) {
  if (monitor.paused) return "paused";
  const now = Date.now() / 1000;
  if (monitor.maintenance || (monitor.options?.maintenance_start <= now && monitor.options?.maintenance_end > now)) {
    return "maintenance";
  }
  return monitor.status;
}
const publicToken = /^\/s\/([A-Za-z0-9_-]{32})$/.exec(location.pathname)?.[1];
let profileId = null;
let profile = null;
let profileError = false;
let profileRequest = 0;
let profileRange = 24;
let profilePoints = [];
const asTime = (stamp) => new Date(stamp * 1000);
const timestamp = (stamp) => stamp ? asTime(stamp).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : "Never";
const latencyLabel = (latency) => latency == null ? "—" : `${latency} ms`;
const intervalLabel = (interval) => {
  if (interval % 3600 === 0) return `${interval / 3600} hr`;
  if (interval % 60 === 0) return `${interval / 60} min`;
  return `${interval} sec`;
};

function html(element, content) {
  if (rendered.get(element) !== content) {
    element.innerHTML = content;
    rendered.set(element, content);
  }
}

function pill(status) {
  return `<span class="status-pill ${status}"><i class="dot ${status}"></i>${labels[status]}</span>`;
}

function countStatuses(monitors) {
  const counts = {up: 0, down: 0, confirming: 0, paused: 0, maintenance: 0, pending: 0, unknown: 0};
  for (const monitor of monitors) counts[statusOf(monitor)] += 1;
  return counts;
}

function renderSummary(current) {
  const total = current.monitors.length;
  const counts = countStatuses(current.monitors);
  const active = total - counts.paused - counts.maintenance;
  const open = current.open_incidents ?? current.incidents.filter((item) => !item.resolved_at).length;
  const stats = [
    ["Total monitors", total, `${active} active · ${counts.paused} paused`, "monitor", "neutral"],
    ["Operational", counts.up, "Passing the latest check", "check", ""],
    ["Down", counts.down, "Confirmed outages", "alert", "red"],
    ["Uptime (24h)", current.uptime == null ? "—" : `${(current.uptime * 100).toFixed(2)}%`, "Successful checks", "gauge", ""],
  ];
  html($("#stats"), stats.map(([label, value, foot, glyph, tone]) => `
    <article class="stat">
      <div class="stat-top"><span>${label}</span><span class="stat-icon ${tone}">${icon(glyph)}</span></div>
      <div class="stat-value">${value}</div><div class="stat-foot">${foot}</div>
    </article>`).join(""));
  $("#ring-count").textContent = total;
  $("#nav-count").textContent = open;
  $("#nav-count").hidden = !open;
  html($("#status-legend"), Object.entries(counts).filter(([key, count]) => count || !["confirming", "unknown", "maintenance"].includes(key)).map(([key, count]) =>
    `<span class="legend-item"><i class="dot ${key}"></i>${labels[key]}<strong>${count}</strong></span>`
  ).join(""));
  if (view === "overview") {
    drawRing(counts, total);
    drawChart(current.hourly);
  }
}

function drawSurface(canvas) {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return null;
  const scale = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  const ctx = canvas.getContext("2d");
  ctx.scale(scale, scale);
  return {ctx, width, height};
}

function drawRing(counts, total) {
  const canvas = $("#ring");
  const surface = drawSurface(canvas);
  if (!surface) return;
  const {ctx, width, height} = surface;
  const radius = Math.min(width, height) / 2 - 9;
  const center = [width / 2, height / 2, radius];
  ctx.lineWidth = 12;
  ctx.strokeStyle = "#e8efea";
  ctx.beginPath();
  ctx.arc(...center, 0, Math.PI * 2);
  ctx.stroke();
  let angle = -Math.PI / 2;
  const segments = Object.entries(counts).filter(([, count]) => count > 0);
  for (const [status, count] of segments) {
    const end = angle + Math.PI * 2 * count / total;
    const gap = segments.length > 1 ? Math.min(.035, (end - angle) / 4) : 0;
    ctx.strokeStyle = colors[status];
    ctx.beginPath();
    ctx.arc(...center, angle + gap, end - gap);
    ctx.stroke();
    angle = end;
  }
  canvas.setAttribute("aria-label", Object.entries(counts).map(([key, count]) => `${labels[key]} ${count}`).join(", "));
}

function drawChart(hourly, hours = range, prefix = "") {
  const canvas = $(`#${prefix}chart`);
  const surface = drawSurface(canvas);
  if (!surface) return;
  const {ctx, width, height} = surface;
  const interval = hours === 1 ? 60 : hours === 24 ? hour : hours === 168 ? 6 * hour : 24 * hour;
  const latest = Math.floor(Date.now() / 1000 / interval) * interval;
  const end = latest;
  const start = end - hours * hour + interval;
  const buckets = new Map();
  for (const row of hourly) {
    if (row.latency == null || row.hour > Date.now() / 1000) continue;
    const key = Math.floor(row.hour / interval) * interval;
    if (key < start) continue;
    const count = row.latency_count ?? 1;
    const bucket = buckets.get(key) ?? {sum: 0, count: 0};
    bucket.sum += row.latency * count;
    bucket.count += count;
    buckets.set(key, bucket);
  }
  const values = [...buckets].map(([time, bucket]) => [time, bucket.sum / bucket.count]);
  $(`#${prefix}chart-empty`).hidden = values.length > 0;
  const peak = Math.max(...values.map(([, value]) => value), 1);
  const step = peak <= 200 ? 50 : Math.ceil(peak / 400) * 100;
  const max = step * 4;
  const left = 49, top = 9, right = width - 12, bottom = height - 28;
  const x = (time) => left + ((time - start) / (end - start)) * (right - left);
  const y = (value) => bottom - (value / max) * (bottom - top);
  ctx.font = '10px system-ui';
  ctx.fillStyle = "#64766e";
  ctx.strokeStyle = "#e7eee8";
  ctx.textBaseline = "middle";
  for (let index = 0; index <= 4; index++) {
    const position = y(index * step);
    ctx.beginPath();
    ctx.moveTo(left, position);
    ctx.lineTo(right, position);
    ctx.stroke();
    ctx.textAlign = "right";
    ctx.fillText(`${index * step} ms`, left - 5, position);
  }
  const ticks = width < 390 ? 4 : 6;
  for (let index = 0; index < ticks; index++) {
    const tick = hours === 1 ? 60 : hour;
    const snapped = index === ticks - 1 ? end : start + Math.round((end - start) / tick * index / (ticks - 1)) * tick;
    const time = asTime(snapped);
    const label = hours <= 24
      ? time.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", hourCycle: "h23"})
      : time.toLocaleDateString([], {month: "short", day: "numeric"});
    ctx.textAlign = index === 0 ? "left" : index === ticks - 1 ? "right" : "center";
    ctx.fillText(label, x(snapped), height - 12);
  }
  const pointsForChart = values.map(([time, value]) => ({time, value, x: x(time), y: y(value)}));
  if (prefix) profilePoints = pointsForChart;
  else chartPoints = pointsForChart;
  if (!pointsForChart.length) $(`#${prefix}chart-tooltip`).hidden = true;
  const groups = [];
  for (const point of pointsForChart) {
    const group = groups.at(-1);
    if (!group || point.time - group.at(-1).time > interval) groups.push([point]);
    else group.push(point);
  }
  const fill = ctx.createLinearGradient(0, top, 0, bottom);
  fill.addColorStop(0, "#96d9b7a0");
  fill.addColorStop(1, "#dbf2e52a");
  for (const points of groups) {
    const first = points[0];
    if (points.length === 1) {
      ctx.beginPath();
      ctx.arc(first.x, first.y, 4, 0, Math.PI * 2);
      ctx.fillStyle = "#248e65";
      ctx.fill();
      continue;
    }
    ctx.beginPath();
    ctx.moveTo(first.x, first.y);
    for (const point of points.slice(1)) ctx.lineTo(point.x, point.y);
    ctx.strokeStyle = "#248e65";
    ctx.lineWidth = 2;
    ctx.stroke();
    ctx.lineTo(points.at(-1).x, bottom);
    ctx.lineTo(first.x, bottom);
    ctx.closePath();
    ctx.fillStyle = fill;
    ctx.fill();
  }
  const period = hours === 1 ? "1 hour" : hours === 24 ? "24 hours" : `${hours / 24} days`;
  canvas.setAttribute("aria-label", `Response time over ${period}${values.length ? `, latest average ${Math.round(values.at(-1)[1])} ms` : ", no checks yet"}`);
}

function renderMonitors(monitors) {
  const search = $("#search").value.trim().toLowerCase();
  const groupSelect = $("#group-filter");
  const group = groupSelect.value;
  const groups = [...new Set(monitors.map((monitor) => monitor.options?.group).filter(Boolean))]
    .sort((a, b) => a.localeCompare(b));
  html(groupSelect, '<option value="">All groups</option>' + groups.map((name) =>
    `<option value="${escape(name)}">${escape(name)}</option>`
  ).join(""));
  groupSelect.value = groups.includes(group) ? group : "";
  groupSelect.hidden = !groups.length;
  const errorFilter = $('[data-filter="unknown"]');
  errorFilter.hidden = filter !== "unknown" && !monitors.some((monitor) => statusOf(monitor) === "unknown");
  $('[data-filter="confirming"]').hidden = filter !== "confirming" && !monitors.some((monitor) => statusOf(monitor) === "confirming");
  $('[data-filter="maintenance"]').hidden = filter !== "maintenance" && !monitors.some((monitor) => statusOf(monitor) === "maintenance");
  const filtered = monitors.filter((monitor) => {
    const status = statusOf(monitor);
    return (filter === "all" || filter === status)
      && (!groupSelect.value || monitor.options?.group === groupSelect.value)
      && `${monitor.name} ${monitor.target} ${monitor.options?.group ?? ""}`.toLowerCase().includes(search);
  });
  $("#monitor-count").textContent = monitors.length;
  $("#monitor-empty").hidden = Boolean(filtered.length);
  const empty = monitors.length
    ? "<strong>No matching monitors</strong>Try another search or status filter."
    : "<strong>No monitors yet</strong>Add an HTTP(S) or Ping monitor to start collecting results.";
  html($("#monitor-empty"), empty);
  html($("#monitor-rows"), filtered.map((monitor) => {
    const recent = monitor.history.slice(-20);
    const history = Array.from({length: 20 - recent.length}, () => '<i class="history-bar" aria-hidden="true"></i>').concat(
      recent.map((item) => `<i class="history-bar ${item.status}" title="${escape(`${timestamp(item.checked_at)} · ${labels[item.status]}`)}" aria-hidden="true"></i>`)
    ).join("");
    const passing = recent.filter((item) => item.status === "up").length;
    const failed = recent.filter((item) => item.status === "down").length;
    const errors = recent.length - passing - failed;
    return `<tr>
      <td><div class="monitor-name"><span class="type-icon ${monitor.kind}">${icon(monitor.kind === "ping" ? "activity" : "globe")}</span><span>
      <button class="monitor-link" type="button" data-detail="${monitor.id}" title="${escape(monitor.name)}">${escape(monitor.name)}</button>
      <span class="monitor-target" title="${escape(monitor.target)}">${escape(monitor.target)}</span></span></div></td>
      <td><span class="type-tag">${kindLabel[monitor.kind]}</span></td>
      <td>${pill(statusOf(monitor))}</td>
      <td class="latency">${latencyLabel(monitor.latency)}</td>
      <td><span class="history" role="img" aria-label="${passing} successful, ${failed} failed, ${errors} check errors">${history}</span></td>
      <td><button class="icon-button" type="button" data-detail="${monitor.id}" aria-label="View ${escape(monitor.name)}">${icon("chevron")}</button></td>
    </tr>`;
  }).join(""));
}

function renderIncidents(incidents) {
  html($("#incident-rows"), incidents.length ? incidents.map((incident) => `
    <div class="incident-row">
      <div><button type="button" class="monitor-link" data-detail="${incident.monitor_id}">${escape(incident.name)}</button>
      <p>${incident.source === "uptimerobot" ? "UptimeRobot · " : ""}${escape(incident.reason)} · Opened ${escape(timestamp(incident.opened_at))}</p>
      ${incident.resolved_at ? `<p>Recovered ${escape(timestamp(incident.resolved_at))}</p>` : ""}</div>
      ${incident.resolved_at ? '<span class="status-pill up"><i class="dot up"></i>Recovered</span>'
        : incident.source === "uptimerobot" ? '<span class="status-pill">No recovery in source history</span>'
        : '<span class="status-pill down"><i class="dot down"></i>Open</span>'}
    </div>`).join("") : '<div class="empty"><strong>No incidents recorded</strong>Failed checks will appear here.</div>');
}

async function loadMonitorPage() {
  const id = profileId;
  if (id === null || id < 1 || !live?.monitors.some((monitor) => monitor.id === id)) return;
  const token = ++profileRequest;
  try {
    const result = await api(`monitors/${id}/details`);
    if (token !== profileRequest) return;
    profile = result;
    profileError = false;
  } catch {
    if (token !== profileRequest) return;
    profileError = true;
  }
  if (view === "profile") renderMonitorPage(data());
}

function outageDuration(seconds) {
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`;
  return `${Math.floor(seconds / 86400)}d ${Math.floor(seconds / 3600) % 24}h`;
}

function renderMonitorPage(current) {
  const monitor = publicToken ? profile?.monitor : current.monitors.find((item) => item.id === profileId);
  const message = $("#monitor-page-message");
  message.hidden = Boolean(monitor);
  $("#monitor-page-content").hidden = !monitor;
  $("#manage-monitor").hidden = Boolean(publicToken) || !monitor || monitor.id < 0;
  $("#share-monitor").hidden = !live?.signed_in || !monitor || monitor.id < 0;
  $("#monitor-checks-panel").hidden = Boolean(publicToken);
  if (!monitor) {
    if (publicToken) {
      $("#page-title").textContent = "Monitor status";
      $("#page-subtitle").textContent = "";
    }
    message.textContent = publicToken ? profileError ? "This status link is unavailable." : "Loading status…"
      : live ? "This monitor could not be found." : "Waiting for the monitor list.";
    return;
  }
  $("#page-title").textContent = monitor.name;
  $("#page-subtitle").textContent = publicToken ? `${kindLabel[monitor.kind]} monitor`
    : [kindLabel[monitor.kind], monitor.target, monitor.options?.group].filter(Boolean).join(" · ");
  $("#custom-report").hidden = Boolean(publicToken) || monitor.id < 1;
  const hourly = profile?.hourly ?? [];
  const latest = Math.floor(Date.now() / 1000 / hour) * hour;
  const byHour = new Map(hourly.map((item) => [item.hour, item]));
  const bars = Array.from({length: 24}, (_, index) => {
    const time = latest - (23 - index) * hour;
    const item = byHour.get(time);
    const status = item ? item.up === item.total ? "up" : "down" : "pending";
    const description = item ? `${item.up} of ${item.total} checks passed` : "No checks";
    return `<i class="history-bar ${status}" title="${escape(timestamp(time))} · ${description}" aria-hidden="true"></i>`;
  }).join("");
  const windows = [[24, "24 hours"], [168, "7 days"], [720, "30 days"]];
  const uptimeCards = windows.map(([hours, label]) => {
    const point = profile?.windows[hours];
    const uptime = point?.uptime == null ? "—" : `${(point.uptime * 100).toFixed(2)}%`;
    return `<div class="stat"><div class="stat-top">Uptime · ${label}</div><div class="stat-value">${uptime}</div>
      <div class="stat-foot">${point?.total ? `${point.total.toLocaleString()} live checks` : "No live checks in this period"}</div>
      ${point ? `<div class="stat-foot">${point.incident_count} live incidents · ${outageDuration(point.downtime_seconds)} down</div>` : ""}
      ${hours === 24 ? `<div class="history monitor-hours" role="img" aria-label="24 hourly check results">${bars}</div>` : ""}</div>`;
  }).join("");
  html($("#monitor-stats"), `
    <div class="stat monitor-current"><div class="stat-top">Current status</div><div class="monitor-current-status">${pill(statusOf(monitor))}</div>
    <div class="stat-foot">${escape(monitor.message ?? "")}</div>
    ${profile?.status_since && statusOf(monitor) !== "maintenance" ? `<div class="stat-foot">Observed for ${outageDuration(Math.max(0, Math.floor(Date.now() / 1000) - profile.status_since))}</div>` : ""}
    <div class="monitor-last"><strong>Last check</strong> ${escape(timestamp(monitor.checked_at))} <span>· Every ${intervalLabel(monitor.interval)}</span></div></div>
    ${uptimeCards}`);
  html($("#monitor-insights"), `
    <div><strong>Monitoring location</strong><span>PeakNet server</span></div>
    <div><strong>Mean time between outages</strong><span>${profile?.mtbf_seconds == null ? "Fewer than two live outages in 30 days" : `${outageDuration(Math.round(profile.mtbf_seconds))} · last 30 days`}</span></div>
    ${!publicToken && monitor.options?.maintenance_end > Date.now() / 1000
      ? `<div><strong>Maintenance window</strong><span>${escape(timestamp(monitor.options.maintenance_start))} – ${escape(timestamp(monitor.options.maintenance_end))}</span></div>` : ""}
    ${profile?.notification_email !== undefined ? `<div><strong>Alert recipient</strong><span>${escape(
      monitor.options?.alert_mode === "off" ? "Email alerts off"
        : monitor.options?.alert_mode === "custom" ? monitor.options.alert_email : profile.notification_email || "Email alerts off"
    )}</span></div>` : ""}
  `);
  drawChart(profileRange === 1 ? profile?.minute ?? [] : hourly, profileRange, "monitor-");
  $("#monitor-chart-empty").textContent = profileError ? "Could not load monitor statistics."
    : !profile && monitor.id > 0 ? "Loading response times…" : "No successful response-time samples in this period.";
  const stats = profile?.windows[profileRange];
  html($("#monitor-latency-summary"), [["Average", "average"], ["Minimum", "minimum"], ["Maximum", "maximum"]].map(([label, key]) =>
    `<div><strong>${latencyLabel(stats?.[key] == null ? null : Math.round(stats[key]))}</strong><span>${label}</span></div>`
  ).join(""));
  const incidents = profile?.incidents ?? current.incidents.filter((row) => row.monitor_id === monitor.id);
  $("#export-incidents").hidden = Boolean(publicToken) || !incidents.length || monitor.id < 1;
  html($("#monitor-incidents"), incidents.length ? incidents.map((row) => {
    const imported = row.source === "uptimerobot";
    const state = row.resolved_at ? "Recovered" : imported ? "Recovery unavailable" : "Open";
    const duration = row.resolved_at ? outageDuration(Math.max(0, row.resolved_at - row.opened_at)) : "—";
    return `<div class="incident-row monitor-incident"><div><strong>${escape(row.reason)}</strong>
      <p>${imported ? "UptimeRobot" : "PeakNet"} · ${escape(timestamp(row.opened_at))}</p></div>
      <span class="monitor-incident-duration">${duration}</span>
      <span class="status-pill ${row.resolved_at ? "up" : imported ? "" : "down"}">${state}</span></div>`;
  }).join("") : '<div class="empty">No incidents recorded for this monitor.</div>');
  html($("#monitor-checks"), monitor.history?.length ? `<ul class="detail-history monitor-check-history">${monitor.history.slice(-10).reverse().map((check) =>
    `<li><i class="dot ${check.status}"></i><span>${escape(timestamp(check.checked_at))} · ${escape(check.message)}</span><span>${latencyLabel(check.latency)}</span></li>`
  ).join("")}</ul>` : '<div class="empty">No checks have completed yet.</div>');
}

function render() {
  const current = data();
  $("#demo-toggle").hidden = live === null || live.monitors.length > 0;
  $("#demo-action").textContent = inSample() ? "Switch to live workspace" : "Show sample dashboard";
  $("#demo-toggle").querySelector("strong").textContent = inSample() ? "Sample data" : "Live workspace";
  renderSummary(current);
  renderMonitors(current.monitors);
  renderIncidents(current.incidents);
  if (view === "profile") renderMonitorPage(current);
  if ($("#detail-dialog").open) {
    const monitor = current.monitors.find((item) => item.id === detailId);
    if (monitor) renderDetail(monitor);
    else $("#detail-dialog").close();
  }
}

function navigate() {
  const hash = location.hash.slice(1);
  const match = /^monitors\/(-?\d+)$/.exec(hash);
  const selected = match ? Number(match[1]) : null;
  if (selected !== profileId) {
    profileId = selected;
    $("#report-form").reset();
    $("#report-result").hidden = true;
    profile = null;
    profileError = false;
    profileRequest++;
  }
  view = match ? "profile" : Object.hasOwn(pages, hash) ? hash : "overview";
  const [title, subtitle] = pages[view] ?? ["Monitor", ""];
  $("#breadcrumb").textContent = $("#page-title").textContent = title;
  $("#page-subtitle").textContent = subtitle;
  $("#overview").hidden = view !== "overview";
  $("#inventory").hidden = view !== "overview" && view !== "monitors";
  $("#incidents").hidden = view !== "incidents";
  $("#monitor-page").hidden = view !== "profile";
  $("#add-monitor").hidden = view === "profile";
  $("#import-csv").hidden = view === "profile" || Boolean(live?.signed_in);
  $$("[data-view]").forEach((link) => {
    if (link.dataset.view === (view === "profile" ? "monitors" : view)) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  render();
  if (view === "profile") loadMonitorPage();
}

async function api(path, method = "GET", body) {
  const options = {method, signal: AbortSignal.timeout(12000)};
  if (method !== "GET") {
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(body ?? {});
  }
  const response = await fetch(`/api/${path}`, options);
  const result = await response.json();
  if (!response.ok) throw Object.assign(new Error(result.error ?? "Request failed."), {status: response.status});
  return result;
}

async function refresh() {
  const request = ++refreshId;
  try {
    const current = await api("dashboard");
    if (request !== refreshId) return;
    live = current;
    $("#open-admin").hidden = !current.signed_in;
    $("#import-csv").hidden = view === "profile" || Boolean(current.signed_in);
    if ($("#login-dialog").open) $("#login-dialog").close();
    $("#engine").className = "engine online";
    $("#engine-label").textContent = "Engine online";
    const version = $("#app-version");
    version.textContent = current.version ? `Version ${current.version}` : "Version unavailable";
    version.hidden = false;
    $("#page-error").hidden = true;
    render();
    if (view === "profile") loadMonitorPage();
  } catch (error) {
    if (request !== refreshId) return;
    if (error.status === 401) {
      live = null;
      profile = null;
      profileRequest++;
      render();
      $("#open-admin").hidden = true;
      for (const dialog of $$("dialog[open]")) {
        if (dialog.id !== "login-dialog") dialog.close();
      }
      if (!$("#login-dialog").open) {
        $("#login-request").reset();
        $("#login-verify").reset();
        $("#login-restart").click();
        $("#login-dialog").showModal();
      }
      return;
    }
    $("#engine").className = "engine offline";
    $("#engine-label").textContent = "Engine offline";
    $("#page-error").hidden = false;
    $("#page-error").textContent = localMonitors.length
      ? "Showing CSV monitors saved in this browser. Live checks require the monitoring engine."
      : "Could not reach the monitoring engine. Reconnecting automatically.";
  }
}

function notify(message, error = false) {
  const toast = $("#toast");
  clearTimeout(toastTimer);
  toast.textContent = message;
  toast.classList.toggle("error", error);
  toast.hidden = false;
  toastTimer = setTimeout(() => { toast.hidden = true; }, 5000);
}

const form = $("#monitor-form");

function updateKind() {
  const isPing = form.elements.kind.value === "ping";
  const target = form.elements.target;
  target.type = isPing ? "text" : "url";
  target.placeholder = isPing ? "router.example.net" : "https://example.com";
  $("#target-label").textContent = isPing ? "Hostname or IP address" : "URL";
  $("#target-help").textContent = isPing ? "PeakNet sends an ICMP echo request." : "Set custom HTTP checks in Advanced monitor settings.";
  $("#http-options").hidden = isPing;
}

function dateTimeInput(stamp) {
  if (!stamp) return "";
  const date = asTime(stamp);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function updateAlertFields() {
  const custom = form.elements.alert_mode.value === "custom";
  $("#monitor-email-field").hidden = !custom;
  form.elements.alert_email.required = custom;
}

function openForm(monitor) {
  form.reset();
  $("#advanced-monitor").open = false;
  editId = monitor?.id ?? null;
  $("#form-error").hidden = true;
  $("#monitor-dialog-title").textContent = monitor ? "Edit monitor" : "Add monitor";
  $("#monitor-dialog-subtitle").textContent = monitor ? "Update the check schedule and monitor settings." : "Choose what PeakNet should check.";
  $("#save-monitor").textContent = monitor ? "Save changes" : "Create monitor";
  $("#kind-field").disabled = Boolean(monitor);
  form.elements.target.readOnly = Boolean(monitor);
  const select = form.elements.interval;
  select.querySelector("[data-custom]")?.remove();
  if (monitor) {
    form.elements.kind.value = monitor.kind;
    form.elements.name.value = monitor.name;
    form.elements.target.value = monitor.target;
    if (![...select.options].some((option) => Number(option.value) === monitor.interval)) {
      const option = new Option(`Every ${intervalLabel(monitor.interval)}`, monitor.interval);
      option.dataset.custom = "true";
      select.add(option);
    }
    select.value = monitor.interval;
    for (const name of ["group", "timeout", "threshold", "http_status", "keyword", "alert_mode", "alert_email"]) {
      if (monitor.options?.[name] !== undefined) form.elements[name].value = monitor.options[name];
    }
    form.elements.redirects.checked = Boolean(monitor.options?.redirects);
    for (const name of ["maintenance_start", "maintenance_end"]) {
      form.elements[name].value = dateTimeInput(monitor.options?.[name]);
    }
  }
  updateKind();
  updateAlertFields();
  $("#monitor-dialog").showModal();
  form.elements.name.focus();
}

function renderDetail(monitor) {
  $("#detail-title").textContent = monitor.name;
  $("#detail-target").textContent = monitor.target;
  html($("#detail-body"), `
    <div class="detail-summary">${pill(statusOf(monitor))}<span class="type-tag">${kindLabel[monitor.kind]}</span><span class="latency">Every ${intervalLabel(monitor.interval)}</span></div>
    <strong>Latest check</strong><p class="detail-message">${escape(timestamp(monitor.checked_at))}${monitor.message ? ` · ${escape(monitor.message)}` : ""}${monitor.latency == null ? "" : ` · ${latencyLabel(monitor.latency)}`}</p>
    ${statusOf(monitor) === "confirming" ? `<p class="detail-message">PeakNet opens an incident after ${monitor.options?.threshold ?? 2} consecutive failed checks.</p>` : ""}
    <strong>Recent results</strong>
    ${monitor.history.length ? `<ul class="detail-history">${monitor.history.slice(-10).reverse().map((check) =>
      `<li><i class="dot ${check.status}"></i><span>${escape(timestamp(check.checked_at))} · ${escape(check.message)}</span><span>${latencyLabel(check.latency)}</span></li>`
    ).join("")}</ul>` : '<p class="detail-message">No checks have completed yet.</p>'}
    ${monitor.imported_latency?.length ? `
      <p class="detail-message"><strong>UptimeRobot response times</strong></p>
      <ul class="detail-history">${monitor.imported_latency.map((check) =>
        `<li><i class="dot"></i><span>${escape(timestamp(check.checked_at))}</span><span>${latencyLabel(check.latency)}</span></li>`
      ).join("")}</ul>` : ""}
    ${monitor.csv ? '<p class="detail-message">Imported CSV monitor. The monitoring engine is offline.</p>'
      : monitor.id < 0 ? '<p class="detail-message">Sample monitor. Add your own monitor to run live checks.</p>' : ""}
  `);
  html($("#detail-actions"), monitor.id < 0
    ? '<button type="button" class="button secondary" data-close>Close</button>'
    : `<button type="button" class="button secondary" data-action="delete">Delete</button>
       <button type="button" class="button secondary" data-action="edit">Edit</button>
       <button type="button" class="button secondary" data-action="pause">${monitor.paused ? "Resume" : "Pause"}</button>
       <button type="button" class="button primary" data-action="check" ${["paused", "maintenance"].includes(statusOf(monitor)) ? "disabled" : ""}>Check now</button>`);
}

function openDetail(id) {
  const monitor = data().monitors.find((item) => item.id === id);
  if (!monitor) return;
  detailId = id;
  $("#detail-error").hidden = true;
  renderDetail(monitor);
  $("#detail-dialog").showModal();
}

form.addEventListener("change", (event) => {
  if (event.target.name === "kind") updateKind();
  if (event.target.name === "alert_mode") updateAlertFields();
});
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const save = $("#save-monitor");
  save.disabled = true;
  $("#form-error").hidden = true;
  const payload = {name: form.elements.name.value, interval: Number(form.elements.interval.value)};
  payload.options = {};
  for (const name of ["group", "http_status", "keyword", "alert_mode", "alert_email"]) {
    payload.options[name] = form.elements[name].value;
  }
  for (const name of ["timeout", "threshold"]) payload.options[name] = Number(form.elements[name].value);
  for (const name of ["maintenance_start", "maintenance_end"]) {
    const value = form.elements[name].value;
    payload.options[name] = value ? Math.floor(new Date(value).getTime() / 1000) : 0;
  }
  payload.options.redirects = form.elements.redirects.checked;
  const updating = editId !== null;
  try {
    if (updating) await api(`monitors/${editId}`, "PATCH", payload);
    else {
      await api("monitors", "POST", {...payload, kind: form.elements.kind.value, target: form.elements.target.value});
      showSample = false;
      localStorage.setItem("peaknet-sample", "off");
      $("#search").value = "";
      $('[data-filter="all"]').click();
      if (view === "incidents") location.hash = "monitors";
    }
    $("#monitor-dialog").close();
    notify(updating ? "Monitor updated." : "Monitor created. First check queued.");
    await refresh();
  } catch (error) {
    $("#form-error").textContent = error.message;
    $("#form-error").hidden = false;
  } finally {
    save.disabled = false;
  }
});

$("#detail-actions").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const monitor = data().monitors.find((item) => item.id === detailId);
  if (!monitor) return;
  const action = button.dataset.action;
  if (action === "edit") {
    $("#detail-dialog").close();
    openForm(monitor);
  } else if (action === "delete") {
    deleteId = monitor.id;
    $("#detail-dialog").close();
    $("#delete-description").textContent = `Delete ${monitor.name} and its recorded checks and incidents?`;
    $("#delete-dialog").showModal();
    $("#delete-dialog [data-close]").focus();
  } else {
    button.disabled = true;
    $("#detail-error").hidden = true;
    try {
      if (action === "pause") {
        await api(`monitors/${monitor.id}`, "PATCH", {paused: !monitor.paused});
        notify(monitor.paused ? "Monitor resumed." : "Monitor paused.");
      } else {
        await api(`monitors/${monitor.id}/check`, "POST");
        notify("Check queued.");
      }
      await refresh();
    } catch (error) {
      $("#detail-error").textContent = error.message;
      $("#detail-error").hidden = false;
    } finally {
      button.disabled = false;
    }
  }
});

$("#confirm-delete").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await api(`monitors/${deleteId}`, "DELETE");
    $("#delete-dialog").close();
    notify("Monitor deleted.");
    await refresh();
  } catch (error) {
    $("#delete-dialog").close();
    notify(error.message, true);
  } finally {
    button.disabled = false;
  }
});

document.addEventListener("click", (event) => {
  const closer = event.target.closest("[data-close]");
  if (closer) closer.closest("dialog").close();
  const detail = event.target.closest("[data-detail]");
  if (detail) location.hash = `monitors/${detail.dataset.detail}`;
});

$("#manage-monitor").addEventListener("click", () => openDetail(profileId));

$("#report-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = profileId;
  const values = new FormData(event.currentTarget);
  const start = new Date(`${values.get("start")}T00:00:00`);
  const end = new Date(`${values.get("end")}T00:00:00`);
  end.setDate(end.getDate() + 1);
  const output = $("#report-result");
  output.hidden = false;
  output.textContent = "Loading report…";
  try {
    const query = new URLSearchParams({start: Math.floor(start / 1000), end: Math.floor(end / 1000)});
    const result = await api(`monitors/${id}/report?${query}`);
    if (profileId !== id) return;
    const uptime = result.uptime == null ? "No live checks" : `${(result.uptime * 100).toFixed(2)}% uptime · ${result.total.toLocaleString()} checks`;
    output.textContent = `${uptime} · ${result.incident_count} live incidents · ${outageDuration(result.downtime_seconds)} down`;
  } catch (error) {
    if (profileId === id) output.textContent = error.message;
  }
});

$("#export-incidents").addEventListener("click", () => {
  if (publicToken) return;
  const rows = profile?.incidents ?? data().incidents.filter((row) => row.monitor_id === profileId);
  const utc = (stamp) => stamp ? asTime(stamp).toISOString() : "";
  downloadCsv("peaknet-incidents.csv", [
    ["source", "started_at_utc", "recovered_at_utc", "duration_seconds", "reason"],
    ...rows.map((row) => [
      row.source, utc(row.opened_at), utc(row.resolved_at),
      row.resolved_at ? Math.max(0, row.resolved_at - row.opened_at) : "", row.reason,
    ]),
  ]);
});

let shareId = null;
function showShare(path) {
  const exists = Boolean(path);
  $("#share-field").hidden = !exists;
  $("#copy-share").hidden = !exists;
  $("#revoke-share").hidden = !exists;
  $("#create-share").hidden = exists;
  $("#share-url").value = path ? new URL(path, location.origin).href : "";
}
$("#share-monitor").addEventListener("click", async () => {
  const button = $("#share-monitor");
  const selected = profileId;
  button.disabled = true;
  try {
    const result = await api(`monitors/${selected}/share`);
    if (profileId !== selected) return;
    shareId = selected;
    $("#share-message").textContent = "";
    showShare(result.path);
    $("#share-dialog").showModal();
  } catch (error) {
    notify(error.message, true);
  } finally {
    button.disabled = false;
  }
});
for (const [id, method] of [["create-share", "POST"], ["revoke-share", "DELETE"]]) {
  $(`#${id}`).addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const result = await api(`monitors/${shareId}/share`, method);
      showShare(result.path);
      $("#share-message").textContent = result.path ? "Client link created." : "The old link no longer works.";
    } catch (error) {
      $("#share-message").textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}
$("#copy-share").addEventListener("click", async () => {
  const input = $("#share-url");
  try {
    await navigator.clipboard.writeText(input.value);
    $("#share-message").textContent = "Client link copied.";
  } catch {
    input.select();
    $("#share-message").textContent = "Copy the selected link.";
  }
});

$("#login-dialog").addEventListener("cancel", (event) => event.preventDefault());

$("#open-admin").addEventListener("click", () => $("#admin-dialog").showModal());
$("#admin-import").addEventListener("click", () => {
  $("#admin-dialog").close();
  $("#csv-file").click();
});
function downloadCsv(filename, rows) {
  const encode = (value) => {
    const str = String(value ?? "");
    const safe = /^\s*[=+@-]/.test(str) ? "'" + str : str;
    return '"' + safe.replaceAll('"', '""') + '"';
  };
  const download = URL.createObjectURL(new Blob(
    ["\uFEFF", rows.map((row) => row.map(encode).join(",")).join("\r\n"), "\r\n"], {type: "text/csv"}
  ));
  const link = document.createElement("a");
  link.href = download;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(download), 1000);
}
$("#admin-export").addEventListener("click", async () => {
  try {
    const {monitors} = await api("dashboard");
    if (!monitors.length) throw new Error("There are no monitors to export.");
    downloadCsv("peaknet-monitors.csv", [["name", "type", "target", "interval_seconds", "paused"], ...monitors.map((monitor) =>
      [monitor.name, monitor.kind, monitor.target, monitor.interval, Boolean(monitor.paused)])]);
    $("#admin-dialog").close();
    notify("Monitor CSV exported.");
  } catch (error) {
    $("#admin-dialog").close();
    notify(error.message, true);
  }
});
$("#admin-check-all").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const {queued} = await api("admin/check-all", "POST");
    $("#admin-dialog").close();
    notify(`Queued checks for ${queued} active monitors.`);
  } catch (error) {
    $("#admin-dialog").close();
    notify(error.message, true);
  } finally {
    button.disabled = false;
  }
});
$("#admin-system").addEventListener("click", async () => {
  try {
    const status = await api("admin/status");
    const details = [
      ["Monitors", status.monitors], ["Active", status.active], ["Latest recorded check", timestamp(status.last_check)],
      ["Open live incidents", status.incidents], ["Email alerts", status.email_enabled ? "Enabled" : "Disabled"],
      ["Queued emails", status.queued_emails],
    ];
    html($("#system-status"), details.map(([key, value]) => `<div><dt>${key}</dt><dd>${escape(value)}</dd></div>`).join(""));
    $("#admin-dialog").close();
    if (!$("#system-dialog").open) $("#system-dialog").showModal();
  } catch (error) {
    $("#admin-dialog").close();
    notify(error.message, true);
  }
});
$("#login-restart").addEventListener("click", () => {
  $("#login-request").hidden = false;
  $("#login-verify").hidden = true;
  $("#login-message").textContent = "";
  $("#login-request").elements.email.focus();
});
for (const [id, endpoint, field] of [
  ["login-request", "auth/request", "email"], ["login-verify", "auth/verify", "code"],
]) {
  $(`#${id}`).addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('[type="submit"]');
    button.disabled = true;
    $("#login-message").textContent = "";
    try {
      await api(endpoint, "POST", {[field]: form.elements[field].value.trim()});
      if (field === "email") {
        form.hidden = true;
        $("#login-verify").hidden = false;
        $("#login-verify").elements.code.focus();
        $("#login-message").textContent = "If this address is allowed, check your inbox for the code.";
      } else await refresh();
    } catch (error) {
      $("#login-message").textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}
$("#sign-out").addEventListener("click", async () => {
  try {
    await api("auth/logout", "POST");
    await refresh();
  } catch (error) {
    notify(error.message, true);
  }
});
$("#email-settings").addEventListener("click", async () => {
  $("#admin-dialog").close();
  try {
    const settings = await api("settings/email");
    $("#email-form").elements.recipient.value = settings.recipient;
    $("#email-message").textContent = settings.configured ? "" : "SMTP2GO credentials are missing.";
    if (!$("#email-dialog").open) $("#email-dialog").showModal();
  } catch (error) {
    notify(error.message, true);
  }
});
$("#email-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("settings/email", "POST", {recipient: event.currentTarget.elements.recipient.value.trim()});
    $("#email-dialog").close();
    notify("Email settings saved.");
  } catch (error) {
    $("#email-message").textContent = error.message;
  }
});
$("#add-monitor").addEventListener("click", () => openForm());

function parseMonitorCsv(text) {
  const records = [];
  let record = [];
  let field = "";
  let quoted = false;
  let closed = false;
  const input = text.replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n") + "\n";
  for (let index = 0; index < input.length; index++) {
    const char = input[index];
    if (quoted) {
      if (char !== '"') field += char;
      else if (input[index + 1] === '"') {
        field += '"';
        index++;
      } else {
        quoted = false;
        closed = true;
      }
    } else if (char === "," || char === "\n") {
      record.push(field);
      field = "";
      closed = false;
      if (char === "\n") {
        if (record.some((value) => value.trim())) records.push(record);
        record = [];
      }
    } else if (closed) throw new Error("Unexpected text after a quoted CSV field.");
    else if (char === '"') {
      if (field) throw new Error("Unexpected quote in a CSV field.");
      quoted = true;
    } else field += char;
  }
  if (quoted) throw new Error("A quoted CSV field is missing its closing quote.");
  const columns = records.shift()?.map((column) => column.trim().toLowerCase());
  const keys = ["name", "type", "target", "interval_seconds", "paused"];
  if (!columns || keys.some((key) => !columns.includes(key)) || new Set(columns).size !== columns.length) {
    throw new Error("CSV headers must include name, type, target, interval_seconds, and paused.");
  }
  if (!records.length || records.length > 250) throw new Error("Choose a CSV with 1–250 monitors.");
  return records.map((row, index) => {
    const [name, kind, target, seconds, flag] = keys.map((key) => row[columns.indexOf(key)]?.trim() ?? "");
    const interval = Number(seconds);
    const type = kind.toLowerCase();
    const paused = flag.toLowerCase();
    if (row.length !== columns.length || !name || name.length > 80 || !target || target.length > 2048
        || !["http", "ping"].includes(type) || !/^\d+$/.test(seconds) || interval < 15 || interval > 86400
        || !["true", "false"].includes(paused)) {
      throw new Error(`CSV record ${index + 2} has invalid monitor settings.`);
    }
    return {name, kind: type, target, interval, paused: paused === "true"};
  });
}

$("#import-csv").addEventListener("click", () => $("#csv-file").click());
$("#csv-file").addEventListener("change", async (event) => {
  const input = event.target;
  const file = input.files[0];
  if (!file) return;
  $("#import-csv").disabled = true;
  try {
    if (file.size > 512 * 1024) throw new Error("Choose a CSV file smaller than 512 KB.");
    const text = await file.text();
    const monitors = parseMonitorCsv(text);
    if (live) {
      const {created, skipped} = await api("monitors/import", "POST", {monitors});
      await refresh();
      notify(`Imported ${created} monitors. Skipped ${skipped} duplicates.`);
    } else {
      localStorage.setItem(csvStorage, text);
      localMonitors = monitors;
      $("#page-error").textContent = "Showing CSV monitors saved in this browser. Live checks require the monitoring engine.";
      $("#page-error").hidden = false;
      notify(`Loaded ${monitors.length} monitors in this browser.`);
    }
    $("#search").value = "";
    $('[data-filter="all"]').click();
    location.hash = "monitors";
    render();
  } catch (error) {
    notify(error.message, true);
  } finally {
    input.value = "";
    $("#import-csv").disabled = false;
  }
});
$("#search").addEventListener("input", () => renderMonitors(data().monitors));
$("#group-filter").addEventListener("change", () => renderMonitors(data().monitors));
$("#demo-toggle").addEventListener("click", () => {
  showSample = !showSample;
  localStorage.setItem("peaknet-sample", showSample ? "on" : "off");
  render();
});
$$("[data-filter]").forEach((button) => button.addEventListener("click", () => {
  filter = button.dataset.filter;
  $$("[data-filter]").forEach((other) => other.setAttribute("aria-pressed", String(other === button)));
  renderMonitors(data().monitors);
}));
$$("[data-range]").forEach((button) => button.addEventListener("click", () => {
  range = Number(button.dataset.range);
  $$("[data-range]").forEach((other) => other.setAttribute("aria-pressed", String(other === button)));
  $("#chart-tooltip").hidden = true;
  drawChart(data().hourly);
}));
$$("[data-monitor-range]").forEach((button) => button.addEventListener("click", () => {
  profileRange = Number(button.dataset.monitorRange);
  $$("[data-monitor-range]").forEach((other) => other.setAttribute("aria-pressed", String(other === button)));
  $("#monitor-chart-tooltip").hidden = true;
  renderMonitorPage(data());
}));

for (const prefix of ["", "monitor-"]) {
  const canvas = $(`#${prefix}chart`);
  const tooltip = $(`#${prefix}chart-tooltip`);
  canvas.addEventListener("pointermove", (event) => {
    const points = prefix ? profilePoints : chartPoints;
    if (!points.length) return;
    const distance = (point) => Math.abs(point.x - event.offsetX);
    const nearest = points.reduce((closest, point) => distance(point) < distance(closest) ? point : closest);
    tooltip.hidden = distance(nearest) > 24;
    tooltip.textContent = `${timestamp(nearest.time)} · ${Math.round(nearest.value)} ms`;
  });
  canvas.addEventListener("pointerleave", () => { tooltip.hidden = true; });
}
new ResizeObserver(() => {
  if (view === "overview") drawChart(data().hourly);
}).observe($("#chart"));
new ResizeObserver(() => {
  if (view === "profile") drawChart((profileRange === 1 ? profile?.minute : profile?.hourly) ?? [], profileRange, "monitor-");
}).observe($("#monitor-chart"));

async function refreshShared() {
  try {
    profile = await api(`s/${publicToken}`);
    profileError = false;
  } catch {
    profile = null;
    profileError = true;
  }
  renderMonitorPage(blank);
}

if (publicToken) {
  document.body.classList.add("shared-view");
  $("#breadcrumb").textContent = "Shared status";
  $("#page-title").textContent = "Monitor status";
  $("#page-subtitle").textContent = "";
  $("#topbar-status").hidden = true;
  $("#overview").hidden = true;
  $("#inventory").hidden = true;
  $("#workspace-actions").hidden = true;
  $("#monitor-page").hidden = false;
  view = "profile";
  renderMonitorPage(blank);
  refreshShared();
  setInterval(refreshShared, 30000);
} else {
  window.addEventListener("hashchange", navigate);
  navigate();
  refresh();
  setInterval(refresh, 4000);
}
