// The dashboard's router, tested where it has actually broken.
//
// Two bugs shipped that no server test and no API test could see, because both
// were in the ROUTE -> RENDERER mapping:
//   * a session is identified by a file path, so its route holds percent-escapes
//     and the page escaped them a second time (%2F -> %252F): every session page
//     404'd;
//   * the route was taken from the whole hash, so `#/traces?agent=pi` was a route
//     name with no renderer and the Traces filter silently showed the Overview.
//
// This drives the real router with a DOM shim and asserts which API path each
// hash asks for, which is exactly the mapping that was wrong.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const src = readFileSync(new URL("../server/static/app.js", import.meta.url), "utf8");

function load(hash, { request, defer = setTimeout, cancel = clearTimeout, queryAll = () => [] } = {}) {
  const els = {};
  const mk = (id) => (els[id] ||= {
    id, innerHTML: "", dataset: {}, style: {}, value: "", textContent: "",
    classList: { add() {}, remove() {}, toggle() {} },
    listeners: {},
    addEventListener(name, fn) { this.listeners[name] = fn; },
    querySelectorAll: selector => queryAll(selector, id), querySelector: () => null,
    contains(node) { return this.querySelectorAll(".tabs button").includes(node); },
    closest: () => null,
    focus() { document.activeElement = this; },
    setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; },
  });
  const calls = [];
  const alerts = [];
  const document = {
    getElementById: (id) => mk(id),
    querySelectorAll: selector => queryAll(selector),
    querySelector: () => null,
  };
  let html = "";
  Object.defineProperty(mk("app"), "innerHTML", {
    get: () => html,
    set(value) {
      for (const [, id] of html.matchAll(/id="([^"]+)"/g)) {
        if (document.activeElement === els[id]) document.activeElement = null;
        delete els[id];
      }
      html = value;
    },
  });
  const window = { __AGENTTRACE_TOKEN__: "t", addEventListener() {} };
  const location = { search: "?token=t", hash };
  let stream;
  class EventSource { constructor() { stream = this; } }
  // Minimal valid payloads per endpoint: a renderer that throws on an EMPTY
  // dataset would fail here too, which is the fresh-install case.
  const shapes = [
    [/\/api\/review/, { reviews: [], total: 0 }],
    [/\/api\/overview/, { traces: 0, spans: 0, errors: 0, sessions: 0,
                            tokens: {}, task_duration_ms: {}, per_agent: [] }],
    [/\/api\/traces\?/, { traces: [], total: 0 }],
    [/\/api\/traces\//, { trace_id: "abc123", spans: [], events: [],
                            tokens: {}, adapter_id: "pi" }],
    [/\/api\/sessions\?/, { sessions: [], total: 0 }],
    [/\/api\/sessions\//, { session_id: "s", turns: [], turn_count: 0,
                              tokens: {}, models: {} }],
    [/\/api\/adapters/, { adapters: [], ingest_files: [], coverage_warnings: [] }],
    [/\/api\/datasets\//, { dataset_id: "d", name: "d", version: 1, examples: [] }],
    [/\/api\/datasets/, { datasets: [] }],
    [/\/api\/experiments\//, { experiment_id: "e", name: "e", runs: [],
                                 evaluator_ids: {} }],
    [/\/api\/experiments/, { experiments: [] }],
    [/\/api\/evaluators/, { evaluators: [] }],
  ];
  const fetch = async (url, options) => {
    const asked = String(url);
    calls.push(asked);
    const payload = await request?.(asked, options);
    if (payload instanceof Response) return payload;
    const hit = shapes.find(([re]) => re.test(asked));
    return { ok: true, status: 200,
             json: async () => payload ?? (hit ? hit[1] : {}), text: async () => "" };
  };
  const body = src.replace(/\n  router\(\);\n  connectSse\(\);/, "\n")
    + "\nreturn { router, connectSse };";
  const { router, connectSse } = new Function(
    "document", "window", "location", "EventSource", "fetch", "setTimeout", "clearTimeout", "alert", body
  )(document, window, location, EventSource, fetch, defer, cancel, message => alerts.push(message));
  connectSse();
  return { router, calls, els, location, stream, document, alerts };
}

async function routeFor(hash) {
  const { router, calls, els } = load(hash);
  await router();
  await flush();
  return { calls, html: els.app.innerHTML };
}

const SESSION = "/Users/ray/.pi/agent/sessions/--slug--/2026-10-17T02-46-10-412Z_abc.jsonl";

// 1. overview
{
  const { calls } = await routeFor("#/overview");
  assert.ok(calls.some((u) => u.includes("/api/overview")), `overview: ${calls}`);
}

// 2. the Traces page WITH a query — the bug that showed the Overview instead
{
  const { calls, html } = await routeFor("#/traces?agent=pi&status=ok");
  assert.ok(calls.some((u) => u.includes("/api/traces?")),
    `a filtered traces URL must reach the traces API, asked for: ${calls}`);
  assert.ok(!calls.some((u) => u.includes("/api/overview")),
    "and must not fall through to the overview API");
  assert.ok(/id="f-agent"/.test(html), "the filter controls should be rendered");
}

test("trace durations carry rounded seconds into the next minute", async () => {
  const cases = [
    [null, "—"], [0, "0ms"], [1250, "1.3s"], [60000, "1m00s"],
    [119499, "1m59s"], [119500, "2m00s"], [120000, "2m00s"],
    [179750, "3m00s"],
  ];
  const traces = cases.map(([duration_ms], i) => ({
    trace_id: `trace-${i}`, adapter_id: "pi", name: "turn", status: "ok",
    span_count: 1, tokens: {}, duration_ms,
  }));
  const { router, els } = load("#/traces", {
    request: () => ({ traces, total: traces.length }),
  });
  await router();
  const durations = [...els.app.innerHTML.matchAll(/<td class="mono">([^<]*)<\/td>\s*<\/tr>/g)]
    .map(([, duration]) => duration);
  assert.deepEqual(durations, cases.map(([, formatted]) => formatted));
});

// 3. a session id with slashes: escaped ONCE, never twice
{
  const { calls } = await routeFor(`#/session/${encodeURIComponent(SESSION)}`);
  const asked = calls.find((u) => u.includes("/api/sessions/"));
  assert.ok(asked, `session: ${calls}`);
  assert.ok(!asked.includes("%252F"),
    `the id must not be double-escaped: ${asked.slice(0, 90)}`);
  const encoded = asked.slice(asked.indexOf("/api/sessions/") + "/api/sessions/".length)
    .split("?")[0];
  assert.equal(decodeURIComponent(encoded), SESSION,
    "one decode must give the session id back");
}

test("session detail only shows work shares for measured, trusted turns", async () => {
  const durations = [60000, 750, 250, 0, null];
  const detail = {
    session_id: "demo", adapter_id: "pi", turn_count: durations.length,
    work_ms: 1000, wall_ms: 60000, tokens: {},
    start: "2026-01-01T00:00:00Z", end: "2026-01-01T00:01:00Z",
    turns: durations.map((duration_ms, i) => ({
      trace_id: `turn-${i}`, duration_ms, interrupted: i === 0,
      start: `2026-01-01T00:00:0${i}Z`,
      status: duration_ms === null ? "incomplete" : "ok", kinds: [], spans: 0, tokens: {},
    })),
  };
  const ui = load("#/session/demo", { request: () => detail });
  const readShares = async () => {
    await ui.router();
    const html = ui.els.app.innerHTML;
    const bars = [...html.matchAll(/<span class="turn-share mono dim">([^<]+)<\/span>/g)];
    const rows = [...html.matchAll(/<tr class="clickable" data-trace="turn-\d+">([\s\S]*?)<\/tr>/g)];
    const table = rows.map(([, row]) => [...row.matchAll(/<td[^>]*>([^<]*)<\/td>/g)][3]?.[1]);
    return [bars.map(match => match[1]), table];
  };
  const expected = ["—", "75.0%", "25.0%", "0.0%", "—"];
  assert.deepEqual(await readShares(), [expected, expected]);
  detail.turns = [detail.turns[3]];
  detail.turn_count = 1;
  detail.work_ms = 0;
  assert.deepEqual(await readShares(), [["—"], ["—"]]);
});

test("session wall strip preserves sub-millisecond gaps and skips untimed turns", async () => {
  const start = "2026-01-01T01:00:00.0001+01:00";
  const end = "2026-01-01T00:00:00.000900Z";
  const detail = {
    session_id: "demo", adapter_id: "pi", work_ms: 0, wall_ms: 0, tokens: {},
    start, end, turn_count: 4,
    turns: [
      ["first", start, "2026-01-01T00:00:00.0003Z"],
      ["later", "2026-01-01T00:00:00.0005Z", "2026-01-01T00:00:00.0007Z"],
      ["endpoint", null, end],
      ["untimed", "not-a-timestamp", null],
    ].map(([trace_id, start, end]) => ({
      trace_id, start, end, status: "ok", kinds: [], spans: 0, tokens: {},
    })),
  };
  const ui = load("#/session/demo", { request: () => detail });
  const bars = () => [...ui.els.app.innerHTML.matchAll(
    /class="wall-block [^"]*"\s+style="left:([^;]+)%;width:([^"]+)%"/g,
  )].map(([, left, width]) => [left, width]);
  await ui.router();
  assert.deepEqual(bars(), [["0.000", "25.000"], ["50.000", "25.000"], ["99.850", "0.150"]]);
  assert.match(ui.els.app.innerHTML, /data-trace="untimed"/);

  detail.start = end;
  detail.turns = [detail.turns[2]];
  detail.turn_count = 1;
  await ui.router();
  assert.deepEqual(bars(), [["0.000", "0.150"]]);
});

// 4. trace / dataset / experiment routes
for (const [hash, api] of [
  ["#/trace/abc123", "/api/traces/abc123"],
  ["#/dataset/def456", "/api/datasets/def456"],
  ["#/experiment/ghi789", "/api/experiments/ghi789"],
]) {
  const { calls } = await routeFor(hash);
  assert.ok(calls.some((u) => u.includes(api)),
    `${hash} should ask for ${api}, asked for: ${calls}`);
}

const evaluationTraceId = "demo/turn?step#result%2F";
for (const [route, endpoint, detail] of [
  ["dataset", "datasets", { name: "d", version: 1, examples: [
    { example_id: "x", inputs: { task: "demo" }, metadata: { source_trace_id: evaluationTraceId } },
  ] }],
  ["experiment", "experiments", { name: "e", dataset_id: "d", runs: [
    { example_id: "x", trace_id: evaluationTraceId, status: "ok" },
  ] }],
]) {
  test(`${route} trace link round-trips a trace ID with URL delimiters`, async () => {
    const ui = load(`#/${route}/demo`, {
      request: url => url.startsWith(`/api/${endpoint}/demo?`) ? detail : undefined,
    });
    await ui.router();
    const link = ui.els.app.innerHTML.match(/href="(#\/trace\/[^"]+)"/);
    assert.ok(link, "the evaluation page should render a trace link");
    ui.location.hash = link[1];
    await ui.router();
    const asked = ui.calls.find(url => url.startsWith("/api/traces/"));
    assert.ok(asked, "the link should open the trace detail API");
    const path = new URL(asked, "http://localhost").pathname;
    assert.equal(decodeURIComponent(path.slice("/api/traces/".length)), evaluationTraceId);
  });
}

test("experiment verdict cells distinguish unmeasured scores from failures", async () => {
  const scores = {
    "det:budget": { passed: false, score: 0, confidence: 0, evidence: ["usage <not captured>"] },
    "llm:judge": { passed: false, score: 0, confidence: 0, error: 'judge "offline"' },
    "det:no_errors": { passed: false, score: 0, confidence: 1, evidence: ["span failed"] },
    "det:tests_pass": { passed: true, score: 1, confidence: 1 },
    "det:claimed_vs_actual": { passed: true, score: 0.5, confidence: 0.2 },
  };
  for (const [id, score] of Object.entries(scores)) score.evaluator_id = id;
  const detail = {
    name: "e", dataset_id: "d", dataset_version: 1,
    evaluator_ids: Object.fromEntries([...Object.keys(scores), "not-run"].map(id => [id, "1"])),
    runs: [{ example_id: "x", trace_id: "demo", status: "error", scores }],
  };
  const ui = load("#/experiment/demo", { request: () => detail });
  await ui.router();
  const html = ui.els.app.innerHTML;
  const row = html.match(/<tbody>\s*<tr>([\s\S]*?)<\/tr>/)?.[1] ?? "";
  const cells = [...row.matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].slice(3, -2);
  assert.deepEqual(cells.map(([, content]) => content.replace(/<[^>]*>/g, "")),
    ["no signal", "evaluator error", "❌ 0", "✅ 1", "✅ 0.5 ?", "—"]);
  assert.match(cells[0][0], /title="usage &lt;not captured&gt;"/);
  assert.match(cells[1][0], /title="judge &quot;offline&quot;"/);
  assert.match(cells[2][0], /title="span failed"/);
});

// 5. an unknown route lands on the overview rather than rendering nothing
{
  const { calls } = await routeFor("#/nonsense");
  assert.ok(calls.some((u) => u.includes("/api/overview")),
    `unknown route should fall back to the overview: ${calls}`);
}

function flush() { return new Promise(resolve => setImmediate(resolve)); }

function navigationRows(html, selector) {
  const selectors = selector.split(", ");
  return [...html.matchAll(/<(tr|div)\b([^>]*)>/g)].flatMap(([, tag, attrs]) => {
    const dataset = Object.fromEntries([...attrs.matchAll(/data-(\w+)="([^"]*)"/g)]
      .map(([, key, value]) => [key, value.replaceAll("&amp;", "&")]));
    const element = tag === "tr" ? tag : attrs.includes('class="turn-row ') ? ".turn-row" : "";
    return Object.keys(dataset).some(key => selectors.includes(`${element}[data-${key}]`))
      ? [{ dataset, addEventListener(name, fn) { this[name] = fn; } }] : [];
  });
}

const sharedSession = "会话/synthetic/%2F+";
const sharedTrace = "轮次/synthetic/%2F+";
const selectedAgent = "adapter/乙+%2F";

for (const hash of ["#/overview", "#/traces?page=2"]) {
  test(`${hash} opens the exact trace namespace from each row`, async () => {
    const traces = [
      ["other-adapter", sharedSession],
      [selectedAgent, sharedSession],
      [selectedAgent, ""],
      [selectedAgent, null],
    ].map(([adapter_id, session_id], i) => ({
      adapter_id, session_id, trace_id: sharedTrace, name: `row ${i}`, tokens: {},
    }));
    let rows;
    const ui = load(hash, {
      queryAll(selector) {
        if (selector !== "tr[data-trace]") return [];
        return rows = navigationRows(ui.els.app.innerHTML, selector);
      },
      request(url) {
        if (url.startsWith("/api/traces?")) return { traces, total: 104 };
      },
    });
    for (const [i, trace] of traces.entries()) {
      ui.location.hash = hash;
      await ui.router();
      assert.equal(rows.length, traces.length);
      rows[i].click();
      await ui.router();
      const { pathname, searchParams } = new URL(ui.calls.at(-1), "http://localhost");
      assert.equal(pathname, `/api/traces/${encodeURIComponent(sharedTrace)}`);
      assert.equal(searchParams.get("agent"), trace.adapter_id);
      assert.equal(searchParams.get("session"), trace.session_id);
      assert.equal(searchParams.get("sessionless"), trace.session_id === null ? "1" : null);
    }
  });
}

test("clicking a session row resolves that adapter when two rows share the same session ID", async () => {
  let rows;
  const ui = load("#/sessions", {
    queryAll(selector) {
      if (selector !== "tr[data-session]") return [];
      return rows = navigationRows(ui.els.app.innerHTML, selector);
    },
    request(url) {
      if (url.startsWith("/api/sessions?")) {
        return { total: 2, sessions: ["other-adapter", selectedAgent].map(adapter_id => ({
          adapter_id, session_id: sharedSession, tokens: {}, trace_count: 1,
        })) };
      }
      return { adapter_id: selectedAgent, session_id: sharedSession, turns: [], tokens: {} };
    },
  });
  await ui.router();
  assert.equal(rows.length, 2);
  rows[1].click();
  await ui.router();
  const asked = new URL(ui.calls.at(-1), "http://localhost");
  assert.equal(asked.pathname, `/api/sessions/${encodeURIComponent(sharedSession)}`);
  assert.equal(asked.searchParams.get("agent"), selectedAgent);
  assert.match(ui.els.app.innerHTML, /conversation <span class="mono dim">adapter\/乙\+%2F<\/span>/);
});

test("both the timeline and table open a turn with the session's resolved namespace", async () => {
  let rows;
  const ui = load(`#/session/${encodeURIComponent(sharedSession)}`, {
    queryAll(selector) {
      if (!selector.includes("[data-trace]")) return [];
      return rows = navigationRows(ui.els.app.innerHTML, selector);
    },
    request(url) {
      if (url.startsWith("/api/sessions/")) {
        return { adapter_id: selectedAgent, session_id: sharedSession, tokens: {},
          turns: [{ trace_id: sharedTrace, kinds: [], tokens: {} }] };
      }
    },
  });
  const sessionHash = ui.location.hash;
  for (const rowIndex of [0, 1]) {
    ui.location.hash = sessionHash;
    await ui.router();
    assert.equal(rows.length, 2);
    rows[rowIndex].click();
    await ui.router();
    const asked = new URL(ui.calls.at(-1), "http://localhost");
    assert.equal(asked.pathname, `/api/traces/${encodeURIComponent(sharedTrace)}`);
    assert.equal(asked.searchParams.get("agent"), selectedAgent);
    assert.equal(asked.searchParams.get("session"), sharedSession);
  }
});

test("an empty filtered trace page keeps adapter choices and the active selection", async () => {
  const ui = load("#/traces?agent=pi&status=error", {
    request: () => ({ traces: [], total: 0, available_adapters: ["hermes", "pi"] }),
  });
  await ui.router();
  const asked = new URL(ui.calls.at(-1), "http://localhost");
  assert.equal(asked.searchParams.get("include_adapters"), "1");
  assert.equal(asked.searchParams.get("agent"), "pi");
  assert.equal(asked.searchParams.get("status"), "error");
  assert.match(ui.els.app.innerHTML, /<option value="hermes"[^>]*>hermes<\/option>/);
  assert.match(ui.els.app.innerHTML, /<option value="pi" selected>pi<\/option>/);
  assert.match(ui.els.app.innerHTML, /no traces/);
});

test("a trace filter bookmark keeps its selected adapter even after that adapter disappears", async () => {
  const ui = load("#/traces?agent=retired", {
    request: () => ({ traces: [], total: 0, available_adapters: ["pi"] }),
  });
  await ui.router();
  assert.match(ui.els.app.innerHTML, /<option[^>]*\bselected[^>]*>retired<\/option>/);
  assert.match(ui.els.app.innerHTML, /<option[^>]*>pi<\/option>/);
});

function pageLink(ui, label) {
  return [...ui.els.app.innerHTML.matchAll(/<a href="([^"]+)">([^<]+)<\/a>/g)]
    .find(([, , text]) => text === label)?.[1].replaceAll("&amp;", "&");
}

test("trace pages show older matching rows and keep filters across navigation and live refresh", async () => {
  const traces = Array.from({ length: 205 }, (_, i) => ({
    trace_id: `trace-${i + 1}`, adapter_id: selectedAgent, status: "error", span_count: 1, tokens: {},
  }));
  const ui = liveDashboard(url => {
    const q = new URL(url, "http://localhost").searchParams;
    assert.equal(q.get("limit"), "100");
    assert.equal(q.get("agent"), selectedAgent);
    assert.ok(["error", "ok"].includes(q.get("status")));
    const offset = Number(q.get("offset"));
    const matching = q.get("status") === "error" ? traces : [];
    return { total: matching.length, traces: matching.slice(offset, offset + 100) };
  }, `#/traces?agent=${encodeURIComponent(selectedAgent)}&status=error`);
  const html = () => ui.els.app.innerHTML;

  await ui.router();
  assert.match(html(), /1–100 of 205 traces/);
  assert.equal(pageLink(ui, "Previous"), undefined);
  const second = pageLink(ui, "Next");
  assert.ok(second);
  ui.location.hash = second;
  await ui.router();
  assert.match(html(), /101–200 of 205 traces/);
  assert.match(html(), /data-trace="trace-101"/);
  assert.doesNotMatch(html(), /data-trace="trace-100"/);
  ui.stream.onmessage();
  await ui.tick();
  assert.equal(ui.location.hash, second);
  assert.equal(new URL(ui.calls.at(-1), "http://localhost").searchParams.get("offset"), "100");
  assert.match(html(), /101–200 of 205 traces/);

  ui.location.hash = pageLink(ui, "Next");
  await ui.router();
  assert.match(html(), /201–205 of 205 traces/);
  assert.equal(pageLink(ui, "Next"), undefined);
  assert.equal(pageLink(ui, "Previous"), second);

  ui.els["f-agent"].value = selectedAgent;
  ui.els["f-status"].value = "ok";
  ui.els["f-status"].listeners.change();
  await ui.router();
  const q = new URL(ui.calls.at(-1), "http://localhost").searchParams;
  assert.equal(q.get("agent"), selectedAgent);
  assert.equal(q.get("status"), "ok");
  assert.equal(q.get("offset"), "0");
  assert.match(html(), /no traces/);
});

test("trace page bookmarks tolerate invalid page numbers and offer recovery past the end", async () => {
  for (const page of ["0", "-1", "1.5", "2e1", "9007199254740991"]) {
    const { calls } = await routeFor(`#/traces?page=${page}`);
    const q = new URL(calls.at(-1), "http://localhost").searchParams;
    assert.equal(q.get("offset"), "0", page);
  }

  const ui = load("#/traces?agent=pi&status=ok&page=4", {
    request: () => ({ traces: [], total: 101 }),
  });
  await ui.router();
  assert.equal(new URL(ui.calls.at(-1), "http://localhost").searchParams.get("offset"), "300");
  assert.match(ui.els.app.innerHTML, /No traces on this page/);
  assert.equal(pageLink(ui, "First page"), "#/traces?agent=pi&status=ok");
});

test("sessions beyond the latest 100 remain reachable and refresh on their own page", async () => {
  const sessions = Array.from({ length: 101 }, (_, i) => ({
    session_id: `session-${i + 1}`, adapter_id: "pi", trace_count: 1, tokens: {},
  }));
  const ui = liveDashboard(url => {
    const { pathname, searchParams } = new URL(url, "http://localhost");
    assert.equal(pathname, "/api/sessions");
    assert.equal(searchParams.get("limit"), "100");
    const offset = Number(searchParams.get("offset"));
    return { total: sessions.length, sessions: sessions.slice(offset, offset + 100) };
  }, "#/sessions");
  const html = () => ui.els.app.innerHTML;

  await ui.router();
  assert.equal(pageLink(ui, "Next"), "#/sessions?page=2");
  assert.match(html(), /1–100 of 101 sessions/);
  assert.doesNotMatch(html(), /data-session="session-101"/);
  assert.equal(pageLink(ui, "Previous"), undefined);

  ui.location.hash = pageLink(ui, "Next");
  await ui.router();
  assert.match(html(), /101–101 of 101 sessions/);
  assert.match(html(), /data-session="session-101"/);
  assert.doesNotMatch(html(), /data-session="session-100"/);
  assert.equal(pageLink(ui, "Previous"), "#/sessions");
  assert.equal(pageLink(ui, "Next"), undefined);

  ui.stream.onmessage();
  await ui.tick();
  assert.equal(new URL(ui.calls.at(-1), "http://localhost").searchParams.get("offset"), "100");
  assert.match(html(), /data-session="session-101"/);

  sessions.pop();
  ui.stream.onmessage();
  await ui.tick();
  assert.equal(ui.location.hash, "#/sessions?page=2");
  assert.match(html(), /No sessions on this page/);
  assert.equal(pageLink(ui, "First page"), "#/sessions");
  ui.location.hash = pageLink(ui, "First page");
  await ui.router();
  assert.match(html(), /1–100 of 100 sessions/);
  assert.equal(pageLink(ui, "Next"), undefined);
});

test("an invalid sessions page bookmark shows the first page and an empty store has no pager", async () => {
  const { calls, html } = await routeFor("#/sessions?page=9007199254740991");
  assert.equal(new URL(calls.at(-1), "http://localhost").searchParams.get("offset"), "0");
  assert.match(html, /no sessions/);
  assert.doesNotMatch(html, /Session pages/);
});

function liveDashboard(request, hash = "#/overview", queryAll) {
  const timers = new Map();
  let nextId = 0;
  const ui = load(hash, {
    request, queryAll,
    defer(fn, ms) {
      assert.equal(ms, 500);
      timers.set(++nextId, fn);
      return nextId;
    },
    cancel(id) { timers.delete(id); },
  });
  return {
    ...ui, timers,
    async tick() {
      const entry = timers.entries().next().value;
      assert.ok(entry, "expected a scheduled refresh");
      timers.delete(entry[0]);
      entry[1]();
      await flush();
    },
  };
}

test("opening and reconnecting the stream each catch up without a change frame", async () => {
  const ui = liveDashboard();
  await ui.router();
  await flush();
  assert.equal(ui.calls.length, 2);
  ui.stream.onopen();
  await ui.tick();
  assert.equal(ui.calls.length, 4);
  ui.stream.onerror();
  assert.equal(ui.els.live.className, "live off");
  ui.stream.onopen();
  await ui.tick();
  assert.equal(ui.calls.length, 6);
  assert.equal(ui.els.live.className, "live on");
});

test("a burst cannot postpone refresh and slow reads get just one follow-up", async () => {
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  const ui = liveDashboard(() => blocked);
  ui.router();
  assert.equal(ui.calls.length, 2);
  try {
    ui.stream.onmessage();
    const original = [...ui.timers.keys()];
    for (let i = 0; i < 20; i++) ui.stream.onmessage();
    assert.deepEqual([...ui.timers.keys()], original);
    await ui.tick();
    ui.stream.onmessage();
    await ui.tick();
    assert.equal(ui.calls.length, 2);
  } finally {
    release();
  }
  await flush();
  assert.equal(ui.calls.length, 4);
});

test("a slow response from the previous route cannot overwrite the current page", async () => {
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  const ui = liveDashboard(url => url.includes("/api/overview") ? blocked : undefined);
  ui.router();
  ui.stream.onmessage();
  await ui.tick();
  ui.location.hash = "#/sessions";
  await ui.router();
  await flush();
  assert.match(ui.els.app.innerHTML, /<h1>sessions<\/h1>/);
  release();
  await flush();
  assert.match(ui.els.app.innerHTML, /<h1>sessions<\/h1>/);
  assert.equal(ui.calls.filter(url => url.includes("/api/overview")).length, 1);
});

test("returning to the same hash still rejects errors from the previous visit", async () => {
  let reject;
  const first = new Promise((_, fail) => { reject = fail; });
  let sessionsRequests = 0;
  const { router, location, els } = load("#/sessions", {
    request(url) {
      if (url.includes("/api/sessions?") && sessionsRequests++ === 0) return first;
    },
  });
  router();
  location.hash = "#/overview";
  await router();
  location.hash = "#/sessions";
  await router();
  await flush();
  assert.match(els.app.innerHTML, /<h1>sessions<\/h1>/);
  reject(new Error("obsolete request failed"));
  await flush();
  assert.match(els.app.innerHTML, /<h1>sessions<\/h1>/);
});

test("reconnect refreshes Work Review while preserving a focused filter and caret", async () => {
  const ui = liveDashboard(undefined, "#/review");
  await ui.router();
  const filter = ui.els["review-search"];
  filter.value = "draft search";
  filter.setSelectionRange(2, 4);
  filter.closest = () => ui.els["review-filters"];
  filter.focus();
  ui.stream.onopen();
  await ui.tick();
  const updated = ui.els["review-search"];
  assert.equal(ui.calls.length, 2);
  assert.notEqual(updated, filter);
  assert.equal(updated.value, "draft search");
  assert.equal(ui.document.activeElement, updated);
  assert.deepEqual([updated.selectionStart, updated.selectionEnd], [2, 4]);
});

test("reconnect preserves blurred dataset drafts without carrying them across visits", async () => {
  const ui = liveDashboard(undefined, "#/datasets");
  await ui.router();
  ui.els["ds-name"].value = "new dataset";
  ui.els["ds-desc"].value = "unsaved description";
  ui.stream.onopen();
  await ui.tick();
  assert.equal(ui.els["ds-name"].value, "new dataset");
  assert.equal(ui.els["ds-desc"].value, "unsaved description");
  ui.location.hash = "#/sessions";
  await ui.router();
  ui.location.hash = "#/datasets";
  await ui.router();
  assert.equal(ui.els["ds-name"].value, "");
});

test("a failed batch does not release its slot while a sibling read is pending", async () => {
  let fail, release;
  const rejected = new Promise((_, reject) => { fail = reject; });
  const blocked = new Promise(resolve => { release = resolve; });
  let firstOverview = true, firstTraces = true;
  const ui = liveDashboard(url => {
    if (firstOverview && url.includes("/api/overview")) { firstOverview = false; return rejected; }
    if (firstTraces && url.includes("/api/traces?")) { firstTraces = false; return blocked; }
  });
  ui.router();
  ui.stream.onmessage();
  await ui.tick();
  fail(new Error("overview failed"));
  await flush();
  assert.equal(ui.calls.length, 2);
  release();
  await flush();
  assert.equal(ui.calls.length, 4);
  assert.match(ui.els.app.innerHTML, /recent traces/);
});

for (const [hash, control, event] of [
  ["#/dataset/d", "from-trace", "submit"],
  ["#/experiment/e", "run-exp", "click"],
  ["#/experiment/e", "attach-run", "click"],
  ["#/datasets", "new-ds", "submit"],
  ["#/experiments", "new-exp", "submit"],
]) {
  test(`${control} reports a failed POST and keeps the current page`, async () => {
    const error = '{"error":"synthetic API rejection"}';
    const ui = liveDashboard((_, options) => {
      if (options?.method === "POST") return new Response(error, { status: 400 });
    }, hash);
    await ui.router();
    const html = ui.els.app.innerHTML;
    const callCount = ui.calls.length;
    await ui.els[control].listeners[event]({ preventDefault() {} });
    assert.deepEqual(ui.alerts, [`Error: 400 ${error}`]);
    assert.equal(ui.location.hash, hash);
    assert.equal(ui.els.app.innerHTML, html);
    assert.equal(ui.calls.length, callCount + 1);
  });

  test(`${control} completing after navigation leaves the new page alone`, async () => {
    let release;
    const blocked = new Promise(resolve => { release = resolve; });
    const ui = liveDashboard((_, options) => options?.method === "POST" ? blocked : undefined, hash);
    await ui.router();
    const submitted = ui.els[control].listeners[event]({ preventDefault() {} });
    ui.location.hash = "#/sessions";
    await ui.router();
    const callCount = ui.calls.length;
    release();
    await submitted;
    await flush();
    assert.equal(ui.calls.length, callCount);
    assert.equal(ui.location.hash, "#/sessions");
    assert.match(ui.els.app.innerHTML, /<h1>sessions<\/h1>/);
  });
}

test("a failed attachment keeps the draft for retry and does not alert a later visit", async () => {
  let fail;
  const submissions = [];
  const ui = liveDashboard((_, options) => {
    if (options?.method !== "POST") return;
    submissions.push(JSON.parse(options.body));
    return new Promise((_, reject) => { fail = reject; });
  }, "#/experiment/e");
  await ui.router();
  ui.els["at-example"].value = "example-a";
  ui.els["at-trace"].value = "trace-a";
  const submitted = ui.els["attach-run"].listeners.click();
  ui.stream.onopen();
  await ui.tick();
  fail(new Error("attachment failed"));
  await submitted;
  assert.deepEqual(ui.alerts, ["Error: attachment failed"]);
  assert.equal(ui.els["at-example"].value, "example-a");
  assert.equal(ui.els["at-trace"].value, "trace-a");

  const retry = ui.els["attach-run"].listeners.click();
  ui.location.hash = "#/sessions";
  await ui.router();
  ui.location.hash = "#/experiment/e";
  await ui.router();
  fail(new Error("obsolete attachment failed"));
  await retry;
  assert.deepEqual(ui.alerts, ["Error: attachment failed"]);
  assert.deepEqual(submissions, Array(2).fill({ example_id: "example-a", trace_id: "trace-a" }));
});

function traceFixture(hash, beforeRead) {
  const controls = (key, values) => values.map(value => {
    const node = {
      dataset: { [key]: value }, style: {}, selected: false,
      classList: { toggle(_, enabled) { node.selected = enabled; } },
      addEventListener(_, fn) { this.click = fn; },
    };
    return node;
  });
  const rows = controls("span", ["first", "second/2"]);
  let tabs, panes;
  function replaceTabs() {
    tabs = controls("tab", ["input", "output", "raw"]);
    panes = controls("pane", ["input", "output", "raw"]);
  }
  replaceTabs();
  const makeSpan = (span_id, output) => ({
    span_id, name: span_id, kind: "llm", tokens: {}, output, start: "2026-11-27T00:00:00Z",
  });
  const snapshot = { trace_id: "shared", tokens: {}, events: [],
    spans: [makeSpan("first", "first output"), makeSpan("second/2", "second output")] };
  const ui = liveDashboard(async url => {
    if (!url.includes("/api/traces/")) return;
    await beforeRead?.();
    return structuredClone(snapshot);
  }, hash,
    (selector, id) => selector === ".wf-row" ? rows
      : id === "span-detail" && selector === ".tabs button" ? tabs
      : id === "span-detail" && selector === ".tab-pane" ? panes : []);
  return { ...ui, rows, get tabs() { return tabs; }, get panes() { return panes; },
    snapshot, makeSpan, replaceTabs };
}

test("the waterfall only formats span payloads when their tabs are opened", async () => {
  const ui = traceFixture("#/trace/shared");
  const output = { result: "<synthetic> & Unicode 结果", lines: [1, 2] };
  ui.snapshot.spans[0].output = output;
  ui.snapshot.spans[0].input = "visible input";
  await ui.router();
  assert.match(ui.els.app.innerHTML, /visible input/);
  assert.doesNotMatch(ui.els.app.innerHTML, /synthetic&gt; &amp; Unicode/);
  let writes = 0;
  let text;
  Object.defineProperty(ui.panes[1], "textContent", {
    get: () => text,
    set(value) { writes++; text = value; },
  });
  ui.tabs[1].click();
  assert.equal(ui.panes[1].textContent, JSON.stringify(output, null, 2));
  assert.equal(ui.panes[1].style.display, "block");
  ui.tabs[0].click();
  assert.equal(ui.panes[1].style.display, "none");
  ui.tabs[1].click();
  assert.equal(ui.panes[1].textContent, JSON.stringify(output, null, 2));
  assert.equal(writes, 1);
  ui.tabs[2].click();
  assert.deepEqual(JSON.parse(ui.panes[2].textContent), ui.snapshot.spans[0]);
});

test("span clicks read from the current snapshot and a pending refresh keeps the newest span and tab", async () => {
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  let reads = 0;
  const ui = traceFixture("#/trace/shared?agent=codex&session=%2Fsessions%2Fa",
    () => ++reads === 2 ? blocked : undefined);
  await ui.router();
  ui.stream.onmessage();
  await ui.tick();
  assert.equal(reads, 2);
  const detail = ui.els["span-detail"];
  const detachedInput = ui.tabs[0];
  let detailHtml = detail.innerHTML;
  Object.defineProperty(detail, "innerHTML", {
    get: () => detailHtml,
    set(value) { detailHtml = value; ui.replaceTabs(); },
  });
  ui.rows[1].click();
  ui.tabs[1].click();
  assert.match(detail.innerHTML, /<h2>.*second\/2/);
  assert.equal(ui.rows[1].selected, true);
  assert.equal(ui.panes[1].style.display, "block");
  assert.equal(detail.contains(detachedInput), false);
  detachedInput.click();
  assert.equal(ui.calls.length, 2, "only the scheduled refresh reads the API");
  ui.snapshot.spans[1].output = "updated second output";
  release();
  await flush();
  assert.match(ui.els.app.innerHTML, /wf-row selected" data-span="second\/2"/);
  assert.match(ui.els.app.innerHTML, /data-pane="output" style="display:block">\s*updated second output/);
  for (const call of ui.calls) {
    const params = new URLSearchParams(call.split("?")[1]);
    assert.equal(params.get("agent"), "codex");
    assert.equal(params.get("session"), "/sessions/a");
  }
  ui.location.hash = "#/trace/shared?agent=pi&session=%2Fsessions%2Fb";
  await ui.router();
  assert.match(ui.els.app.innerHTML, /wf-row selected" data-span="first"/);
  assert.match(ui.els.app.innerHTML, /data-pane="input" style="display:block"/);
});

function waterfallRows(html) {
  return [...html.matchAll(/class="wf-row [^"]*" data-span="([^"]+)"\s*>\s*<div class="wf-name" style="padding-left:(\d+)px"/g)]
    .map(([, id, indent]) => [id, Number(indent)]);
}

test("the waterfall keeps normal trees ordered and shows every span in a parent cycle", async () => {
  const ui = traceFixture("#/trace/shared?span=second%2F2");
  const span = (id, parent_span_id, hour) => ({
    ...ui.makeSpan(id, `${id} output`), parent_span_id, start: `2026-11-27T${hour}:00:00Z`,
  });
  ui.snapshot.spans = [
    span("branch", "first", "00"),
    span("late child", "root", "06"),
    span("orphan", "absent", "05"),
    span("first", "second/2", "02"),
    span("root", null, "01"),
    span("second/2", "first", "03"),
    span("early child", "root", "04"),
  ];
  await ui.router();
  const html = ui.els.app.innerHTML;
  assert.deepEqual(waterfallRows(html), [
    ["root", 0], ["early child", 16], ["late child", 16], ["orphan", 0],
    ["first", 0], ["branch", 16], ["second/2", 16],
  ]);
  assert.match(html, /wf-row selected" data-span="second\/2"/);
  assert.match(html, /<h2>.*second\/2/);
  ui.rows[0].click();
  assert.match(ui.els["span-detail"].innerHTML, /<h2>.*first/);
});

test("the waterfall orders roots and siblings by timestamp, including sub-millisecond starts", async () => {
  const ui = traceFixture("#/trace/shared");
  const span = (id, parent_span_id, start, end = start) => ({
    ...ui.makeSpan(id, ""), parent_span_id, start, end,
  });
  ui.snapshot.spans = [
    span("later-root", null, "2026-11-27T00:05:00Z"),
    span("unknown-root", null, null),
    span("later-child", "earlier-root", "2026-11-27T00:01:00.000200Z"),
    span("equal-child", "earlier-root", "2026-11-27T01:01:00.0002+01:00"),
    span("earlier-root", null, "2026-11-27T01:00:00+01:00"),
    span("earlier-child", "earlier-root", "2026-11-27T01:01:00.0001+01:00"),
    span("end-only", "earlier-root", null, "2026-11-27T00:02:00Z"),
    span("invalid-child", "earlier-root", "not-a-timestamp"),
  ];
  await ui.router();
  const html = ui.els.app.innerHTML;
  assert.deepEqual(waterfallRows(html), [
    ["earlier-root", 0], ["earlier-child", 16], ["later-child", 16], ["equal-child", 16],
    ["end-only", 16], ["invalid-child", 16], ["later-root", 0], ["unknown-root", 0],
  ]);
  assert.match(html, /wf-row selected" data-span="earlier-root"/);
});

function waterfallBars(html) {
  return Object.fromEntries(html.split('data-span="').slice(1).map(row => [
    row.split('"')[0], row.match(/--wf-start:([\d.]+)%;--wf-end:([\d.]+)%/)?.slice(1).map(Number),
  ]));
}

test("waterfall bars preserve sub-millisecond gaps across a second boundary", async () => {
  const ui = traceFixture("#/trace/shared");
  const start = "2026-11-27T01:00:00.9997+01:00";
  const end = "2026-11-27T00:00:01.0005Z";
  const span = (id, start, end) => ({ ...ui.makeSpan(id, ""), start, end });
  Object.assign(ui.snapshot, { start, end, duration_ms: 0, spans: [
    span("first", start, "2026-11-27T00:00:00.9999Z"),
    span("second", "2026-11-26T19:00:01.0001-05:00", "2026-11-27T00:00:01.0003Z"),
    span("end-only", null, end),
    span("unknown-time", null, "not-a-timestamp"),
  ] });
  await ui.router();
  const html = ui.els.app.innerHTML;
  assert.deepEqual(waterfallBars(html), {
    first: [0, 75], second: [50, 25], "end-only": [100, 0], "unknown-time": undefined,
  });
  assert.doesNotMatch(html, /NaN%/);
});

test("waterfall bars use both time boundaries and keep endpoint spans on the track", async () => {
  const ui = traceFixture("#/trace/shared");
  const at = seconds => `2026-11-27T00:00:${seconds}Z`;
  const span = (id, start, end) => ({ ...ui.makeSpan(id, ""), start, end });
  Object.assign(ui.snapshot, { start: at("00"), end: at("40"), spans: [
    span("normal", at("10"), at("30")),
    span("open", at("20"), null),
    span("end-only", null, at("40")),
    span("instant", at("40"), at("40")),
    span("unknown-time", null, null),
  ] });
  await ui.router();
  const html = ui.els.app.innerHTML;
  assert.deepEqual(waterfallBars(html), {
    normal: [25, 25], open: [50, 50], "end-only": [100, 0], instant: [100, 0],
    "unknown-time": undefined,
  });
  assert.equal([...html.matchAll(/class="wf-bar /g)].length, 4);
  const css = readFileSync(new URL("../server/static/style.css", import.meta.url), "utf8");
  assert.match(css, /left:\s*min\(var\(--wf-start\),\s*calc\(100% - var\(--wf-min\)\)\)/);
  assert.match(css, /right:\s*var\(--wf-end\)/);
  assert.match(css, /min-width:\s*var\(--wf-min\)/);
});

test("the waterfall renders deeply nested spans without hiding their names behind indentation", async () => {
  const count = 6000;
  const ui = traceFixture(`#/trace/shared?span=span-${count - 1}`);
  ui.snapshot.spans = Array.from({ length: count }, (_, i) => ({
    ...ui.makeSpan(`span-${i}`, ""), parent_span_id: i ? `span-${i - 1}` : null,
  }));
  await ui.router();
  const html = ui.els.app.innerHTML;
  const rows = waterfallRows(html);
  assert.equal(rows.length, count);
  assert.ok(rows.every(([id], i) => id === `span-${i}`));
  assert.equal(rows.at(-1)[1], 128);
  assert.match(html, new RegExp(`wf-row selected" data-span="span-${count - 1}"`));
});

test("a missing deep-linked span remains selected if it later appears, without falling back to another span", async () => {
  const ui = traceFixture("#/trace/shared?span=later%2F3");
  await ui.router();
  assert.match(ui.els.app.innerHTML, /span later\/3 is not in this trace snapshot/);
  assert.doesNotMatch(ui.els.app.innerHTML, /wf-row selected/);
  ui.snapshot.spans.push(ui.makeSpan("later/3", "late output"));
  ui.stream.onmessage();
  await ui.tick();
  assert.match(ui.els.app.innerHTML, /wf-row selected" data-span="later\/3"/);
  ui.tabs[1].click();
  assert.equal(ui.panes[1].textContent, "late output");
});

console.log("PASS — dashboard routing: query strings, escaped session ids, "
  + "trace/dataset/experiment routes, unknown-route fallback");
