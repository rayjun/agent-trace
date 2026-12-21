/* agent-trace dashboard — zero-build SPA (decision D9).
   Everything rendered from the JSON API; all interpolated data escaped —
   traces carry untrusted agent output, innerHTML injection is a real risk. */
"use strict";

// Prefer the token in the page URL (that is how the user got here, and it
// survives a stale or broken injection), then the one the server injected.
// Relying on the injection alone meant a single bad `replace` at serve time
// turned the whole dashboard into `401 missing or invalid token`.
const TOKEN = new URLSearchParams(location.search).get("token")
  || window.__AGENTTRACE_TOKEN__ || "";
const app = document.getElementById("app");

function missingTokenNotice() {
  return `<div class="panel"><h1>no access token</h1>
    <p>This page was opened without one, so every API call would be refused.</p>
    <p class="dim">Open the URL printed by <code>agenttrace serve</code> — it ends in
    <code>?token=…</code> — or run <code>agenttrace serve --status</code> and add the
    token from the URL it reports to this page's address.</p></div>`;
}

async function api(path) {
  const sep = path.includes("?") ? "&" : "?";
  const res = await fetch(`/api/${path}${sep}token=${encodeURIComponent(TOKEN)}`);
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

async function readBatch(...paths) {
  const results = await Promise.allSettled(paths.map(api));
  return results.map(result => {
    if (result.status === "rejected") throw result.reason;
    return result.value;
  });
}

async function post(path, body) {
  const sep = path.includes("?") ? "&" : "?";
  const res = await fetch(`/api/${path}${sep}token=${encodeURIComponent(TOKEN)}`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body ?? {}),
  });
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
function fmtTs(ts) {
  if (!ts) return "—";
  const m = ts.match(/T(\d{2}:\d{2}:\d{2})\.(\d{3})Z$/);
  return m ? `${m[1]}.${m[2]}` : ts.slice(0, 19);
}
function fmtDay(ts) { return ts ? ts.slice(0, 10) : "—"; }
function fmtDur(ms) {
  if (ms == null) return "—";
  if (ms < 1000) return `${ms}ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
  const seconds = Math.round(ms / 1000);
  return `${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, "0")}s`;
}
function fmtTok(n) {
  if (n == null) return "—";
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}k`;
  return String(n);
}
function badge(status) {
  // The CSS class is the status itself; the visible text is the status too.
  // Deriving one from the other with a regex produced
  // class="badge no_signal">error< — the fix for no_signal, negated by the
  // renderer.
  return `<span class="badge ${esc(status)}">${esc(status)}</span>`;
}
function kindDot(kind) { return `<span class="kind-dot kind-${esc(kind)}"></span>`; }

/* ------------------------------------------------------------------ */
/* router                                                              */
/* ------------------------------------------------------------------ */

const routes = {
  worktree: renderRepository,
  review: renderWorkReview,
  overview: renderOverview,
  traces: renderTraces,
  trace: renderTraceDetail,
  sessions: renderSessions,
  session: renderSessionDetail,
  adapters: renderAdapters,
  datasets: renderDatasets,
  dataset: renderDatasetDetail,
  experiments: renderExperiments,
  experiment: renderExperimentDetail,
};

let currentRender = null; // re-invoked on SSE change events
let reviewRevision = 0;
let repositoryRevision = 0;
let repositoryRenderKey = "";

function renderGuard() {
  const route = currentRender, hash = location.hash;
  return () => route === currentRender && hash === location.hash;
}

function router() {
  const hash = location.hash || (window.__AGENTTRACE_WORKTREE__ ? "#/worktree" : "#/review");
  // The route is the part BEFORE the query. Splitting the whole hash on "/" made
  // `#/traces?agent=pi` a route name nobody has a renderer for, so the filter
  // silently fell through to the Overview page. A renderer that needs the query
  // reads `location.hash` itself.
  const parts = hash.slice(2).split("?")[0].split("/");
  const name = parts[0] || "overview";
  // DECODE the segment. A session is identified by a file PATH, so the route
  // holds percent-escapes; passing them through meant the API call escaped them
  // a second time (%2F -> %252F) and every session page 404'd. Trace ids are
  // hex and never showed it, which is why only this route was broken.
  const arg = decodeArg(parts[1]);
  document.querySelectorAll("#topbar nav a").forEach(a => {
    a.classList.toggle("active", a.dataset.route === name ||
      (a.dataset.route === "traces" && name === "trace"));
  });
  const fn = routes[name] || renderOverview;
  const view = fn === renderTraceDetail ? {} : undefined;
  const requestedHash = location.hash;
  let running = false, pending = false;
  const isCurrent = () => currentRender === render && location.hash === requestedHash;
  async function render() {
    if (!isCurrent()) return;
    if (running) { pending = true; return; }
    running = true;
    try {
      do {
        pending = false;
        try {
          await fn(arg, view);
        } catch (e) {
          if (!isCurrent()) return;
          // Say WHICH route failed and what it was given: a bare "error" gave no clue
          // that the id arriving here was still escaped.
          app.innerHTML = `<div class="panel"><h1>error</h1>
            <pre class="body">${esc(e.message)}</pre>
            <p class="dim">route ${esc(name)} — ${esc(String(arg))}</p></div>`;
        }
      } while (pending && isCurrent());
    } finally {
      running = false;
    }
  }
  currentRender = render;
  return render();
}

function decodeArg(raw) {
  if (!raw) return raw;
  try {
    return decodeURIComponent(raw);
  } catch (e) {
    return raw;      // a malformed escape is not worth turning into a blank page
  }
}

window.addEventListener("hashchange", router);

function pageOffset(params, pageSize) {
  const rawPage = params.get("page") || "";
  const offset = (Number(rawPage) - 1) * pageSize;
  return /^[1-9]\d*$/.test(rawPage) && Number.isSafeInteger(offset) ? offset : 0;
}

function pageNavigation({ page, hasNext, emptyMessage, label, href }) {
  if (page === 1 && !hasNext) return "";
  const link = (n, text) => `<a href="${esc(href(n))}">${text}</a>`;
  return `<nav class="list-pages" aria-label="${esc(label)}">
    ${emptyMessage ? `<span class="dim">${esc(emptyMessage)}</span> ${link(1, "First page")}` : `
      ${page > 1 ? link(page - 1, "Previous") : ""}
      ${hasNext ? link(page + 1, "Next") : ""}`}
  </nav>`;
}

/* ------------------------------------------------------------------ */
/* overview                                                            */
/* ------------------------------------------------------------------ */

async function renderOverview() {
  const isCurrent = renderGuard();
  const [ov, traces] = await readBatch("overview", "traces?limit=8");
  if (!isCurrent()) return;
  app.innerHTML = `
    <div class="cards">
      <div class="card"><div class="num">${ov.traces}</div><div class="lbl">traces</div></div>
      <div class="card"><div class="num">${ov.spans}</div><div class="lbl">spans</div></div>
      <div class="card ${ov.errors ? "err" : ""}"><div class="num">${ov.errors}</div><div class="lbl">failed spans</div></div>
      <div class="card"><div class="num">${ov.sessions}</div><div class="lbl">sessions</div></div>
      <div class="card"><div class="num">${fmtTok(ov.tokens.input)}</div><div class="lbl">input tokens</div></div>
      <div class="card"><div class="num">${fmtTok(ov.tokens.output)}</div><div class="lbl">output tokens</div></div>
      <div class="card"><div class="num">${fmtTok(ov.tokens.cache_read)}</div><div class="lbl">cache read</div></div>
      <div class="card"><div class="num">${fmtDur(ov.task_duration_ms.p95)}</div><div class="lbl">task p95</div></div>
    </div>
    <div class="panel">
      <h2>per adapter</h2>
      <table><thead><tr><th>adapter</th><th>traces</th><th>spans</th><th>errors</th><th>input tok</th><th>output tok</th></tr></thead>
      <tbody>${ov.per_agent.map(a => `
        <tr><td class="mono">${esc(a.adapter_id)}</td><td>${a.traces}</td><td>${a.spans}</td>
        <td>${a.errors || 0}</td><td>${fmtTok(a.in_tok)}</td><td>${fmtTok(a.out_tok)}</td></tr>`).join("")}
      </tbody></table>
    </div>
    <div class="panel">
      <h2>recent traces</h2>
      ${traceTable(traces.traces)}
    </div>`;
  bindTraceRows();
}

/* ------------------------------------------------------------------ */
/* traces                                                              */
/* ------------------------------------------------------------------ */

function traceRowHref({ trace_id, adapter_id, session_id }) {
  const q = new URLSearchParams({ agent: adapter_id });
  if (session_id === null) q.set("sessionless", "1");
  else if (session_id !== undefined) q.set("session", session_id);
  return `#/trace/${encodeURIComponent(trace_id)}?${q}`;
}

function traceTable(traces) {
  if (!traces.length) return `<p class="dim">no traces</p>`;
  return `<table><thead><tr>
    <th>start</th><th>adapter</th><th>name</th><th>status</th>
    <th>spans</th><th>tokens in/out</th><th>duration</th></tr></thead>
    <tbody>${traces.map(t => `
    <tr class="clickable" data-trace="${esc(t.trace_id)}" data-href="${esc(traceRowHref(t))}">
      <td class="mono dim">${esc(fmtDay(t.start))} ${esc(fmtTs(t.start))}</td>
      <td class="mono">${esc(t.adapter_id)}</td>
      <td>${esc(t.name)}</td>
      <td>${badge(t.status)}</td>
      <td>${t.span_count}${t.unclosed ? ` <span class="dim">(${t.unclosed} open)</span>` : ""}</td>
      <td class="mono">${fmtTok(t.tokens.input)} / ${fmtTok(t.tokens.output)}</td>
      <td class="mono">${fmtDur(t.duration_ms)}</td>
    </tr>`).join("")}</tbody></table>`;
}

function bindTraceRows() {
  document.querySelectorAll("tr[data-trace]").forEach(row => {
    row.addEventListener("click", () => {
      location.hash = row.dataset.href;
    });
  });
}

function tracesHref(agent, status, page = 1) {
  const q = new URLSearchParams();
  if (agent) q.set("agent", agent);
  if (status) q.set("status", status);
  if (page > 1) q.set("page", page);
  const query = q.toString();
  return query ? `#/traces?${query}` : "#/traces";
}

async function renderTraces() {
  const isCurrent = renderGuard();
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const agent = params.get("agent") || "";
  const status = params.get("status") || "";
  const pageSize = 100;
  const offset = pageOffset(params, pageSize);
  const page = offset / pageSize + 1;
  const q = new URLSearchParams({ limit: pageSize, offset, include_adapters: 1 });
  if (agent) q.set("agent", agent);
  if (status) q.set("status", status);
  const data = await api(`traces?${q}`);
  if (!isCurrent()) return;
  const adapters = new Set(data.available_adapters ?? data.traces.map(t => t.adapter_id));
  if (agent) adapters.add(agent);
  const end = offset + data.traces.length;
  const emptyPage = page > 1 && !data.traces.length;
  app.innerHTML = `
    <div class="panel">
      <div class="filters">
        <select id="f-agent">
          <option value="">all adapters</option>
          ${[...adapters].sort().map(a =>
            `<option value="${esc(a)}" ${a === agent ? "selected" : ""}>${esc(a)}</option>`).join("")}
        </select>
        <select id="f-status">
          ${["", "ok", "error", "incomplete"].map(s =>
            `<option value="${s}" ${s === status ? "selected" : ""}>${s || "all states"}</option>`).join("")}
        </select>
        <span class="dim">${data.traces.length
          ? `${offset + 1}–${end} of ${data.total} traces` : `${data.total} traces`}</span>
      </div>
      ${pageNavigation({ page, hasNext: end < data.total, label: "Trace pages",
        emptyMessage: emptyPage ? "No traces on this page." : "",
        href: n => tracesHref(agent, status, n) })}
      ${emptyPage ? "" : traceTable(data.traces)}
    </div>`;
  bindTraceRows();
  const refilter = () => {
    const a = document.getElementById("f-agent").value;
    const s = document.getElementById("f-status").value;
    location.hash = tracesHref(a, s);
  };
  document.getElementById("f-agent").addEventListener("change", refilter);
  document.getElementById("f-status").addEventListener("change", refilter);
}

/* ------------------------------------------------------------------ */
/* trace detail: execution tree + waterfall + span detail              */
/* ------------------------------------------------------------------ */

function timelineTime(value) {
  if (typeof value !== "string") return null;
  const match = /^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2}))?$/i.exec(value);
  if (!match) return null;
  const [, day, clock = "00:00:00", fraction = "", zone = "Z"] = match;
  const whole = Date.parse(`${day}T${clock}${zone.toUpperCase()}`);
  return Number.isFinite(whole) ? [whole, Number(fraction.padEnd(6, "0"))] : null;
}

function timelineDeltaUs(a, b) {
  return (a[0] - b[0]) * 1000 + (a[1] - b[1]);
}

function buildRows(spans, times) {
  /* Flatten the tree depth-first for rendering; tolerate forests (orphan
     parents render as roots — better than dropping the span). */
  const byId = new Map(spans.map(s => [s.span_id, s]));
  const children = new Map();
  const roots = [];
  for (const s of spans) {
    const p = s.parent_span_id;
    if (p && byId.has(p) && p !== s.span_id) {
      if (!children.has(p)) children.set(p, []);
      children.get(p).push(s);
    } else {
      roots.push(s);
    }
  }
  const rows = [];
  const visited = new Set();
  const byStart = (a, b) => {
    const x = times.get(a).from, y = times.get(b).from;
    if (!x || !y) return Number(!x) - Number(!y);
    return x[0] - y[0] || x[1] - y[1];
  };
  const walk = root => {
    const stack = [{ span: root, depth: 0 }];
    while (stack.length) {
      const row = stack.pop();
      const id = row.span.span_id;
      if (visited.has(id)) continue;
      visited.add(id);
      rows.push(row);
      const kids = children.get(id);
      if (!kids) continue;
      kids.sort(byStart);
      for (let i = kids.length - 1; i >= 0; i--) {
        stack.push({ span: kids[i], depth: row.depth + 1 });
      }
    }
  };
  roots.sort(byStart).forEach(walk);
  for (const span of spans) {
    if (visited.has(span.span_id)) continue;
    // Remaining spans lead to a cycle. Start on it so branches stay attached.
    let root = span;
    const ancestors = new Set();
    while (!ancestors.has(root.span_id)) {
      ancestors.add(root.span_id);
      root = byId.get(root.parent_span_id);
    }
    walk(root);
  }
  return rows;
}

async function renderTraceDetail(traceId, view = {}) {
  const isCurrent = renderGuard();
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const namespace = new URLSearchParams();
  for (const key of ["agent", "session", "sessionless"]) if (params.has(key)) namespace.set(key, params.get(key));
  const t = await api(`traces/${encodeURIComponent(traceId)}?${namespace}`);
  if (!isCurrent()) return;
  const times = new Map(t.spans.map(span => {
    const start = timelineTime(span.start), end = timelineTime(span.end);
    return [span, { from: start ?? end, to: end ?? start }];
  }));
  const rows = buildRows(t.spans, times);
  const spans = new Map(t.spans.map(span => [span.span_id, span]));
  view.span ??= params.get("span") || rows[0]?.span.span_id;
  view.tab ??= "input";
  const selectedDetail = () => {
    const span = spans.get(view.span);
    return span ? spanDetail(span, view.tab) : view.span
      ? `<p class="dim">span ${esc(view.span)} is not in this trace snapshot</p>`
      : `<p class="dim">no spans in this trace snapshot</p>`;
  };
  const t0 = timelineTime(t.start), t1 = timelineTime(t.end);
  const totalUs = t0 && t1 ? Math.max(1, timelineDeltaUs(t1, t0)) : 0;
  const pct = time => Math.min(100, Math.max(0, timelineDeltaUs(time, t0) / totalUs * 100));
  const bar = span => {
    const { from, to } = times.get(span);
    if (!totalUs || !from || !to) return "";
    const left = pct(from);
    const right = 100 - Math.max(left, pct(to));
    return `<div class="wf-bar kind-${esc(span.kind)} ${span.status === "error" ? "error" : ""} ${!span.ended ? "incomplete" : ""}"
                 style="--wf-start:${left.toFixed(2)}%;--wf-end:${right.toFixed(2)}%"></div>`;
  };

  app.innerHTML = `
    <div class="panel">
      <h1>${kindDot("task")} ${esc(t.trace_id.slice(0, 24))} ${badge(t.status)}</h1>
      <dl class="kv">
        <dt>adapter</dt><dd class="mono">${esc(t.adapter_id)}</dd>
        <dt>session</dt><dd class="mono">${esc(t.session_id || "—")}</dd>
        <dt>start</dt><dd class="mono">${esc(t.start)}</dd>
        <dt>duration</dt><dd class="mono">${fmtDur(t.duration_ms)}</dd>
        <dt>tokens in/out/cache</dt><dd class="mono">${fmtTok(t.tokens.input)} / ${fmtTok(t.tokens.output)} / ${fmtTok(t.tokens.cache_read)}</dd>
        <dt>spans</dt><dd>${t.spans.length}</dd>
      </dl>
      ${workspaceBlock(t.workspace)}
    </div>
    <div class="panel">
      <h2>waterfall</h2>
      ${rows.map(({ span, depth }) => `
        <div class="wf-row ${span.span_id === view.span ? "selected" : ""}" data-span="${esc(span.span_id)}">
          <div class="wf-name" style="padding-left:${Math.min(depth, 8) * 16}px">
            ${kindDot(span.kind)}<span>${esc(span.name)}</span>
            ${span.synthetic ? '<span class="note">synthetic</span>' : ""}
            ${span.status === "error" ? '<span class="badge error">err</span>' : ""}
            ${!span.ended ? '<span class="badge incomplete">open</span>' : ""}
            ${span.duration_suspect ? '<span class="badge incomplete" title="another turn of this session started inside this span: its duration is a gap (interruption or resume), not work">duration is a gap</span>' : ""}
          </div>
          <div class="wf-track">${bar(span)}</div>
          <div class="wf-dur">${span.duration_suspect ? "~" : ""}${fmtDur(span.duration_ms)}</div>
        </div>`).join("")}
    </div>
    ${t.events.length ? `<div class="panel"><h2>events</h2>
      ${t.events.map(e => `<div class="ev-row"><span class="ts mono">${esc(fmtTs(e.ts))}</span>
        <span class="mono">${esc(e.name)}</span>
        <span class="dim">${esc(summarizeAttrs(e.attributes))}</span></div>`).join("")}
    </div>` : ""}
    <div class="panel" id="span-detail">${selectedDetail()}</div>`;

  const detail = document.getElementById("span-detail");
  const isDisplayed = () => isCurrent() && document.getElementById("span-detail") === detail;
  const bindDetailTabs = () => bindTabs(detail, isDisplayed, spans.get(view.span), view);
  const waterfall = document.querySelectorAll(".wf-row");
  waterfall.forEach(row => {
    row.addEventListener("click", () => {
      const span = row.dataset.span;
      if (!isDisplayed() || !spans.has(span) || span === view.span) return;
      view.span = span;
      waterfall.forEach(node => node.classList.toggle("selected", node.dataset.span === span));
      detail.innerHTML = selectedDetail();
      bindDetailTabs();
    });
  });
  bindDetailTabs();
}

function workspaceBlock(ws) {
  // A trace without the code it worked on answers "the tests failed" but not
  // "on which branch, at which commit, after changing what". `at` matters: a
  // snapshot read at index time is the directory NOW, not what the agent saw.
  if (!ws || !ws.git) return "";
  const g = ws.git;
  const bits = [];
  if (g.branch) bits.push(`<span class="mono">${esc(g.branch)}</span>`);
  if (g.detached) bits.push('<span class="badge unknown">detached</span>');
  if (g.head) bits.push(`<span class="mono dim">@${esc(g.head)}</span>`);
  if (g.dirty) bits.push(`<span class="badge incomplete">${g.changed_count || 0} changed</span>`);
  else bits.push('<span class="badge ok">clean</span>');
  if (g.at === "index") bits.push('<span class="note">read at index time, not at capture</span>');
  const files = (g.changed_files || []).length
    ? `<div class="note mono">${g.changed_files.map(esc).join("<br>")}</div>` : "";
  const diff = g.diff
    ? `<pre class="body" style="margin-top:8px">${esc(g.diff)}</pre>`
      + (g.diff_truncated ? '<div class="note">(diff truncated)</div>' : "")
    : (g.diff_withheld
        ? '<div class="note">diff not captured — set <code>AGENTTRACE_GIT=full</code> to record it</div>'
        : "");
  return `<h2>workspace</h2>
    <dl class="kv">
      <dt>repository</dt><dd class="mono dim">${esc(g.root || "—")}</dd>
      <dt>state</dt><dd>${bits.join(" ")}</dd>
      ${g.subject ? `<dt>commit</dt><dd>${esc(g.subject)}</dd>` : ""}
    </dl>${files}${diff}`;
}

function summarizeAttrs(attrs) {
  if (!attrs) return "";
  const parts = [];
  if (attrs.text) parts.push(String(attrs.text).slice(0, 80));
  if (attrs.note) parts.push(String(attrs.note).slice(0, 80));
  return parts.join(" · ");
}

const SPAN_TABS = ["input", "output", "error", "attributes", "raw"];

function spanTabContent(span, tab) {
  return pretty(tab === "raw" ? span : span[tab]);
}

function spanDetail(s, activeTab) {
  return `
    <h2>${kindDot(s.kind)} ${esc(s.name)} ${badge(s.status)}</h2>
    <dl class="kv">
      <dt>span_id</dt><dd class="mono">${esc(s.span_id)}</dd>
      <dt>kind</dt><dd>${esc(s.kind)}</dd>
      <dt>start → end</dt><dd class="mono">${esc(fmtTs(s.start))} → ${esc(fmtTs(s.end))} (${fmtDur(s.duration_ms)})</dd>
      ${s.model ? `<dt>model</dt><dd class="mono">${esc(s.model)}</dd>` : ""}
      <dt>tokens in/out/cache</dt><dd class="mono">${fmtTok(s.tokens.input)} / ${fmtTok(s.tokens.output)} / ${fmtTok(s.tokens.cache_read)}</dd>
    </dl>
    <div class="tabs" style="margin-top:10px">
      ${SPAN_TABS.map(tab =>
        `<button data-tab="${tab}" class="${tab === activeTab ? "active" : ""}">${tab}</button>`).join("")}
    </div>
    ${SPAN_TABS.map(tab => `
      <pre class="body tab-pane" data-pane="${tab}" style="display:${tab === activeTab ? "block" : "none"}">
${tab === activeTab ? esc(spanTabContent(s, tab)) : ""}</pre>`).join("")}`;
}

function pretty(v) {
  if (v == null) return "(not captured — the adapter did not provide this field)";
  return typeof v === "string" ? v : JSON.stringify(v, null, 2);
}

function bindTabs(host, isDisplayed, span, view) {
  if (!host || !span) return;
  const buttons = host.querySelectorAll(".tabs button");
  const panes = host.querySelectorAll(".tab-pane");
  const rendered = new Set([view.tab]);
  buttons.forEach(btn => {
    btn.addEventListener("click", () => {
      if (!isDisplayed() || !host.contains(btn)) return;
      const tab = btn.dataset.tab;
      view.tab = tab;
      buttons.forEach(b => b.classList.toggle("active", b === btn));
      panes.forEach(p => {
        const active = p.dataset.pane === tab;
        if (active && !rendered.has(tab)) {
          p.textContent = spanTabContent(span, tab);
          rendered.add(tab);
        }
        p.style.display = active ? "block" : "none";
      });
    });
  });
}

/* ------------------------------------------------------------------ */
/* sessions / adapters                                                 */
/* ------------------------------------------------------------------ */

async function renderSessions() {
  const isCurrent = renderGuard();
  const pageSize = 100;
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const offset = pageOffset(params, pageSize);
  const page = offset / pageSize + 1;
  const q = new URLSearchParams({ limit: pageSize, offset });
  const { sessions, total } = await api(`sessions?${q}`);
  if (!isCurrent()) return;
  const end = offset + sessions.length;
  app.innerHTML = `<div class="panel"><h1>sessions</h1>
    <p class="dim">A session is a conversation; click one to see every turn with
    its own duration. (A single trace is ONE turn, which is why a trace page shows
    one round.)</p>
    <p class="dim">${sessions.length ? `${offset + 1}–${end} of ` : ""}${esc(total)} sessions</p>
    ${pageNavigation({ page, hasNext: end < total, label: "Session pages",
      emptyMessage: page > 1 && !sessions.length ? "No sessions on this page." : "",
      href: n => n > 1 ? `#/sessions?page=${n}` : "#/sessions" })}
    ${sessions.length ? `<table><thead><tr><th>session</th><th>adapter</th><th>last activity</th>
    <th>traces</th><th>tokens in/out</th><th>model</th><th>cwd</th><th>state</th></tr></thead>
    <tbody>${sessions.map(s => `
      <tr class="clickable" data-session="${esc(s.session_id)}" data-agent="${esc(s.adapter_id)}"><td class="mono">${esc((s.session_id || "").slice(0, 28))}</td>
      <td class="mono">${esc(s.adapter_id)}</td>
      <td class="mono dim">${esc(fmtDay(s.last_ts))} ${esc(fmtTs(s.last_ts))}</td>
      <td>${s.trace_count}</td>
      <td class="mono">${fmtTok(s.tokens.input)} / ${fmtTok(s.tokens.output)}</td>
      <td class="mono dim">${esc(s.model || "—")}</td>
      <td class="mono dim" title="${esc(s.cwd || "")}">${esc((s.cwd || "—").slice(-40))}</td>
      <td>${s.ended ? '<span class="badge ok">ended</span>' : '<span class="badge incomplete">open</span>'}</td>
      </tr>`).join("")}</tbody></table>` : page === 1 ? '<p class="dim">no sessions</p>' : ""}
    </div>`;
  document.querySelectorAll("tr[data-session]").forEach(row => {
    row.addEventListener("click", () => {
      location.hash = `#/session/${encodeURIComponent(row.dataset.session)}?agent=${encodeURIComponent(row.dataset.agent)}`;
    });
  });
}

/* ------------------------------------------------------------------ */
/* session detail: per-turn timing                                     */
/* ------------------------------------------------------------------ */

async function renderSessionDetail(id) {
  const isCurrent = renderGuard();
  const agent = new URLSearchParams(location.hash.split("?")[1] || "").get("agent");
  const selector = agent === null ? "" : `?agent=${encodeURIComponent(agent)}`;
  const d = await api(`sessions/${encodeURIComponent(id)}${selector}`);
  if (!isCurrent()) return;
  if (d.error) { app.innerHTML = `<div class="panel"><h1>error</h1><pre class="body">${esc(d.error)}</pre></div>`; return; }
  const max = Math.max(1, ...d.turns.map(t => t.duration_ms || 0));
  const workShare = t => !t.interrupted && t.duration_ms != null && d.work_ms > 0
    ? `${((t.duration_ms / d.work_ms) * 100).toFixed(1)}%` : "—";
  const wallStart = timelineTime(d.start), wallEnd = timelineTime(d.end);
  const wallUs = wallStart && wallEnd ? timelineDeltaUs(wallEnd, wallStart) : 0;
  const wallPct = time => wallUs > 0
    ? Math.min(100, Math.max(0, timelineDeltaUs(time, wallStart) / wallUs * 100)) : 0;

  // Two different numbers, deliberately shown apart: what the agent spent, and
  // how long the conversation was open. A reader who conflates them will think
  // the agent was working the whole time the session was open.
  app.innerHTML = `
    <div class="panel">
      <h1>conversation <span class="mono dim">${esc(d.adapter_id)}</span></h1>
      <div class="cards">
        <div class="card"><div class="num">${d.turn_count}</div><div class="lbl">turns</div></div>
        <div class="card"><div class="num">${fmtDur(d.work_ms)}</div><div class="lbl">agent work (trusted turns)</div></div>
        <div class="card"><div class="num">${fmtDur(d.turn_p50_ms)}</div><div class="lbl">turn p50</div></div>
        <div class="card"><div class="num">${fmtDur(d.turn_p95_ms)}</div><div class="lbl">turn p95</div></div>
        <div class="card"><div class="num">${fmtDur(d.wall_ms)}</div><div class="lbl">session open for</div></div>
        <div class="card"><div class="num">${fmtDur(d.outside_ms)}</div><div class="lbl">outside turns</div></div>
        <div class="card ${d.errors ? "err" : ""}"><div class="num">${d.errors}</div><div class="lbl">failed spans</div></div>
        <div class="card"><div class="num">${fmtTok(d.tokens.input)}</div><div class="lbl">input tokens</div></div>
      </div>
      <dl class="kv">
        <dt>session</dt><dd class="mono dim">${esc(d.session_id)}</dd>
        <dt>window</dt><dd class="mono">${esc(d.start)} → ${esc(d.end)}</dd>
        ${Object.keys(d.models || {}).length ? `<dt>models</dt><dd class="mono">${Object.entries(d.models).map(([m, v]) => `${esc(m)}×${v.turns}`).join(", ")}</dd>` : ""}
      </dl>
    </div>

    <div class="panel">
      <h2>each turn, in order</h2>
      <p class="dim">Bar width is the turn's own duration (the longest turn is
      full width). Percentages show shares of trusted turn time; a dash means
      no share is available.</p>
      ${d.turns.map((t, i) => `
        <div class="turn-row clickable" data-trace="${esc(t.trace_id)}">
          <span class="turn-idx mono dim">${i + 1}</span>
          <span class="turn-bar-wrap">
            <span class="turn-bar ${t.errors ? "error" : ""} ${t.status === "incomplete" ? "incomplete" : ""}"
                  style="width:${Math.max(2, (100 * (t.duration_ms || 0)) / max).toFixed(2)}%"></span>
          </span>
          <span class="turn-dur mono">${fmtDur(t.duration_ms)}</span>
          <span class="turn-share mono dim">${workShare(t)}</span>
          <span class="turn-meta dim">${esc((t.start || "").slice(11, 19))} · ${t.spans} spans ·
            ${t.kinds.join("/") || "no spans"}
            ${t.interrupted ? '· <span class="badge incomplete">interrupted (wall time is a gap, not work)</span>' : ""}</span>
        </div>`).join("")}
    </div>

    <div class="panel">
      <h2>across the session's wall clock</h2>
      <p class="dim">Turns positioned where they actually happened; the gaps are
      time the agent was not working.</p>
      <div class="wall-strip">
        ${d.turns.map((t, i) => {
          const start = timelineTime(t.start), end = timelineTime(t.end);
          const from = start ?? end, to = end ?? start;
          if (!wallStart || !wallEnd || !from || !to) return "";
          const markerWidth = 0.15;
          const position = wallPct(from);
          const left = Math.min(100 - markerWidth, position);
          const width = Math.max(markerWidth, wallPct(to) - position);
          return `<span class="wall-block ${t.errors ? "error" : ""}"
                        style="left:${left.toFixed(3)}%;width:${width.toFixed(3)}%"
                        title="turn ${i + 1}: ${esc(start ? t.start : t.end)} (${fmtDur(t.duration_ms)})"></span>`;
        }).join("")}
      </div>
      <div class="note mono">${esc(d.start)} → ${esc(d.end)}</div>
    </div>

    <div class="panel">
      <h2>turns</h2>
      <table><thead><tr><th>#</th><th>start</th><th>duration</th><th>% agent time</th>
        <th>status</th><th>spans</th><th>tokens in/out</th><th>model</th></tr></thead>
      <tbody>${d.turns.map((t, i) => `
        <tr class="clickable" data-trace="${esc(t.trace_id)}">
          <td class="mono dim">${i + 1}</td>
          <td class="mono dim">${esc(t.start)}</td>
          <td class="mono">${fmtDur(t.duration_ms)}</td>
          <td class="mono dim">${workShare(t)}</td>
          <td>${badge(t.status)}</td>
          <td>${t.spans}</td>
          <td class="mono">${fmtTok(t.tokens.input)} / ${fmtTok(t.tokens.output)}</td>
          <td class="mono dim">${esc(t.model || "—")}</td>
        </tr>`).join("")}</tbody></table>
    </div>`;
  const namespace = new URLSearchParams({agent: d.adapter_id, session: d.session_id});
  document.querySelectorAll("tr[data-trace], .turn-row[data-trace]").forEach(row => {
    row.addEventListener("click", () => {
      location.hash = `#/trace/${encodeURIComponent(row.dataset.trace)}?${namespace}`;
    });
  });
}

async function renderAdapters() {
  const isCurrent = renderGuard();
  const data = await api("adapters");
  if (!isCurrent()) return;
  // Coverage first: an adapter can be installed, verified and enabled while
  // capturing NOTHING, because a live hook is loaded at process start and an
  // agent already running when it was installed writes nothing until it
  // restarts. That is what an empty dashboard looks like from the inside.
  const building = data.coverage_ready === false
    ? `<div class="panel"><p class="dim">${esc(data.coverage_note || "index still building")}</p></div>`
    : "";
  const warn = (data.coverage_warnings || []).length
    ? `<div class="panel alert">
         <h1>⚠ adapters are not capturing everything</h1>
         ${data.coverage_warnings.map(w => `<p>${esc(w)}</p>`).join("")}
       </div>` : "";
  app.innerHTML = building + warn + data.adapters.map(a => `
    <div class="panel">
      <h1 class="mono">${esc(a.adapter_id)} <span class="badge kind">${esc(a.kind)}</span>
        <span class="badge ${a.compatibility ? esc(a.compatibility.status === "verified" ? "ok" : "unknown") : "unknown"}">${esc(a.compatibility ? a.compatibility.status : "unverified")}</span>
        <span class="badge kind">${esc(a.source)}</span></h1>
      <dl class="kv">
        <dt>integration</dt><dd>${esc(a.integration || "—")}</dd>
        <dt>agent versions</dt><dd>${esc(a.agent_versions || "—")}</dd>
        ${a.module ? `<dt>module</dt><dd class="mono">${esc(a.module)}</dd>` : ""}
        ${a.compatibility ? `<dt>verified by</dt><dd class="mono dim">${esc(a.compatibility.target)}<br>${esc(a.compatibility.verified_by)}</dd>` : ""}
        ${a.observed ? `<dt>observed</dt><dd class="mono">${a.observed.spans} spans, last ${esc(a.observed.last_activity || "—")}${a.observed.unclosed ? `, ${a.observed.unclosed} open` : ""}</dd>` : "<dt>observed</dt><dd class='dim'>no data yet</dd>"}
        ${coverageRow(a)}
      </dl>
      <table class="cap-table" style="margin-top:8px"><tbody>
        ${Object.entries(a.capabilities).map(([cap, info]) => `
          <tr><td>${esc(cap)}</td><td>${badge(info.level)}</td>
          <td class="note">${esc(info.note || "")}</td></tr>`).join("")}
      </tbody></table>
    </div>`).join("") +
    `<div class="panel"><h2>ingest files</h2>
     <table><thead><tr><th>file</th><th>bytes</th><th>corrupt lines</th><th>last scan</th></tr></thead>
     <tbody>${data.ingest_files.map(f => `
       <tr><td class="mono dim">${esc(f.path)}</td><td class="mono">${fmtTok(f.indexed_bytes)}</td>
       <td class="mono ${f.corrupt_lines ? "" : "dim"}">${f.corrupt_lines}${f.last_error ? ` (${esc(f.last_error.slice(0, 40))})` : ""}</td>
       <td class="mono dim">${esc(fmtTs(f.updated_at))}</td></tr>`).join("")}</tbody></table></div>`;
}

function coverageRow(a) {
  const c = a.coverage;
  if (!c) return "";
  const recent = c.untraced_recent_count || 0;
  if (c.error) {
    return `<dt>coverage</dt><dd class="dim">unknown — ${esc(c.error)}</dd>`;
  }
  if (!c.sessions_known) {
    return `<dt>coverage</dt><dd class="dim">no session artefacts found at
      <span class="mono">${esc(c.source || "")}</span></dd>`;
  }
  const state = recent
    ? `<span class="badge error">${recent} recent gap(s)</span>`
    : `<span class="badge ok">complete</span>`;
  const detail = [];
  if (c.untraced_historical) detail.push(`${c.untraced_historical} older than the install`);
  if (c.untraced_unknown_age) detail.push(`${c.untraced_unknown_age} of unknown age (no install marker)`);
  if (c.sessions_traced_only) detail.push(`${c.sessions_traced_only} traced with no artefact left`);
  if (recent && c.backfill_hint) detail.push(`recover: <code>${esc(c.backfill_hint)}</code>`);
  return `<dt>coverage</dt><dd>${state}
      <span class="mono">${c.sessions_covered}/${c.sessions_known} sessions traced</span>
      ${c.installed_at ? `<span class="dim">(adapter since ${esc(c.installed_at.slice(0, 16))})</span>` : ""}
      ${detail.length ? `<br><span class="dim">${detail.join(" · ")}</span>` : ""}
      ${recent ? `<br><span class="mono dim">oldest gap: ${esc(c.untraced_recent[0].started)} ${esc(c.untraced_recent[0].session.slice(0, 46))}</span>` : ""}
    </dd>`;
}

/* ------------------------------------------------------------------ */
/* datasets / experiments (M3)                                         */
/* ------------------------------------------------------------------ */

const fieldRoutes = new WeakMap();

function renderFormPage(html, ...ids) {
  const saved = new Map();
  for (const id of ids) {
    const field = document.getElementById(id);
    if (field && fieldRoutes.get(field) === currentRender) {
      saved.set(id, { value: field.value, focused: field === document.activeElement,
                      start: field.selectionStart, end: field.selectionEnd });
    }
  }
  app.innerHTML = html;
  for (const id of ids) {
    const field = document.getElementById(id);
    if (!field) continue;
    fieldRoutes.set(field, currentRender);
    const state = saved.get(id);
    if (!state) continue;
    if (!field.options || Array.from(field.options).some(option => option.value === state.value)) {
      field.value = state.value;
    }
    if (state.focused) {
      field.focus({ preventScroll: true });
      if (Number.isInteger(state.start)) field.setSelectionRange(state.start, state.end);
    }
  }
}

async function postFromView(isCurrent, path, body) {
  try {
    return await post(path, body);
  } catch (err) {
    if (isCurrent()) alert(String(err));
  }
}

function clearSubmittedFields(fields) {
  const live = fields.map(([id]) => document.getElementById(id));
  if (live.every((field, index) => field && field.value === fields[index][1])) {
    for (const field of live) field.value = "";
  }
}

async function renderDatasets() {
  const isCurrent = renderGuard();
  const data = await api("datasets");
  if (!isCurrent()) return;
  renderFormPage(`<div class="panel"><h1>datasets</h1>
    <form id="new-ds" class="filters">
      <input id="ds-name" placeholder="name" required>
      <input id="ds-desc" placeholder="description" size="40">
      <button>create</button>
    </form>
    <table><thead><tr><th>name</th><th>version</th><th>examples</th><th>created</th></tr></thead>
    <tbody>${data.datasets.map(d => `
      <tr class="clickable" data-ds="${esc(d.dataset_id)}">
        <td>${esc(d.name)}</td><td>v${d.version}</td><td>${d.examples}</td>
        <td class="mono dim">${esc(fmtDay(d.created_at))}</td></tr>`).join("")}
    </tbody></table></div>`, "ds-name", "ds-desc");
  document.getElementById("new-ds").addEventListener("submit", async e => {
    e.preventDefault();
    const d = await postFromView(isCurrent, "datasets", {
      name: document.getElementById("ds-name").value,
      description: document.getElementById("ds-desc").value});
    if (d && isCurrent()) location.hash = `#/dataset/${d.dataset_id}`;
  });
  document.querySelectorAll("tr[data-ds]").forEach(row => {
    row.addEventListener("click", () => { location.hash = `#/dataset/${row.dataset.ds}`; });
  });
}

async function renderDatasetDetail(id) {
  const isCurrent = renderGuard();
  const d = await api(`datasets/${encodeURIComponent(id)}`);
  if (!isCurrent()) return;
  renderFormPage(`
    <div class="panel">
      <h1>${esc(d.name)} <span class="badge kind">v${d.version}</span></h1>
      <p class="dim">${esc(d.description || "")}</p>
      <h2>add example from a recorded trace</h2>
      <form id="from-trace" class="filters">
        <input id="ft-trace" placeholder="trace_id" size="36" required>
        <input id="ft-expected" placeholder='expected JSON, e.g. {"tests_pass": true}' size="44">
        <button>import</button>
      </form>
    </div>
    <div class="panel"><h2>examples (${d.examples.length})</h2>
      <table><thead><tr><th>id</th><th>task</th><th>expected</th><th>source trace</th></tr></thead>
      <tbody>${d.examples.map(e => `
        <tr><td class="mono dim">${esc(e.example_id)}</td>
        <td>${esc(String((e.inputs || {}).task || JSON.stringify(e.inputs)).slice(0, 90))}</td>
        <td class="mono dim">${esc(e.expected ? JSON.stringify(e.expected).slice(0, 60) : "—")}</td>
        <td class="mono dim">${e.metadata && e.metadata.source_trace_id
          ? `<a href="#/trace/${encodeURIComponent(e.metadata.source_trace_id)}">${esc(e.metadata.source_trace_id.slice(0, 20))}…</a>` : "—"}</td>
        </tr>`).join("")}</tbody></table></div>`, "ft-trace", "ft-expected");
  document.getElementById("from-trace").addEventListener("submit", async e => {
    e.preventDefault();
    let expected = null;
    const fields = ["ft-trace", "ft-expected"].map(field => [field, document.getElementById(field).value]);
    const raw = fields[1][1].trim();
    if (raw) { try { expected = JSON.parse(raw); } catch { alert("expected is not valid JSON"); return; } }
    const result = await postFromView(isCurrent, `datasets/${encodeURIComponent(id)}/from_trace`,
      {trace_id: fields[0][1].trim(), expected});
    if (!result || !isCurrent()) return;
    clearSubmittedFields(fields);
    await currentRender?.();
  });
}

async function renderExperiments() {
  const isCurrent = renderGuard();
  const [exps, datasets, evaluators] = await readBatch("experiments", "datasets", "evaluators");
  if (!isCurrent()) return;
  renderFormPage(`<div class="panel"><h1>experiments</h1>
    <form id="new-exp" class="filters">
      <input id="ex-name" placeholder="name" required>
      <select id="ex-ds">${datasets.datasets.map(d =>
        `<option value="${esc(d.dataset_id)}">${esc(d.name)}</option>`).join("")}</select>
      <input id="ex-model" placeholder="model (optional, for cost)">
      <button>create</button>
    </form>
    <p class="note">evaluators: ${evaluators.evaluators.map(e =>
      `<code title="${esc(e.description)}">${esc(e.evaluator_id)}</code>`).join(" ")}</p>
    <table><thead><tr><th>name</th><th>status</th><th>runs</th><th>dataset</th><th>created</th></tr></thead>
    <tbody>${exps.experiments.map(e => `
      <tr class="clickable" data-exp="${esc(e.experiment_id)}">
        <td>${esc(e.name)}</td><td>${badge(e.status === "done" ? "ok" : "unknown").replace("ok", e.status).replace("unknown", e.status)}</td>
        <td>${e.runs}</td><td class="mono dim">${esc(e.dataset_id.slice(0, 12))}</td>
        <td class="mono dim">${esc(fmtDay(e.created_at))}</td></tr>`).join("")}
    </tbody></table></div>`, "ex-name", "ex-ds", "ex-model");
  document.getElementById("new-exp").addEventListener("submit", async e => {
    e.preventDefault();
    const model = document.getElementById("ex-model").value.trim();
    const exp = await postFromView(isCurrent, "experiments", {
      name: document.getElementById("ex-name").value,
      dataset_id: document.getElementById("ex-ds").value,
      evaluator_ids: evaluators.evaluators
        .filter(v => v.kind !== "llm_judge")   // judge is opt-in: it costs a model call
        .map(v => v.evaluator_id),
      agent_config: model ? {model} : {}});
    if (exp && isCurrent()) location.hash = `#/experiment/${exp.experiment_id}`;
  });
  document.querySelectorAll("tr[data-exp]").forEach(row => {
    row.addEventListener("click", () => { location.hash = `#/experiment/${row.dataset.exp}`; });
  });
}

async function renderExperimentDetail(id) {
  const isCurrent = renderGuard();
  const e = await api(`experiments/${encodeURIComponent(id)}`);
  if (!isCurrent()) return;
  const runs = e.runs || [];
  const evalIds = Object.keys(e.evaluator_ids || {});
  renderFormPage(`
    <div class="panel">
      <h1>${esc(e.name)} <span class="badge kind">${esc(e.status)}</span></h1>
      <dl class="kv">
        <dt>dataset</dt><dd class="mono">${esc(e.dataset_id)} v${e.dataset_version}</dd>
        <dt>agent config</dt><dd class="mono">${esc(JSON.stringify(e.agent_config))}</dd>
        <dt>evaluators</dt><dd class="mono">${evalIds.map(x =>
          `${esc(x)}@${esc(e.evaluator_ids[x])}`).join(", ")}</dd>
      </dl>
      <div class="filters" style="margin-top:10px">
        <button id="run-exp">run (score attached traces)</button>
        <input id="at-example" placeholder="example_id" size="18">
        <input id="at-trace" placeholder="trace_id" size="34">
        <button id="attach-run">attach</button>
      </div>
    </div>
    <div class="panel"><h2>runs (${runs.length})</h2>
      <table><thead><tr><th>example</th><th>trace</th><th>status</th>
        ${evalIds.map(x => `<th>${esc(x)}</th>`).join("")}
        <th>tokens in/out</th><th>cost</th></tr></thead>
      <tbody>${runs.map(r => `
        <tr><td class="mono dim">${esc(r.example_id.slice(0, 10))}</td>
        <td class="mono">${r.trace_id
          ? `<a href="#/trace/${encodeURIComponent(r.trace_id)}">${esc(r.trace_id.slice(0, 14))}…</a>` : "—"}</td>
        <td>${badge(r.status)}</td>
        ${evalIds.map(x => {
          const s = (r.scores || {})[x];
          if (!s) return `<td class="dim">—</td>`;
          const evidence = esc((s.evidence || []).join("\n") || s.error);
          if (s.error || !(s.confidence > 0)) {
            return `<td class="dim" title="${evidence}">${s.error ? "evaluator error" : "no signal"}</td>`;
          }
          return `<td title="${evidence}">${s.passed ? "✅" : "❌"} ${s.score}${s.confidence < 0.5 ? " <span class='dim'>?</span>" : ""}</td>`;
        }).join("")}
        <td class="mono">${fmtTok(r.tokens_in)} / ${fmtTok(r.tokens_out)}</td>
        <td class="mono">${r.cost_usd == null ? "<span class='dim'>unknown</span>" : "$" + r.cost_usd.toFixed(4)}</td>
        </tr>`).join("")}</tbody></table></div>
    <div class="panel"><h2>evidence</h2>
      ${runs.filter(r => r.scores).map(r =>
        Object.values(r.scores).filter(s => (s.evidence || []).length).map(s =>
          `<div class="ev-row"><span class="mono dim">${esc(s.evaluator_id)}</span>
           <span>${esc(s.evidence[0])}${s.confidence < 1 ? ` <span class="dim">(confidence ${s.confidence})</span>` : ""}</span></div>`
        ).join("")).join("") || '<p class="dim">run the experiment to see evidence</p>'}
    </div>`, "at-example", "at-trace");
  document.getElementById("run-exp").addEventListener("click", async () => {
    const result = await postFromView(isCurrent, `experiments/${encodeURIComponent(id)}/run`, {});
    if (result && isCurrent()) await currentRender?.();
  });
  document.getElementById("attach-run").addEventListener("click", async () => {
    const fields = ["at-example", "at-trace"].map(field => [field, document.getElementById(field).value]);
    const result = await postFromView(isCurrent, `experiments/${encodeURIComponent(id)}/attach`, {
      example_id: fields[0][1].trim(), trace_id: fields[1][1].trim()});
    if (!result || !isCurrent()) return;
    clearSubmittedFields(fields);
    await currentRender?.();
  });
}

/* ------------------------------------------------------------------ */
/* live updates via SSE                                                */
/* ------------------------------------------------------------------ */

function connectSse() {
  const dot = document.getElementById("live");
  const src = new EventSource(`/api/stream?token=${encodeURIComponent(TOKEN)}`);
  let timer = null;
  const refresh = () => {
    if (timer !== null) return;
    timer = setTimeout(() => {
      timer = null;
      currentRender?.();
    }, 500);
  };
  src.onopen = () => {
    dot.className = "live on";
    dot.title = "live updates: connected";
    refresh();
  };
  src.onerror = () => { dot.className = "live off"; dot.title = "live updates: reconnecting"; };
  src.onmessage = refresh;
}

if (!TOKEN) {
  app.innerHTML = missingTokenNotice();
} else {
  if (window.__AGENTTRACE_WORKTREE__) {
    document.getElementById("worktree-nav").hidden = false;
    setInterval(() => {
      const hash = location.hash || "#/worktree";
      if (hash.split("?")[0] === "#/worktree" && !document.hidden) currentRender?.();
    }, 5000);
  }
  router();
  connectSse();
}

/* Work review: task -> recorded checks -> source evidence -> portable handoff. */
function reviewHref(review, trace = false, span = null) {
  const q = new URLSearchParams({agent: review.adapter_id, session: review.session_id});
  if (span) q.set("span", span);
  return trace ? `#/trace/${encodeURIComponent(review.trace_id)}?${q}` : `#/review?${q}`;
}
function reviewCard(review, detail = false) {
  const statusClass = {failed: "error", passed: "ok", open: "incomplete"}[review.state] || "unknown";
  const checks = review.checks || [];
  const excerpt = (text, limit) => detail || text.length <= limit ? text : text.slice(0, limit) + "…";
  return `<article class="panel work-card">
    <div class="work-meta"><span class="badge ${statusClass}">${esc(review.label)}</span>
      <span>${esc(review.adapter_id)}</span><span class="dim">${esc(review.cwd || "Project not captured")}</span>
      <span class="dim">${esc(fmtTs(review.updated_at))}</span></div>
    <h1><a href="${esc(reviewHref(review))}">${esc(excerpt(review.task || "Task text not captured", 180))}</a></h1>
    <div class="work-conclusion"><span class="dim">Agent says · unverified self-report</span>
      <p>${esc(excerpt(review.conclusion || "No conclusion captured.", 400))}</p></div>
    <p class="work-next">${esc(review.next_action)}</p>
    ${checks.length ? `<div class="work-checks">${checks.map(c => `<div class="work-check">
      <span class="badge ${c.state === "failed" ? "error" : c.state === "passed" ? "ok" : "unknown"}">${esc(c.state)}</span>
      <a class="mono" href="${esc(reviewHref(review, true, c.span_id))}">${esc(c.command)}</a>
      ${detail ? `<pre class="body">${esc(c.output_excerpt || "No output captured.")}</pre><small class="dim">span ${esc(c.span_id)}</small>` : ""}
    </div>`).join("")}</div>` : '<p class="dim">No recognized check invocation recorded in this turn.</p>'}
    ${(review.failures || []).length ? `<details class="work-failures"><summary>${review.failures.length} recorded tool failures · may have recovered</summary>
      ${review.failures.map(f => `<p><a href="${esc(reviewHref(review, true, f.span_id))}">${esc(f.name)}</a> · ${esc(f.message)}</p>`).join("")}</details>` : ""}
    ${review.limited ? '<p class="note">Review was bounded. Omitted calls or bodies can prevent a verdict.</p>' : ""}
    <p class="note">${esc(review.scope)}</p>
    <div class="work-links"><a href="${esc(reviewHref(review))}">Review & handoff</a>
      ${review.trace_id ? `<a href="${esc(reviewHref(review, true))}">Inspect execution</a>` : ""}
      <span class="mono dim">${esc(review.session_id)}</span></div>
  </article>`;
}
async function renderWorkReview() {
  const isCurrent = renderGuard();
  const revision = ++reviewRevision, hash = location.hash;
  const q = new URLSearchParams(hash.split("?")[1] || "");
  const data = await api(`review?${q}`);
  if (revision !== reviewRevision || !isCurrent()) return;
  const single = q.has("session");
  const reviews = single ? [data] : (data.reviews || []);
  renderFormPage(`<section class="work-heading"><div><h1>Review agent work</h1>
    <p class="dim">What happened, what was checked, and where to look next.</p></div>
    ${single ? '<a href="#/review">← All work</a><button id="download-handoff">Download handoff</button>' : ""}</section>
    ${single ? "" : `<form id="review-filters" class="filters">
      <input id="review-search" aria-label="Search project or session" placeholder="Project, model or session" value="${esc(q.get("search") || "")}">
      <input id="review-agent" aria-label="Agent" placeholder="All agents" value="${esc(q.get("agent") || "")}">
      <button type="submit">Filter</button><a href="#/review">Show all</a></form>
      <p class="dim">${reviews.length} of ${data.total || 0} sessions · newest activity first · latest turn per session</p>`}
    ${reviews.map(r => reviewCard(r, single)).join("") || `<div class="panel"><h1>No work captured yet</h1>
      <p>Run an agent task, then <code>agenttrace index</code>. If a session is missing, run <code>agenttrace doctor</code> to check capture.</p>
      <a href="#/adapters">Inspect capture health</a></div>`}
    ${!single ? `<div class="work-pages">${Number(data.offset) > 0 ? '<button id="review-prev">← Newer</button>' : ""}
      ${data.has_more ? '<button id="review-next">Older →</button>' : ""}</div>` : ""}`,
    ...(single ? [] : ["review-search", "review-agent"]));
  document.getElementById("review-filters")?.addEventListener("submit", event => {
    event.preventDefault();
    const filters = new URLSearchParams();
    for (const [id, key] of [["review-search", "search"], ["review-agent", "agent"]]) {
      const value = document.getElementById(id).value.trim();
      if (value) filters.set(key, value);
    }
    location.hash = `#/review?${filters}`;
  });
  for (const [id, delta] of [["review-prev", -12], ["review-next", 12]]) {
    document.getElementById(id)?.addEventListener("click", () => {
      q.set("offset", Math.max(0, (Number(data.offset) || 0) + delta));
      location.hash = `#/review?${q}`;
    });
  }
  document.getElementById("download-handoff")?.addEventListener("click", () =>
    downloadMarkdown(data.handoff_markdown, "agent-work-review.md"));
}

function worktreeHref(q, updates) {
  const params = new URLSearchParams(q);
  for (const [key, value] of Object.entries(updates)) {
    if (value == null) params.delete(key);
    else params.set(key, value);
  }
  return "#/worktree?" + params;
}

async function renderRepository() {
  const isCurrent = renderGuard();
  const hash = location.hash;
  const revision = ++repositoryRevision;
  const q = new URLSearchParams(hash.split("?")[1] || "");
  const data = await api("worktree?" + q);
  if (revision !== repositoryRevision || !isCurrent()) return;
  const renderKey = hash + JSON.stringify(data);
  if (repositoryRenderKey === renderKey && app.querySelector("#refresh-repository")) return;
  repositoryRenderKey = renderKey;
  const expanded = new Set(Array.from(app.querySelectorAll(".repo-check[open]"), el => el.dataset.name));
  const statusClass = {passed: "ok", failed: "error", stale: "incomplete"}[data.state] || "unknown";
  const file = q.get("file");
  const selected = data.selected;
  const history = data.history;
  app.innerHTML = `
    <section class="panel work-card">
      <div class="work-meta"><span class="badge ${statusClass}">${esc(data.label)}</span>
        <span class="mono">${esc(data.branch || "detached")} · ${esc((data.head || "unborn").slice(0, 12))}</span></div>
      <h1>${esc(data.root.split("/").pop())}</h1>
      <p class="dim mono">${esc(data.root)}</p>
      ${data.staged_matches_worktree ? "" : '<p>Working copy includes changes outside the Git index.</p>'}
      ${data.unavailable ? `<p>${esc(data.unavailable)}</p>` : ""}
      ${data.policy_error ? `<p>${esc(data.policy_error)}</p>` : ""}
      <div class="work-links"><button id="refresh-repository">Refresh</button>
        <button id="download-repository">Download handoff</button><a href="#/review">Session archive</a></div>
    </section>
    <div class="repo-grid">
      <section class="panel work-card"><h2>${data.files.length} changed files</h2>
        ${data.files.map(f => `<p><span class="mono dim">${esc(f.index + f.worktree)}</span>
          <a aria-current="${f.path === file}" href="${esc(worktreeHref(q, {file: f.path}))}">${esc(f.path)}</a></p>`).join("")
          || '<p class="dim">The worktree has no changes.</p>'}</section>
      <section class="panel work-card"><h2>${file ? esc(file) : "Diff preview"}</h2>
        ${data.diff ? Object.entries(data.diff).filter(([, patch]) => patch).map(([area, patch]) =>
            `<h3>${esc(area)}</h3><pre class="body">${esc(patch)}</pre>`).join("") || '<p>No textual diff.</p>'
          : '<p class="dim">Select a changed file.</p>'}</section>
    </div>
    <section class="panel work-card"><h2>Local checks</h2>
      ${data.checks.map(c => `<details class="work-check repo-check" data-name="${esc(c.name)}"${expanded.has(c.name) ? " open" : ""}>
        <summary><b>${esc(c.name)}</b> · ${esc(c.state)}${c.required ? " · required" : ""}</summary>
        <p class="mono">${esc((c.argv || []).join(" "))}</p>
        ${c.id ? `<p>Run #${esc(c.id)} · exit ${esc(c.exit_code ?? "unavailable")} · snapshot ${esc((c.fingerprint || "").slice(0, 12))}</p>` : ""}
        <pre class="body">${esc(c.output || "No recorded output.")}</pre>
        ${c.trace_id && c.session_id ? `<a href="${esc(reviewHref(c, true))}">Open source turn</a>` : ""}
        </details>`).join("") || '<p>Record a check with <code>agenttrace check NAME -- PROGRAM [ARG ...]</code>.</p>'}
    </section>
    <section class="panel work-card"><h2>${data.session_selected ? "Selected session" : "Recent project activity"}</h2>
      ${data.sessions.map(s => `<a class="repo-session" href="${esc(worktreeHref(q,
        {agent: s.adapter_id, session: s.session_id, from_turn: null}))}">${esc(s.adapter_id)} · ${esc(s.session_id)}</a>`).join("")}
      ${selected ? '<p class="dim">Historical trace checks have no code snapshot binding.</p>' : '<p>No indexed sessions for this worktree.</p>'}
      ${history.turns.map(turn => `<div class="repo-turn">
        ${reviewCard(turn, true)}
        <a href="${esc(worktreeHref(q, {agent: turn.adapter_id, session: turn.session_id, from_turn: turn.trace_id}))}">Start history here</a>
      </div>`).join("")}
      ${history.limited ? `<p>Showing ${history.turns.length} of ${history.total} turns.</p>` : ""}
    </section>`;
  document.getElementById("refresh-repository")?.addEventListener("click", () => currentRender?.());
  document.getElementById("download-repository")?.addEventListener("click", () =>
    downloadMarkdown(data.handoff_markdown, "agent-worktree-review.md"));
}

function downloadMarkdown(text, name) {
  const blob = new Blob([text || ""], {type: "text/markdown;charset=utf-8"});
  const url = URL.createObjectURL(blob), anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = name;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
