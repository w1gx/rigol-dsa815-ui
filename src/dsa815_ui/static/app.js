/* Rigol DSA815 Web UI — client side */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

// --------------------------------------------------------------- theme
let theme = readTheme();
function readTheme() {
  const cs = getComputedStyle(document.documentElement);
  const v = (n) => cs.getPropertyValue(n).trim();
  const seq = v("--seq").split(",").map((s) => s.trim());
  return {
    surface: v("--surface-1"), ink: v("--text-primary"), ink2: v("--text-secondary"),
    grid: v("--grid"), axis: v("--axis"), s1: v("--series-1"), s2: v("--series-2"), s3: v("--series-3"),
    critical: v("--critical"), band: v("--band"),
    seq: seq.map((c, i) => [i / (seq.length - 1), c]),
  };
}
matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => {
  theme = readTheme();
  renderSpectrum(); renderWaterfall(true); renderHistory(true);
});

// --------------------------------------------------------------- formatting
function fmtFreq(hz, digits = 7) {
  if (hz == null || isNaN(hz)) return "–";
  const a = Math.abs(hz);
  const units = [[1e9, "GHz"], [1e6, "MHz"], [1e3, "kHz"]];
  for (const [d, u] of units) if (a >= d) return `${+(hz / d).toPrecision(digits)} ${u}`;
  return `${+hz.toPrecision(digits)} Hz`;
}
function fmtTime(s) {
  if (s == null || isNaN(s)) return "–";
  if (s >= 1) return `${+s.toPrecision(5)} s`;
  if (s >= 1e-3) return `${+(s * 1e3).toPrecision(5)} ms`;
  return `${+(s * 1e6).toPrecision(5)} us`;
}
// Sweep time with a fixed number of decimals per unit, so the top bar does not jitter.
function fmtSwt(s) {
  if (s == null || isNaN(s)) return "–";
  if (s >= 1) return `${s.toFixed(3)} s`;
  if (s >= 1e-3) return `${(s * 1e3).toFixed(1)} ms`;
  return `${(s * 1e6).toFixed(0)} µs`;
}
// Bandwidths come in 1-3-10 steps, so whole numbers in the matching unit suffice.
function fmtBw(hz) {
  if (hz == null || isNaN(hz)) return "–";
  const [div, unit] = hz >= 1e6 ? [1e6, "MHz"] : hz >= 1e3 ? [1e3, "kHz"] : [1, "Hz"];
  const v = hz / div;
  return `${Number.isInteger(Math.round(v * 10) / 10) ? v.toFixed(0) : v.toFixed(1)} ${unit}`;
}
const fmtDbm = (v) => (v == null || isNaN(v) ? "–" : `${v.toFixed(2)} dBm`);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// --------------------------------------------------------------- api
async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(url, opt);
  const text = await r.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!r.ok) {
    let msg = data && data.detail !== undefined ? data.detail : text || r.statusText;
    if (Array.isArray(msg)) msg = msg.map((e) => `${(e.loc || []).slice(1).join(".")}: ${e.msg}`).join("; ");
    throw new Error(msg);
  }
  return data;
}

let toastTimer;
function toast(msg, ok = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.toggle("ok", ok);
  t.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), ok ? 2500 : 6000);
}
async function run(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg, true); return r; }
  catch (e) { toast(e.message); return undefined; }
}

// --------------------------------------------------------------- state
const state = {
  status: null,
  trace: null,
  wf: { rows: [], times: [], key: null, dirty: false },
  history: [],
  historyDirty: false,
  events: [],
  unseen: 0,
  tab: "waterfall",
  settingsLoaded: false,
};
const WF_ROWS = 150;
const HIST_MAX = 3600;

// --------------------------------------------------------------- websocket
let ws;
function connectWS() {
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    switch (m.type) {
      case "status": handleStatus(m); break;
      case "trace": handleTrace(m); break;
      case "event": addEvent(m.event, true); break;
      case "events": state.events = []; $("#event-table").innerHTML = ""; m.events.forEach((e) => addEvent(e, false)); break;
      case "history": state.history = m.history; state.historyDirty = true; break;
    }
  };
  ws.onclose = () => {
    setPill(false, "Server offline", true);
    setTimeout(connectWS, 2000);
  };
}

// --------------------------------------------------------------- status
function setPill(on, text, err = false) {
  const p = $("#conn-pill");
  p.classList.toggle("on", on);
  p.classList.toggle("off", !on && !err);
  p.classList.toggle("err", err);
  $("#conn-text").textContent = text;
}

function handleStatus(s) {
  const prev = state.status;
  state.status = s;
  setPill(s.connected, s.connected ? `Connected ${s.host}:${s.port}` :
    (s.running && s.monitor.auto_reconnect ? "Reconnecting…" : "Disconnected"), !s.connected && !!s.last_error);
  $("#idn").textContent = s.connected ? s.idn : (s.last_error || "");
  $("#idn").title = $("#idn").textContent;
  $("#btn-disconnect").disabled = !s.connected;
  $("#btn-connect").textContent = s.connected ? "Reconnect" : "Connect";
  const runBtn = $("#btn-run");
  runBtn.disabled = !s.connected && !s.running;
  runBtn.textContent = s.running ? "■ Stop" : "▶ Run";
  runBtn.classList.toggle("running", s.running);
  $("#btn-single").disabled = !s.connected || s.running;
  $$(".settings button, #btn-peak-center, #btn-preset, #btn-marker-peak, #form-profile button, #form-console button")
    .forEach((b) => { b.disabled = !s.connected; });

  if (!prev) {
    fillForm($("#form-conn"), s);
    fillForm($("#form-acq"), s.acquisition);
    fillMonitor(s.monitor);
  }
  if (s.connected && (!prev || !prev.connected || !state.settingsLoaded)) loadSettings();
  if (!s.connected) state.settingsLoaded = false;
  $("#sweep-count").textContent = s.sweep_count;
}

function fillForm(form, data) {
  for (const [k, v] of Object.entries(data)) {
    const el = form.elements[k];
    if (!el || el === document.activeElement) continue;
    if (el.type === "checkbox") el.checked = !!v;
    else el.value = v ?? "";
    el.classList.remove("dirty");
  }
}

function fillMonitor(m) {
  const f = $("#form-mon");
  fillForm(f, { ...m, band_start: m.band_start != null ? fmtFreq(m.band_start) : "", band_stop: m.band_stop != null ? fmtFreq(m.band_stop) : "" });
}

// --------------------------------------------------------------- instrument settings
async function loadSettings() {
  const s = await run(() => api("GET", "/api/instrument/settings"));
  if (s) { fillSettings(s); state.settingsLoaded = true; }
}

function fillSettings(s) {
  for (const form of $$("form.settings")) {
    for (const el of form.elements) {
      if (!el.name || !(el.name in s) || el === document.activeElement) continue;
      const v = s[el.name];
      const unknown = v == null;  // the instrument did not answer this query
      el.disabled = unknown && (el.tagName === "SELECT" || el.type === "checkbox");
      el.title = unknown ? "Not reported by this instrument/firmware" : "";
      if (el.type === "checkbox") el.checked = !!v;
      else if (el.tagName === "SELECT") el.value = unknown ? "" : v;
      else if (el.dataset.kind === "freq") el.value = fmtFreq(v);
      else if (el.dataset.kind === "time") el.value = fmtTime(v);
      else el.value = v == null ? "" : +(+v).toFixed(2);
      el.classList.remove("dirty");
    }
  }
}

async function applySettings(values) {
  const r = await run(() => api("PUT", "/api/instrument/settings", values));
  if (!r) return;
  fillSettings(r.settings);
  if (r.errors && r.errors.length) toast(`Instrument: ${r.errors.join("; ")}`);
  else toast("Settings applied", true);
}

function dirtyValues(form) {
  const out = {};
  for (const el of form.elements) {
    if (el.name && el.classList.contains("dirty")) out[el.name] = el.type === "checkbox" ? el.checked : el.value.trim();
  }
  return out;
}

function setupSettingsForms() {
  const autoOf = { attenuation: "att_auto", rbw: "rbw_auto", vbw: "vbw_auto", sweep_time: "sweep_auto" };
  for (const form of $$("form.settings")) {
    form.addEventListener("input", (e) => {
      const el = e.target;
      if (el.type === "checkbox" || el.tagName === "SELECT") return;
      el.classList.add("dirty");
      const auto = autoOf[el.name] && form.elements[autoOf[el.name]];
      if (auto && auto.checked) { auto.checked = false; } // typing a manual value implies manual mode
    });
    // checkboxes and selects take effect immediately
    form.addEventListener("change", (e) => {
      const el = e.target;
      if (el.type === "checkbox") applySettings({ [el.name]: el.checked });
      else if (el.tagName === "SELECT") applySettings({ [el.name]: el.value });
    });
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      let v = dirtyValues(form);
      if (form.id === "form-freq") {
        if ("start" in v || "stop" in v) { delete v.center; delete v.span; }
      }
      if (!Object.keys(v).length) { toast("Nothing changed"); return; }
      applySettings(v);
    });
  }
}

// --------------------------------------------------------------- trace rendering
let rafPending = false;
function handleTrace(m) {
  if (!m.amps || !m.amps.length) return;
  state.trace = m;
  if (!rafPending) { rafPending = true; requestAnimationFrame(() => { rafPending = false; renderSpectrum(); }); }
  updateReadouts(m);
  pushWaterfall(m);
  if (m.monitor) {
    if (m.monitor.peak_dbm != null) {
      state.history.push({ t: m.t, peak_f: m.monitor.peak_f, peak_dbm: m.monitor.peak_dbm });
      if (state.history.length > HIST_MAX) state.history.splice(0, state.history.length - HIST_MAX);
      state.historyDirty = true;
    }
    $("#alarm-pill").classList.toggle("hidden", !m.monitor.alarm);
  }
  $("#sweep-count").textContent = m.sweep;
  $("#sweep-rate").textContent = m.rate ? `${m.rate.toFixed(1)}/s` : "–";
  $("#sweep-time").textContent = fmtSwt(m.sweep_time);
  $("#rbw").textContent = fmtBw(m.rbw);
  $("#vbw").textContent = fmtBw(m.vbw);
}

function xAxisOf(m) {
  const n = m.amps.length;
  const step = n > 1 ? (m.x_stop - m.x_start) / (n - 1) : 0;
  return Array.from({ length: n }, (_, i) => m.x_start + i * step);
}

function axisStyle(extra = {}) {
  return {
    gridcolor: theme.grid, linecolor: theme.axis, zeroline: false, color: theme.ink2,
    tickfont: { color: theme.ink2, size: 11 }, title: { font: { color: theme.ink2, size: 12 } }, ...extra,
  };
}
function baseLayout(extra = {}) {
  return {
    paper_bgcolor: theme.surface, plot_bgcolor: theme.surface,
    font: { family: 'system-ui, -apple-system, "Segoe UI", sans-serif', color: theme.ink2 },
    margin: { l: 60, r: 16, t: 10, b: 44 },
    hoverlabel: { bgcolor: theme.surface, bordercolor: theme.axis, font: { color: theme.ink } },
    ...extra,
  };
}
const plotConfig = { displaylogo: false, responsive: true, modeBarButtonsToRemove: ["lasso2d", "select2d"] };

function renderSpectrum() {
  const m = state.trace;
  if (!m) return;
  const x = xAxisOf(m);
  const zs = m.x_unit === "s";
  const xfmt = zs ? "%{x:.4s}s" : "%{x:.7s}Hz";
  const traces = [{
    x, y: m.amps, name: "Trace", type: "scattergl", mode: "lines",
    line: { color: theme.s1, width: 2 }, hovertemplate: `${xfmt}<br>%{y:.2f} dBm<extra>Trace</extra>`,
  }];
  if ($("#show-max").checked && m.max_hold) traces.push({
    x, y: m.max_hold, name: "Max hold", type: "scattergl", mode: "lines",
    line: { color: theme.s2, width: 1.5 }, hovertemplate: `${xfmt}<br>%{y:.2f} dBm<extra>Max hold</extra>`,
  });
  if ($("#show-min").checked && m.min_hold) traces.push({
    x, y: m.min_hold, name: "Min hold", type: "scattergl", mode: "lines",
    line: { color: theme.s3, width: 1.5 }, hovertemplate: `${xfmt}<br>%{y:.2f} dBm<extra>Min hold</extra>`,
  });
  if ($("#show-peaks").checked && m.peaks && m.peaks.length) traces.push({
    x: m.peaks.map((p) => p.x), y: m.peaks.map((p) => p.amp), name: "Peaks", type: "scatter",
    mode: "markers+text", cliponaxis: false,
    marker: { symbol: "triangle-down", size: 10, color: theme.ink, line: { color: theme.surface, width: 2 } },
    text: m.peaks.map((p, i) => `${i + 1}`), textposition: "top center", textfont: { color: theme.ink, size: 11 },
    hovertemplate: `Peak %{text}<br>${xfmt}<br>%{y:.2f} dBm<extra></extra>`, showlegend: false,
  });

  // Peak of each visible hold trace: marker + boxed label beside it
  const annotations = [];
  if ($("#show-peaks").checked) {
    const shown = traces.filter((t) => t.type === "scattergl").flatMap((t) => t.y);
    const yTop = $("#autoscale").checked || m.ref_level == null ? Math.max(...shown) : m.ref_level;
    const yBottom = $("#autoscale").checked || m.ref_level == null ? Math.min(...shown) : m.ref_level - 10 * m.scale_div;
    const fx = xFormatFor(m);
    const holds = [];
    if ($("#show-max").checked && m.max_hold) holds.push({ y: m.max_hold, name: "Max hold", color: theme.s2, side: 1, up: true });
    if ($("#show-min").checked && m.min_hold) holds.push({ y: m.min_hold, name: "Min hold", color: theme.s3, side: -1, up: false });
    for (const h of holds) {
      const lbl = holdPeakLabel(x, h, m, fx, yTop, yBottom);
      traces.push(lbl.marker);
      annotations.push(lbl.annotation);
    }
  }

  const shapes = [];
  const mon = m.monitor;
  if (mon && mon.enabled) {
    shapes.push({ type: "line", xref: "paper", x0: 0, x1: 1, y0: mon.threshold_dbm, y1: mon.threshold_dbm,
      line: { color: theme.critical, width: 1.5, dash: "dash" } });
    if (!zs && (mon.band_start != null || mon.band_stop != null)) {
      shapes.push({ type: "rect", yref: "paper", y0: 0, y1: 1, layer: "below", line: { width: 0 },
        x0: mon.band_start ?? m.x_start, x1: mon.band_stop ?? m.x_stop, fillcolor: theme.band });
    }
  }
  const auto = $("#autoscale").checked || m.ref_level == null;
  const yaxis = axisStyle({
    title: { text: "Amplitude (dBm)", font: { color: theme.ink2, size: 12 } },
    autorange: auto, range: auto ? undefined : [m.ref_level - 10 * m.scale_div, m.ref_level],
    dtick: auto ? undefined : m.scale_div,
  });
  const layout = baseLayout({
    uirevision: `${m.x_start}-${m.x_stop}-${auto}-${m.ref_level}-${m.scale_div}`,
    xaxis: axisStyle({
      title: { text: zs ? `Time (s) — zero span @ ${fmtFreq(m.center)}` : "Frequency", font: { color: theme.ink2, size: 12 } },
      exponentformat: "SI", ticksuffix: zs ? "s" : "Hz", range: [m.x_start, m.x_stop],
      showspikes: true, spikemode: "across", spikethickness: 1, spikecolor: theme.axis, spikedash: "solid",
    }),
    yaxis, shapes, hovermode: "x",
    showlegend: traces.filter((t) => t.showlegend !== false).length > 1,
    legend: { orientation: "h", x: 1, xanchor: "right", y: 1.0, yanchor: "bottom", font: { color: theme.ink2 } },
    margin: { l: 60, r: 16, t: 24, b: 44 },
  });
  if (mon && mon.enabled) {
    annotations.push({ xref: "paper", x: 0, xanchor: "left", y: mon.threshold_dbm, yanchor: "bottom",
      text: `Threshold ${mon.threshold_dbm.toFixed(1)} dBm`, showarrow: false, font: { color: theme.ink, size: 11 } });
  }
  layout.annotations = annotations;
  Plotly.react("spectrum", traces, layout, plotConfig);
}

/* Marker at the maximum of a hold trace plus a label box next to it. The box sits
   to the right (max hold) or left (min hold) and above/below, and flips inward
   near the plot edges so it stays visible. */
function holdPeakLabel(x, h, m, fx, yTop, yBottom) {
  let i = 0;
  for (let k = 1; k < h.y.length; k++) if (h.y[k] > h.y[i]) i = k;
  const px = x[i], py = h.y[i];
  const frac = (px - m.x_start) / ((m.x_stop - m.x_start) || 1);
  let ax = 75 * h.side;
  if (frac > 0.8) ax = -75; else if (frac < 0.2) ax = 75;
  const range = (yTop - yBottom) || 1;
  let ay = h.up ? -50 : 50;                                  // pixels; negative = above
  if (h.up && (yTop - py) < 0.3 * range) ay = 50;            // too close to the top: put it below
  if (!h.up && (py - yBottom) < 0.3 * range) ay = -50;       // too close to the bottom: put it above
  return {
    marker: {
      x: [px], y: [py], type: "scatter", mode: "markers", showlegend: false, cliponaxis: false,
      marker: { symbol: "diamond", size: 10, color: h.color, line: { color: theme.surface, width: 2 } },
      hovertemplate: `${h.name} peak<br>${fx(px)}<br>%{y:.2f} dBm<extra></extra>`,
    },
    annotation: {
      x: px, y: py, xref: "x", yref: "y", ax, ay, showarrow: true, arrowhead: 0, arrowwidth: 1,
      arrowcolor: h.color, standoff: 6, align: "left",
      text: `<b>${h.name} peak</b><br>${fx(px)}<br>${py.toFixed(2)} dBm`,
      font: { color: theme.ink, size: 11 }, bgcolor: theme.surface, opacity: 0.95,
      bordercolor: h.color, borderwidth: 1.5, borderpad: 4,
    },
  };
}

function updateReadouts(m) {
  const zs = m.x_unit === "s";
  const fx = xFormatFor(m);
  state.xfmt = fx;
  const top = m.peaks && m.peaks[0];
  const mon = m.monitor;
  if (mon && mon.in_band === false) {
    $("#peak-f").textContent = "band outside sweep";
    $("#peak-a").textContent = "–";
  } else {
    const pf = mon ? mon.peak_f : top && top.x;
    const pa = mon ? mon.peak_dbm : top && top.amp;
    $("#peak-f").textContent = zs ? fmtFreq(m.center) : fx(pf);
    $("#peak-a").textContent = fmtDbm(pa);
  }
  const rows = (m.peaks || []).map((p, i) =>
    `<tr><td>${i + 1}</td><td class="r">${fx(p.x)}</td><td class="r">${fmtDbm(p.amp)}</td><td class="r">${p.prominence.toFixed(1)} dB</td></tr>`);
  $("#peak-table").innerHTML = rows.join("") || '<tr><td colspan="4" class="muted">no peaks</td></tr>';
}

/* Fixed-format x readouts: unit and decimals depend only on the sweep (span and
   point spacing), never on the value itself, so live numbers don't change width. */
function xFormatFor(m) {
  const n = m.amps.length;
  const step = n > 1 ? Math.abs(m.x_stop - m.x_start) / (n - 1) : 0;
  if (m.x_unit === "s") {  // zero span: time in ms
    const dec = Math.min(6, Math.max(2, step > 0 ? Math.ceil(-Math.log10(step / 1e-3)) : 2));
    return (t) => (t == null || isNaN(t) ? "–" : `${(t * 1e3).toFixed(dec)} ms`);
  }
  const maxF = Math.max(Math.abs(m.x_start), Math.abs(m.x_stop));
  const [div, unit, minDec] = maxF >= 1e6 ? [1e6, "MHz", 3] : maxF >= 1e3 ? [1e3, "kHz", 3] : [1, "Hz", 1];
  const dec = Math.min(6, Math.max(minDec, step > 0 ? Math.ceil(-Math.log10(step / div)) : minDec));
  return (hz) => (hz == null || isNaN(hz) ? "–" : `${(hz / div).toFixed(dec)} ${unit}`);
}

// --------------------------------------------------------------- waterfall
function pushWaterfall(m) {
  const key = `${m.x_start}-${m.x_stop}-${m.amps.length}`;
  const wf = state.wf;
  if (wf.key !== key) { wf.rows = []; wf.times = []; wf.key = key; wf.x = xAxisOf(m); wf.zs = m.x_unit === "s"; }
  wf.rows.push(m.amps);
  wf.times.push(new Date(m.t * 1000));
  if (wf.rows.length > WF_ROWS) { wf.rows.shift(); wf.times.shift(); }
  wf.zmin = m.ref_level != null ? m.ref_level - 10 * m.scale_div : undefined;
  wf.zmax = m.ref_level ?? undefined;
  wf.dirty = true;
}

let lastWf = 0;
function renderWaterfall(force = false) {
  const wf = state.wf;
  if (state.tab !== "waterfall" || !wf.rows.length || (!wf.dirty && !force)) return;
  const now = performance.now();
  if (!force && now - lastWf < 300) return;
  lastWf = now;
  wf.dirty = false;
  const trace = {
    // Plotly.react compares data arrays by reference: pass fresh copies, or it sees "no change".
    type: "heatmap", x: wf.x, y: wf.times.slice(), z: wf.rows.slice(), colorscale: theme.seq,
    zmin: wf.zmin, zmax: wf.zmax, zauto: wf.zmin === undefined,
    colorbar: { title: { text: "dBm", font: { color: theme.ink2 } }, tickfont: { color: theme.ink2 }, thickness: 12, outlinewidth: 0 },
    hovertemplate: (wf.zs ? "%{x:.4s}s" : "%{x:.7s}Hz") + "<br>%{y|%H:%M:%S.%L}<br>%{z:.1f} dBm<extra></extra>",
  };
  wf.revision = (wf.revision || 0) + 1;
  Plotly.react("waterfall", [trace], baseLayout({
    uirevision: wf.key,
    datarevision: wf.revision,
    xaxis: axisStyle({ exponentformat: "SI", ticksuffix: wf.zs ? "s" : "Hz" }),
    yaxis: axisStyle({ type: "date", autorange: "reversed", tickformat: "%H:%M:%S" }),
    margin: { l: 70, r: 10, t: 10, b: 36 },
  }), plotConfig);
}

// --------------------------------------------------------------- peak history
let lastHist = 0;
function renderHistory(force = false) {
  if (state.tab !== "history" || (!state.historyDirty && !force)) return;
  const now = performance.now();
  if (!force && now - lastHist < 1000) return;
  lastHist = now;
  state.historyDirty = false;
  const h = state.history;
  const t = h.map((p) => new Date(p.t * 1000));
  const mon = state.status && state.status.monitor;
  const shapes = mon && mon.enabled ? [{ type: "line", xref: "paper", x0: 0, x1: 1, y0: mon.threshold_dbm, y1: mon.threshold_dbm,
    line: { color: theme.critical, width: 1.5, dash: "dash" } }] : [];
  Plotly.react("hist-level", [{
    x: t, y: h.map((p) => p.peak_dbm), type: "scattergl", mode: "lines", line: { color: theme.s1, width: 2 },
    hovertemplate: "%{x|%H:%M:%S}<br>%{y:.2f} dBm<extra></extra>",
  }], baseLayout({
    uirevision: "hist", shapes, hovermode: "x",
    title: { text: "Peak level (dBm)", font: { size: 12, color: theme.ink }, x: 0.01, y: 0.97 },
    xaxis: axisStyle({ type: "date", showspikes: true, spikemode: "across", spikethickness: 1, spikecolor: theme.axis }),
    yaxis: axisStyle({}), margin: { l: 60, r: 16, t: 26, b: 30 },
  }), plotConfig);
  Plotly.react("hist-freq", [{
    x: t, y: h.map((p) => p.peak_f), type: "scattergl", mode: "markers", marker: { color: theme.s1, size: 4 },
    hovertemplate: "%{x|%H:%M:%S}<br>%{y:.7s}Hz<extra></extra>",
  }], baseLayout({
    uirevision: "hist", hovermode: "x",
    title: { text: "Peak frequency", font: { size: 12, color: theme.ink }, x: 0.01, y: 0.97 },
    xaxis: axisStyle({ type: "date", showspikes: true, spikemode: "across", spikethickness: 1, spikecolor: theme.axis }),
    yaxis: axisStyle({ exponentformat: "SI", ticksuffix: "Hz" }), margin: { l: 60, r: 16, t: 26, b: 30 },
  }), plotConfig);
}
setInterval(() => { renderWaterfall(); renderHistory(); }, 250);

// --------------------------------------------------------------- events
function addEvent(ev, live) {
  state.events.push(ev);
  const tr = document.createElement("tr");
  const t = new Date(ev.time);
  tr.innerHTML = `<td>${t.toLocaleString()}</td><td class="ev-${esc(ev.kind)}">${esc(ev.kind.toUpperCase())}</td><td>${esc(ev.message)}</td>`;
  const tb = $("#event-table");
  tb.insertBefore(tr, tb.firstChild);
  while (tb.children.length > 500) tb.removeChild(tb.lastChild);
  if (live && state.tab !== "events") {
    state.unseen++;
    const b = $("#event-badge");
    b.textContent = state.unseen;
    b.classList.remove("hidden");
  }
}

// --------------------------------------------------------------- profiles
async function loadProfiles() {
  const list = await run(() => api("GET", "/api/profiles"));
  if (!list) return;
  const ul = $("#profile-list");
  ul.innerHTML = "";
  if (!list.length) { ul.innerHTML = '<li class="muted">no saved profiles</li>'; return; }
  for (const p of list) {
    const li = document.createElement("li");
    const s = p.settings || {};
    li.innerHTML = `<span class="name" title="${esc(p.name)}">${esc(p.name)}<br>
      <span class="meta">${fmtFreq(s.start)} – ${fmtFreq(s.stop)}, RBW ${fmtFreq(s.rbw)}</span></span>`;
    const apply = Object.assign(document.createElement("button"), { className: "small", textContent: "Apply" });
    apply.onclick = async () => {
      const r = await run(() => api("POST", `/api/profiles/${encodeURIComponent(p.name)}/apply`));
      if (r) { fillSettings(r.settings); toast(r.errors.length ? `Instrument: ${r.errors.join("; ")}` : `Profile “${p.name}” applied`, !r.errors.length); }
    };
    const del = Object.assign(document.createElement("button"), { className: "small danger", textContent: "✕", title: "Delete" });
    del.onclick = async () => {
      if (!confirm(`Delete profile “${p.name}”?`)) return;
      await run(() => api("DELETE", `/api/profiles/${encodeURIComponent(p.name)}`));
      loadProfiles();
    };
    li.append(apply, del);
    ul.appendChild(li);
  }
}

// --------------------------------------------------------------- console
const consoleHist = [];
let consoleIdx = 0;
function consoleLog(html) {
  const out = $("#console-out");
  out.insertAdjacentHTML("beforeend", html + "\n");
  out.scrollTop = out.scrollHeight;
}

// --------------------------------------------------------------- wiring
function wire() {
  $("#form-conn").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    const body = { host: f.host.value.trim(), port: +f.port.value, timeout: +f.timeout.value || 5 };
    $("#btn-connect").disabled = true;
    setPill(false, "Connecting…");
    await run(() => api("POST", "/api/connect", body), "Connected");
    $("#btn-connect").disabled = false;
  });
  $("#btn-disconnect").onclick = () => run(() => api("POST", "/api/disconnect"));

  $("#btn-run").onclick = () => run(() => api("PUT", "/api/acquisition", { running: !(state.status && state.status.running) }));
  $("#btn-single").onclick = async () => { const m = await run(() => api("POST", "/api/acquisition/single")); if (m) handleTrace(m); };
  $("#btn-preset").onclick = async () => {
    if (!confirm("Preset the instrument? All current settings will be reset.")) return;
    const s = await run(() => api("POST", "/api/instrument/preset"), "Instrument preset");
    if (s) fillSettings(s);
  };
  $("#btn-fullspan").onclick = () => applySettings({ start: 0, stop: 1.5e9 });
  $("#btn-peak-center").onclick = async () => {
    const s = await run(() => api("POST", "/api/instrument/peak-to-center"), "Peak moved to center");
    if (s) fillSettings(s);
  };
  $("#btn-marker-peak").onclick = async () => {
    const r = await run(() => api("GET", "/api/measure/peak"));
    if (r) {
      const fx = state.trace && state.trace.x_unit === "Hz" && state.xfmt || fmtFreq;
      $("#marker-peak").innerHTML = `<span>${esc(fx(r.freq))}</span><span>${esc(fmtDbm(r.amplitude_dbm))}</span>`;
    }
  };
  $("#btn-reset-hold").onclick = () => run(() => api("POST", "/api/trace/reset-hold"));
  for (const id of ["#show-max", "#show-min", "#show-peaks", "#autoscale"]) $(id).onchange = renderSpectrum;
  $("#dl-csv").onclick = $("#dl-html").onclick = (e) => { if (!state.trace) { e.preventDefault(); toast("No trace acquired yet"); } };

  $("#form-acq").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    const r = await run(() => api("PUT", "/api/acquisition", {
      interval: +f.interval.value, mode: f.mode.value,
      peak_count: +f.peak_count.value, peak_prominence_db: +f.peak_prominence_db.value,
    }), "Acquisition settings saved");
    if (r) fillForm(e.target, r);
  });

  $("#form-mon").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    const r = await run(() => api("PUT", "/api/monitor", {
      enabled: f.enabled.checked, threshold_dbm: +f.threshold_dbm.value, hysteresis_db: +f.hysteresis_db.value,
      band_start: f.band_start.value.trim() || null, band_stop: f.band_stop.value.trim() || null,
      auto_reconnect: f.auto_reconnect.checked, log_peaks: f.log_peaks.checked, log_traces: f.log_traces.checked,
      log_interval: +f.log_interval.value,
    }), "Monitoring settings saved");
    if (r) { fillMonitor(r); $("#mon-logdir").textContent = `Logs: ${r.log_dir}`; renderHistory(true); }
  });
  $("#form-mon").elements.enabled.addEventListener("change", () => $("#form-mon").requestSubmit());

  $("#form-profile").addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = e.target.elements.name.value.trim();
    if (await run(() => api("POST", `/api/profiles/${encodeURIComponent(name)}`), `Profile “${name}” saved`)) {
      e.target.reset();
      loadProfiles();
    }
  });

  $("#form-console").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = e.target.elements.command;
    const cmd = input.value.trim();
    if (!cmd) return;
    consoleHist.push(cmd); consoleIdx = consoleHist.length;
    input.value = "";
    consoleLog(`<span class="cmd">&gt; ${esc(cmd)}</span>`);
    try {
      const r = await api("POST", "/api/instrument/scpi", { command: cmd });
      if (r.reply != null) {
        const txt = r.reply.length > 4000 ? r.reply.slice(0, 4000) + ` … (${r.reply.length} chars)` : r.reply;
        consoleLog(esc(txt));
      } else if (r.errors && r.errors.length) consoleLog(`<span class="err">${esc(r.errors.join("\n"))}</span>`);
      else consoleLog('<span class="muted">ok</span>');
    } catch (err) { consoleLog(`<span class="err">${esc(err.message)}</span>`); }
  });
  $("#form-console").elements.command.addEventListener("keydown", (e) => {
    if (e.key === "ArrowUp" && consoleIdx > 0) { e.target.value = consoleHist[--consoleIdx]; e.preventDefault(); }
    if (e.key === "ArrowDown") { consoleIdx = Math.min(consoleHist.length, consoleIdx + 1); e.target.value = consoleHist[consoleIdx] || ""; e.preventDefault(); }
  });

  $("#btn-clear-events").onclick = async () => {
    await run(() => api("DELETE", "/api/monitor/events"));
    $("#event-table").innerHTML = ""; state.events = [];
  };

  for (const b of $$(".tabs button")) {
    b.onclick = () => {
      state.tab = b.dataset.tab;
      $$(".tabs button").forEach((x) => x.classList.toggle("active", x === b));
      $$(".tab").forEach((t) => t.classList.toggle("active", t.id === `tab-${state.tab}`));
      if (state.tab === "events") { state.unseen = 0; $("#event-badge").classList.add("hidden"); }
      if (state.tab === "waterfall") { renderWaterfall(true); Plotly.Plots.resize("waterfall"); }
      if (state.tab === "history") { renderHistory(true); Plotly.Plots.resize("hist-level"); Plotly.Plots.resize("hist-freq"); }
    };
  }
}

async function init() {
  wire();
  setupSettingsForms();
  Plotly.newPlot("spectrum", [], baseLayout({
    xaxis: axisStyle({ title: { text: "Frequency" }, exponentformat: "SI", ticksuffix: "Hz" }),
    yaxis: axisStyle({ title: { text: "Amplitude (dBm)" }, range: [-100, 0] }),
    annotations: [{ text: "Connect to the analyzer and press ▶ Run", showarrow: false, xref: "paper", yref: "paper",
      x: 0.5, y: 0.5, font: { color: theme.ink2, size: 14 } }],
  }), plotConfig);
  const mon = await run(() => api("GET", "/api/monitor"));
  if (mon) $("#mon-logdir").textContent = `Logs: ${mon.log_dir}`;
  loadProfiles();
  connectWS();
}
init();
