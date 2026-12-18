#!/usr/bin/env python3
"""OTLP import/export.

Two guarantees are pinned:

1. **Round trip is exact for our own data.** Export a trace, import it back,
   and every canonical field that carries meaning (ids, kind, status, tokens,
   model, input/output, error) must survive. If it does not, the OTel bridge
   is lossy and export is a lie.

2. **Foreign OTLP is imported, not rejected.** A payload from a plain OTel
   SDK app (GenAI semantic conventions, no agent_trace.* attributes) must
   produce valid canonical events with derived ids — and the parts OTLP
   cannot express (span kind, session) must be visibly absent, not invented.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from adapters.otlp import export_trace, export_traces, import_file, import_payload  # noqa: E402
from core.query import get_trace, list_traces  # noqa: E402
from core.schema.model import event_event_id, validate_event  # noqa: E402
from core.storage.indexer import Indexer  # noqa: E402
from core.storage.sqlite_store import TraceStore  # noqa: E402

fails: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}  {detail}")
        fails.append(name)


TS = "2026-10-17T10:00:%02d.000Z"


def v1(event: str, minute: int, **kw) -> dict:
    rec = {"v": 1, "ts": TS % minute, "agent": "hermes", "event": event,
           "session_id": "s1", "turn_id": "t1"}
    rec.update(kw)
    return rec


td = Path(tempfile.mkdtemp())
traces_dir = td / "traces"
traces_dir.mkdir()
(traces_dir / "a.jsonl").write_text("\n".join(json.dumps(r) for r in [
    v1("user_prompt", 0, ts="2026-10-17T10:00:00.001Z",
       request={"messages": [{"role": "user", "content": "fix it"}]}),
    v1("llm_request", 1, ts="2026-10-17T10:00:01.001Z", request_id="r1", model="gpt-4o",
       request={"messages": [], "approx_input_tokens": 12}),
    v1("tool_call", 2, tool={"name": "bash", "call_id": "c1",
                             "args": {"cmd": "pytest"}}),
    v1("tool_result", 3, tool={"name": "bash", "call_id": "c1", "status": "error"},
       response={"content": "1 failed"}, error={"type": "exit", "message": "rc=1"},
       duration_ms=250),
    v1("llm_response", 4, ts="2026-10-17T10:00:04.999Z", request_id="r1", model="gpt-4o",
       response={"content": "done",
                 "usage": {"input_tokens": 300, "output_tokens": 40,
                           "cache_read_tokens": 100, "cache_write_tokens": 25,
                           "total_tokens": 340}},
       duration_ms=1200),
    v1("llm_request", 5, request_id="orphan", model="gpt-4o"),  # never ends
]) + "\n", encoding="utf-8")

store = TraceStore(td / "otlp.db")
Indexer(store, [traces_dir]).scan_once()
trace = get_trace(store, list_traces(store)["traces"][0]["trace_id"])

payload = export_trace(trace)
container = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
check("export produces one resourceSpans envelope",
      list(payload) == ["resourceSpans"]
      and len(container) == len(trace["spans"]),
      f"{len(container)} vs {len(trace['spans'])}")
attrs_of = lambda s: {a["key"]: a["value"] for a in s["attributes"]}  # noqa: E731

llm = next(s for s in container if attrs_of(s).get("agent_trace.span_kind",
                                                 {}).get("stringValue") == "llm")
check("span ids are valid OTLP hex",
      len(llm["traceId"]) == 32 and len(llm["spanId"]) == 16
      and all(c in "0123456789abcdef" for c in llm["traceId"] + llm["spanId"]))
check("span times export as exact nanoseconds",
      (llm["startTimeUnixNano"], llm["endTimeUnixNano"])
      == ("1792231201001000000", "1792231204999000000"),
      str((llm["startTimeUnixNano"], llm["endTimeUnixNano"])))
check("GenAI semantic conventions emitted",
      attrs_of(llm).get("gen_ai.request.model", {}).get("stringValue") == "gpt-4o"
      and attrs_of(llm).get("gen_ai.usage.input_tokens", {}).get("intValue") == "300")
check("GenAI cache usage exports both standard fields and the legacy read alias",
      [attrs_of(llm).get(f"gen_ai.usage.{key}") for key in
       ("cache_read.input_tokens", "cache_creation.input_tokens", "cached_input_tokens")]
      == [{"intValue": "100"}, {"intValue": "25"}, {"intValue": "100"}])
check("session carried in our namespace",
      attrs_of(llm).get("agent_trace.session_id", {}).get("stringValue") == "s1")
check("parent link preserved for tool spans",
      any(s.get("parentSpanId") for s in container))
check("unclosed span exports without endTimeUnixNano",
      sum(1 for s in container if "endTimeUnixNano" not in s) == 1)
check("discrete events ride on the root span with exact nanoseconds",
      [e["timeUnixNano"] for s in container
       if attrs_of(s).get("agent_trace.span_kind") == {"stringValue": "task"}
       for e in s.get("events", [])]
      == ["1792231200001000000"])

# --- round trip -------------------------------------------------------------
round_tripped = import_payload(payload)
check("round-tripped events all validate",
      all(not validate_event(e) for e in round_tripped),
      "; ".join(p for e in round_tripped for p in validate_event(e))[:300])
# The synthetic task root is derived data: it is exported (so an OTel backend
# can render the trace) but NOT re-imported as an observation, because
# refresh_projections re-derives it from the children. Everything else must
# come back identically.
observed = [s for s in trace["spans"] if not s["synthetic"]]
check("observed span ids survive the round trip",
      {e["span_id"] for e in round_tripped if e["type"] == "span_start"}
      == {s["span_id"] for s in observed},
      str({e["span_id"] for e in round_tripped if e["type"] == "span_start"}))
check("trace id survives", {e["trace_id"] for e in round_tripped}
      == {trace["trace_id"]})
check("kind/name survive",
      {e["span"]["kind"] for e in round_tripped if e["type"] == "span_start"}
      == {s["kind"] for s in observed})
check("terminal statuses survive",
      {e["span"]["status"] for e in round_tripped if e["type"] == "span_end"}
      == {"ok", "error"})
projected_usage = {"input_tokens": 300, "output_tokens": 40, "cache_read_tokens": 100,
                   "cache_write_tokens": 25, "total_tokens": 340}
check("projected LLM span retains the full usage bag before export",
      any((s.get("attributes") or {}).get("usage") == projected_usage
          for s in observed if s["kind"] == "llm"))
check("projection-only OTLP round trip preserves the full usage bag",
      any((e["span"].get("attributes") or {}).get("usage") == projected_usage
          for e in round_tripped if e["type"] == "span_end" and e["span"]["kind"] == "llm"))
check("tool error message survives",
      any((e["span"].get("error") or {}).get("message") == "rc=1"
          for e in round_tripped if e["type"] == "span_end"))
check("discrete events survive as type=event",
      any(e["type"] == "event" and e["event"]["name"] == "user_prompt"
          for e in round_tripped))
check("event text survives",
      any(e["type"] == "event"
          and (e["event"].get("attributes") or {}).get("text") == "fix it"
          for e in round_tripped))

legacy_span = {**llm, "startTimeUnixNano": "1792231201000999936",
               "endTimeUnixNano": "1792231204999000064"}
legacy_events = import_payload({"resourceSpans": [
    {"scopeSpans": [{"spans": [legacy_span]}]},
]})
check("span times from old Agent Trace exports keep their original milliseconds",
      [e["ts"] for e in legacy_events]
      == ["2026-10-17T10:00:01.001Z", "2026-10-17T10:00:04.999Z"])

# --- re-import into a store is a no-op the second time ----------------------
events = list(round_tripped)
for e in events:
    store.ingest(e)
spans_after = store.one("SELECT COUNT(*) AS n FROM spans")["n"]
for e in events:
    store.ingest(e)
check("re-importing the same OTLP payload dedups by event_id",
      store.one("SELECT COUNT(*) AS n FROM spans")["n"] == spans_after)
check("imported tool span carries its error",
      store.one("SELECT status FROM spans WHERE span_id='tool:c1'")["status"]
      == "error")

# --- foreign OTLP (no agent_trace.*) ---------------------------------------
foreign = {"resourceSpans": [{
    "resource": {"attributes": [
        {"key": "service.name", "value": {"stringValue": "my-otel-app"}}]},
    "scopeSpans": [{"spans": [{
        "traceId": "1" * 32, "spanId": "2" * 16,
        "name": "chat gpt-4o", "kind": 3,
        "startTimeUnixNano": "1760695200000999999",
        "endTimeUnixNano": "1760695200999999999",
        "events": [{
            "name": "checkpoint", "timeUnixNano": 1760695200499999999,
            "attributes": [
                {"key": "attempt", "value": {"intValue": "0"}},
                {"key": "cached", "value": {"boolValue": False}},
                {"key": "stage", "value": {"stringValue": "decode"}},
            ],
        }],
        "attributes": [
            {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
            {"key": "gen_ai.request.model", "value": {"stringValue": "gpt-4o"}},
            {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "500"}},
            {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "60"}},
            {"key": "gen_ai.usage.cache_read.input_tokens", "value": {"intValue": "120"}},
            {"key": "gen_ai.usage.cache_creation.input_tokens", "value": {"intValue": "30"}},
        ],
        "status": {"code": 0},
    }]}]}]}

foreign_events = import_payload(foreign, adapter_id="my-otel-app")
check("foreign OTLP imported and valid",
      foreign_events and all(not validate_event(e) for e in foreign_events))
check("foreign ids derived from OTel ids",
      foreign_events[0]["trace_id"] == "otlp:" + "1" * 32
      and foreign_events[0]["span_id"] == "otlp:" + "2" * 16)
check("foreign span kind inferred from gen_ai.operation.name",
      foreign_events[0]["span"]["kind"] == "llm")
check("foreign usage mapped",
      (foreign_events[1]["span"].get("attributes") or {})
      .get("usage") == {"input_tokens": 500, "output_tokens": 60,
                        "cache_read_tokens": 120, "cache_write_tokens": 30})
foreign_times = [(e["type"], e["ts"]) for e in foreign_events]
check("foreign times truncate to milliseconds without crossing boundaries",
      foreign_times == [
          ("span_start", "2025-10-17T10:00:00.000Z"),
          ("span_end", "2025-10-17T10:00:00.999Z"),
          ("event", "2025-10-17T10:00:00.499Z"),
      ], str(foreign_times))
check("absent session stays absent (not invented)",
      foreign_events[0].get("session_id") is None)
checkpoint = {"name": "checkpoint",
              "attributes": {"attempt": 0, "cached": False, "stage": "decode"}}
check("foreign OTLP event attributes are imported",
      foreign_events[-1]["event"] == checkpoint)
check("foreign OTLP event keeps its existing import identity",
      foreign_events[-1]["event_id"] == event_event_id(
          "my-otel-app", "otlp:" + "1" * 32, "checkpoint", "2025-10-17T10:00:00.499Z",
          "null"))
for e in foreign_events:
    store.ingest(e)
foreign_trace = get_trace(store, foreign_events[0]["trace_id"], agent="my-otel-app")
assert foreign_trace is not None
check("standard OTLP cache reads reach the stored token breakdown",
      foreign_trace["spans"][0]["tokens"]["cache_read"] == 120)
foreign_export = export_trace(foreign_trace)
foreign_spans = foreign_export["resourceSpans"][0]["scopeSpans"][0]["spans"]
check("an event on a known span exports directly on that span without a container",
      [(attrs_of(s).get("agent_trace.span_id"), [e["name"] for e in s.get("events", [])])
       for s in foreign_spans] == [({"stringValue": foreign_events[-1]["span_id"]},
                                     ["checkpoint"])])
reexported_events = [e for e in import_payload(foreign_export)
                     if e["type"] == "event"]
check("foreign event attributes and identity survive storage and OTLP re-export",
      [(e["event"], e["event_id"], e["span_id"]) for e in reexported_events]
      == [(checkpoint, foreign_events[-1]["event_id"], foreign_events[-1]["span_id"])])

failed_foreign = {"resourceSpans": [{"scopeSpans": [{"spans": [{
    "traceId": "3" * 32, "spanId": "4" * 16, "name": "execute_tool",
    "startTimeUnixNano": "1760700000000000000",
    "endTimeUnixNano": "1760700000500000000",
    "attributes": [
        {"key": "gen_ai.operation.name", "value": {"stringValue": "execute_tool"}}],
    "status": {"code": 2, "message": "tool blew up"}}]}]}]}
fe = import_payload(failed_foreign)
check("OTLP error status -> canonical error with message",
      fe[-1]["span"]["status"] == "error"
      and fe[-1]["span"]["error"]["message"] == "tool blew up")
check("execute_tool kind -> tool span", fe[0]["span"]["kind"] == "tool")

foreign_span = foreign["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
for read_key, expected in ((None, 90), ("cache_read.input_tokens", 0)):
    cache_attrs = [{"key": "gen_ai.usage.cached_input_tokens", "value": {"intValue": "90"}}]
    if read_key is not None:
        cache_attrs.extend({"key": f"gen_ai.usage.{key}", "value": {"intValue": "0"}}
                           for key in (read_key, "cache_creation.input_tokens"))
    cache_payload = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {**foreign_span, "attributes": cache_attrs},
    ]}]}]}
    cache_end, = [e for e in import_payload(cache_payload) if e["type"] == "span_end"]
    expected_usage = {"cache_read_tokens": expected}
    if read_key is not None:
        expected_usage["cache_write_tokens"] = 0
    check(f"OTLP cache usage preserves legacy fallback and explicit zero ({read_key})",
          cache_end["span"]["attributes"]["usage"] == expected_usage)

def export_fixture(trace_id: str, adapter_id: str, session_id: str | None) -> dict:
    return {"trace_id": trace_id, "adapter_id": adapter_id, "session_id": session_id,
            "spans": [{"span_id": "work", "kind": "tool", "name": "work",
                       "start": TS % 0, "end": TS % 1, "status": "ok"}]}


for status in ("cancelled", "interrupted", "error"):
    trace_without_error = export_fixture(f"no-error-{status}", "hermes", "s1")
    trace_without_error["spans"][0]["status"] = status
    payload_without_error = export_trace(trace_without_error)
    wire_span = payload_without_error["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    check(f"{status} still signals failure to OTLP consumers", wire_span["status"] == {"code": 2})
    ends = [e for e in import_payload(payload_without_error) if e["type"] == "span_end"]
    check(f"{status} round trip preserves absent error details",
          [(e["span"]["status"], e["span"].get("error")) for e in ends] == [(status, None)]
          and all(not validate_event(e) for e in ends))


class MissingObservedAt:
    def __init__(self) -> None:
        self.lookups = 0

    def __bool__(self) -> bool:
        self.lookups += 1
        return False


large_trace = export_fixture("large", "hermes", "s1")
missing_observed_at = MissingObservedAt()
large_trace["spans"] = [
    {**large_trace["spans"][0], "span_id": f"work:{i}",
     "observed_at": missing_observed_at}
    for i in range(128)
]
large_trace["spans"][-1].update(observed_at=TS % 2, agent_version="2.0")
large_payload = export_trace(large_trace)
large_spans = large_payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
check("export scans for envelope metadata at most once per span",
      missing_observed_at.lookups <= len(large_spans),
      str(missing_observed_at.lookups))
check("all spans still receive the same fallback envelope metadata",
      len(large_spans) == len(large_trace["spans"])
      and all(attrs_of(s).get("agent_trace.observed_at") == {"stringValue": TS % 2}
              and attrs_of(s).get("agent_trace.agent_version") == {"stringValue": "2.0"}
              for s in large_spans))


collision = export_fixture("collision", "hermes", "s1")
work = collision["spans"][0]
collision["spans"] = [
    {**work, "span_id": "collision#events", "name": "agenttrace/events"},
    {**work, "span_id": "collision#events:1", "attributes": {"container": True}},
]
collision.update(start=TS % 0, end=TS % 1, events=[
    {"name": "checkpoint", "span_id": "collision#events", "ts": TS % 1,
     "event_id": "checkpoint-id"},
    {"name": "detached", "span_id": "not-in-export", "ts": TS % 1,
     "event_id": "detached-id"},
])
collision_payload = export_trace(collision)
collision_spans = collision_payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
check("exported event carrier has its own span ID",
      len(collision_spans) == len({s["spanId"] for s in collision_spans}) == 3)
check("only the generated span is marked as the event container",
      [attrs_of(s).get("agent_trace.container") for s in collision_spans]
      == [None, None, {"boolValue": True}])
check("only an event without an exported owner needs the container",
      [[e["name"] for e in s.get("events", [])] for s in collision_spans]
      == [["checkpoint"], [], ["detached"]])
collision_back = import_payload(collision_payload)
check("spans with container-like names or attributes survive the round trip",
      [(e["span_id"], e["type"], e["span"]["name"], e["span"].get("attributes"))
       for e in collision_back if e["type"] != "event"] == [
           (s["span_id"], kind, s["name"], s.get("attributes"))
           for s in collision["spans"] for kind in ("span_start", "span_end")
       ] and all(not validate_event(e) for e in collision_back))
check("events on real spans and the container return once with their original owners",
      [(e["event_id"], e["span_id"]) for e in collision_back if e["type"] == "event"]
      == [("checkpoint-id", "collision#events"), ("detached-id", "not-in-export")])

for with_task in (False, True):
    ownerless = export_fixture("ownerless", "hermes", "s1")
    ownerless.update(start=TS % 0, end=TS % 1, events=[
        {"name": "trace-note", "span_id": None, "ts": TS % 1, "event_id": "trace-note-id"},
        {"name": "empty-owner", "span_id": "", "ts": TS % 1, "event_id": "empty-owner-id"},
    ])
    if with_task:
        ownerless["spans"][0].update(kind="task", span_id="task")
    ownerless_payload = export_trace(ownerless)
    wire_spans = ownerless_payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    carrier = next(s for s in wire_spans if s.get("events"))
    check(f"events without an exported owner remain visible in OTLP (task={with_task})",
          attrs_of(carrier).get("agent_trace.span_id", {}).get("stringValue")
          == ("task" if with_task else "ownerless#events")
          and [e["name"] for e in carrier["events"]] == ["trace-note", "empty-owner"])
    imported_notes = [e for e in import_payload(ownerless_payload) if e["type"] == "event"]
    check(f"round trip does not substitute the carrier for a missing or empty owner (task={with_task})",
          [(e["event_id"], e["span_id"]) for e in imported_notes]
          == [("trace-note-id", None), ("empty-owner-id", "")]
          and all(not validate_event(e) for e in imported_notes))


batch = [export_fixture("t1", "hermes", "s1"),
         export_fixture("t2", "hermes", "s1"),
         export_fixture("t3", "hermes", "s2"),
         export_fixture("t4", "codex", "s2"),
         export_fixture("t5", "codex", None),
         export_fixture("t6", "hermes", "s1")]
batch_payload = export_traces(batch)
resources = [(attrs_of(g["resource"]), len(g["scopeSpans"][0]["spans"]))
             for g in batch_payload["resourceSpans"]]
check("batch export shares resources only when their attributes match",
      [(a["service.name"]["stringValue"],
        a.get("agent_trace.session_id", {}).get("stringValue"), n)
       for a, n in resources] == [
          ("agent-trace/hermes", "s1", 2), ("agent-trace/hermes", "s2", 1),
          ("agent-trace/codex", "s2", 1), ("agent-trace/codex", None, 1),
          ("agent-trace/hermes", "s1", 1),
      ], str(resources))
batch_events = import_payload(batch_payload)
keys = ("trace_id", "adapter_id", "session_id")
check("batch round trip preserves trace order and exact session ownership",
      [(tuple(e[k] for k in keys), e["type"]) for e in batch_events]
      == [(tuple(t[k] for k in keys), kind) for t in batch
          for kind in ("span_start", "span_end")]
      and all(not validate_event(e) for e in batch_events))
check("empty batch exports no resources", export_traces([]) == {"resourceSpans": []})

unnamed_sessions = [export_fixture("shared", "hermes", None),
                    export_fixture("shared", "hermes", "")]
unnamed_payload = export_traces(unnamed_sessions)
unnamed_events = import_payload(unnamed_payload)
check("batch round trip keeps null and empty session IDs distinct",
      [(e["trace_id"], e["session_id"], e["type"]) for e in unnamed_events]
      == [("shared", session, kind) for session in (None, "")
          for kind in ("span_start", "span_end")]
      and all(not validate_event(e) for e in unnamed_events))

empty_span = export_trace(unnamed_sessions[1])["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
resource_session = "agent_trace.session_id"
inherited_group = export_trace(export_fixture("inherited", "hermes", None))["resourceSpans"][0]
inherited_span = inherited_group["scopeSpans"][0]["spans"][0]
overridden_events = import_payload({"resourceSpans": [{
    "resource": {"attributes": [
        {"key": resource_session, "value": {"stringValue": "resource-session"}},
    ]},
    "scopeSpans": [{"spans": [empty_span, inherited_span]}],
}]})
check("explicit empty span session overrides resource; missing session inherits",
      [e["session_id"] for e in overridden_events] == ["", "", "resource-session",
                                                       "resource-session"]
      and all(not validate_event(e) for e in overridden_events))

# --- import_file accepts the shapes OTel actually writes ---------------------
out = td / "exported.otlp.json"
out.write_text(json.dumps(export_traces([trace]), ensure_ascii=False))
check("import_file reads a single JSON payload",
      len(list(import_file(out))) == len(events))
jsonl = td / "stream.otlp.jsonl"
jsonl.write_text(json.dumps(payload) + "\n" + json.dumps(foreign) + "\n")
check("import_file reads a JSONL stream of payloads",
      len(list(import_file(jsonl))) == len(events) + len(foreign_events))

store.close()

print()
if fails:
    print(f"{len(fails)} FAILURES", file=sys.stderr)
    sys.exit(1)
print("OTLP import/export OK")
