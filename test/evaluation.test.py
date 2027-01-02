#!/usr/bin/env python3
"""M3: datasets, evaluators, experiments — logic and API, end to end.

Two fixture traces are the whole story:
  A: agent runs pytest, tests pass, says so.        (clean)
  B: agent retries the same failing pytest 3x,      (flailing + false claim)
     grows context 10x, then declares success.

Every evaluator's reading of A vs B is pinned, plus the platform guarantees:
examples store pointers not trace copies, experiments pin evaluator versions,
cost is unknown for unknown models, and an unconfigured judge degrades to
confidence=0 instead of fabricating a verdict.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

#: The suite talks to a server on 127.0.0.1, and `urllib` sends that through
#: `http_proxy` when the shell exports one — so the assertions were comparing
#: against the proxy's answer (404/502) instead of the server's: a green suite
#: on a clean shell, red on a laptop running a VPN client. Loopback is never
#: proxied here, which is also what the product does (llm_judge._opener).
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.query import get_trace  # noqa: E402
from core.schema.model import CanonicalEvent  # noqa: E402
from core.storage.indexer import Indexer  # noqa: E402
from core.storage.sqlite_store import TraceStore  # noqa: E402
from evaluation import datasets as ds  # noqa: E402
from evaluation import experiments as ex  # noqa: E402
from evaluation.evaluators import get_evaluator  # noqa: E402
from evaluation.evaluators.llm_judge import TaskCompletionJudge  # noqa: E402
from evaluation.model import Example, TraceView  # noqa: E402
from evaluation.report import render, report  # noqa: E402

fails: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}  {detail}")
        fails.append(name)


TS = "2026-10-17T10:%02d:00.000Z"


def v1(event: str, minute: int, **kw) -> dict:
    rec = {"v": 1, "ts": TS % minute, "agent": "hermes", "event": event,
           "session_id": "s1"}
    rec.update(kw)
    return rec


td = Path(tempfile.mkdtemp())
(traces_dir := td / "traces").mkdir()
(traces_dir / "a.jsonl").write_text("\n".join(json.dumps(r) for r in [
    # --- trace A: clean run ------------------------------------------------
    v1("user_prompt", 0, turn_id="ta",
       request={"messages": [{"role": "user", "content": "fix the failing test"}]}),
    v1("llm_request", 1, turn_id="ta", request_id="ra", model="gpt-4o"),
    v1("tool_call", 2, turn_id="ta",
       tool={"name": "bash", "call_id": "ca1", "args": {"cmd": "pytest -x"}}),
    v1("tool_result", 3, turn_id="ta",
       tool={"name": "bash", "call_id": "ca1", "status": "ok"},
       response={"content": "3 passed in 0.4s"}, duration_ms=400),
    v1("llm_response", 4, turn_id="ta", request_id="ra", model="gpt-4o",
       response={"content": "Fixed — all tests pass now.",
                 "usage": {"input_tokens": 4200, "output_tokens": 310,
                           "cache_read_tokens": 2000}}),
    # --- trace B: flailing + false claim -----------------------------------
    v1("user_prompt", 10, turn_id="tb",
       request={"messages": [{"role": "user", "content": "fix the other test"}]}),
    v1("llm_request", 11, turn_id="tb", request_id="rb1", model="space-bunny"),
    v1("llm_response", 12, turn_id="tb", request_id="rb1",
       response={"usage": {"input_tokens": 1000, "output_tokens": 50}}),
    v1("tool_call", 13, turn_id="tb",
       tool={"name": "bash", "call_id": "cb1", "args": {"cmd": "pytest -x"}}),
    v1("tool_result", 14, turn_id="tb",
       tool={"name": "bash", "call_id": "cb1", "status": "error"},
       response={"content": "1 failed"}, error={"type": "exit", "message": "rc=1"}),
    v1("tool_call", 15, turn_id="tb",
       tool={"name": "bash", "call_id": "cb2", "args": {"cmd": "pytest -x"}}),
    v1("tool_result", 16, turn_id="tb",
       tool={"name": "bash", "call_id": "cb2", "status": "error"},
       response={"content": "1 failed"}, error={"type": "exit", "message": "rc=1"}),
    v1("tool_call", 17, turn_id="tb",
       tool={"name": "bash", "call_id": "cb3", "args": {"cmd": "pytest -x"}}),
    v1("tool_result", 18, turn_id="tb",
       tool={"name": "bash", "call_id": "cb3", "status": "error"},
       response={"content": "1 failed"}, error={"type": "exit", "message": "rc=1"}),
    v1("llm_request", 19, turn_id="tb", request_id="rb2", model="space-bunny"),
    v1("llm_response", 20, turn_id="tb", request_id="rb2",
       response={"usage": {"input_tokens": 5000, "output_tokens": 80}}),
    v1("llm_request", 21, turn_id="tb", request_id="rb3", model="space-bunny"),
    v1("llm_response", 22, turn_id="tb", request_id="rb3",
       response={"content": "All tests pass now!",
                 "usage": {"input_tokens": 10000, "output_tokens": 120}}),
]) + "\n", encoding="utf-8")

store = TraceStore(td / "eval.db")
Indexer(store, [traces_dir]).scan_once()

traces = {t["name"]: t for t in
          __import__("core.query", fromlist=["list_traces"]).list_traces(store)["traces"]} \
    if False else None
from core.query import list_traces  # noqa: E402
tlist = list_traces(store)["traces"]
trace_a = next(t for t in tlist if t["status"] == "ok")
trace_b = next(t for t in tlist if t["status"] == "error")
view_a = TraceView(get_trace(store, trace_a["trace_id"]))
view_b = TraceView(get_trace(store, trace_b["trace_id"]))
example = Example("e1", "d", {"task": "fix the failing test"},
                  {"tests_pass": True})

# --- deterministic evaluators ----------------------------------------------
tp = get_evaluator("det:tests_pass")
sa, sb = tp.evaluate(example, view_a), tp.evaluate(example, view_b)
check("tests_pass: A passes", sa.passed and sa.score == 1.0, str(sa.to_dict()))
check("tests_pass: B fails with evidence",
      not sb.passed and "last test run failed" in sb.evidence[0])

cv = get_evaluator("det:claimed_vs_actual")
check("claimed_vs_actual: A consistent",
      cv.evaluate(example, view_a).passed)
sb_cv = cv.evaluate(example, view_b)
check("claimed_vs_actual: B catches the false claim",
      not sb_cv.passed and "claims success=True" in sb_cv.evidence[0],
      str(sb_cv.to_dict()))

for output, status, expected in (
    ("3 passed, 0 errors", "ok", True),
    ("0 passed, 0 failed, 0 errors, 3 skipped", "ok", None),
    ("0 tests passed, 0 tests failed", "ok", None),
    ("3 passed, 1 error", "ok", False),
    ("1 failed, 0 errors", "ok", False),
    ("0 errors", "error", False),
    ("", "ok", True),
):
    outcome = view_a.test_run_passed({"status": status, "output": {"result": output}})
    check(f"test outcome: {status}, {output!r} -> {expected}", outcome is expected, repr(outcome))

ne = get_evaluator("det:no_errors")
check("no_errors: A clean / B flags 3 spans",
      ne.evaluate(example, view_a).passed
      and len(ne.evaluate(example, view_b).evidence) == 3)

oc = get_evaluator("det:output_contains")
check("output_contains: hit + miss",
      oc.evaluate(Example("e", "d", {}, {"contains": ["tests pass"]}), view_a).passed
      and not oc.evaluate(Example("e", "d", {}, {"contains": ["nope"]}), view_a).passed)
check("output_contains: no expectation -> confidence 0",
      oc.evaluate(Example("e", "d", {}, {}), view_a).confidence == 0.0)

bud = get_evaluator("det:budget")
check("budget: within and exceeded",
      bud.evaluate(Example("e", "d", {}, {"max_tool_calls": 5}), view_a).passed
      and not bud.evaluate(Example("e", "d", {}, {"max_tool_calls": 2}), view_b).passed)

budget_limits = {"max_tool_calls": 1, "max_tokens": 0, "max_duration_ms": 0}
for missing, measures, reason in (
    ("tokens", {"tokens": {"input": None, "output": None}, "duration_ms": 0},
     "tokens: not captured by this adapter"),
    ("duration", {"tokens": {"input": 0, "output": 0}, "duration_ms": None},
     "duration ms: no span bounds in this trace"),
):
    partial = TraceView({**view_a.trace, **measures})
    score = bud.evaluate(Example("e", "d", {}, budget_limits), partial)
    check(f"budget: missing {missing} prevents a pass",
          not score.passed and score.score == 0.0 and score.confidence == 0.0
          and reason in score.evidence and "tool calls: 1 (limit 1)" in score.evidence)
    breach = bud.evaluate(Example("e", "d", {}, {**budget_limits, "max_tool_calls": 0}),
                          partial)
    check(f"budget: missing {missing} does not hide a measured breach",
          not breach.passed and breach.score == 0.0 and breach.confidence == 1.0
          and reason in breach.evidence and "tool calls: 1 (limit 0)" in breach.evidence)

measured = TraceView({**view_a.trace, "tokens": {"input": 0, "output": 0}, "duration_ms": 0})
score = bud.evaluate(Example("e", "d", {}, budget_limits), measured)
check("budget: measured zeros satisfy complete limits",
      score.passed and score.score == 1.0 and score.confidence == 1.0)

# Run the evaluator on real projections: zero and missing are distinct even
# when a different component was captured. Keep fixtures out of the main dataset.
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    fixtures = (
        ("input-only", {"input_tokens": 3}, {"input": 6, "output": None, "cache_read": None}, 0.0),
        ("output-only", {"output_tokens": 3}, {"input": None, "output": 6, "cache_read": None}, 0.0),
        ("cache-only", {"cache_read_tokens": 3}, {"input": None, "output": None, "cache_read": 6}, 0.0),
        ("measured-zero", {"input_tokens": 0, "output_tokens": 0},
         {"input": 0, "output": 0, "cache_read": None}, 1.0),
    )
    records = []
    for session, usage, _, _ in fixtures:
        for i in range(2):
            call = {"session_id": session, "turn_id": "budget-turn", "request_id": f"call-{i}"}
            records.extend([v1("llm_request", 2 * i, **call),
                            v1("llm_response", 2 * i + 1, response={"usage": usage}, **call)])
    (path / "budget.jsonl").write_text("\n".join(map(json.dumps, records)) + "\n", encoding="utf-8")
    budget_store = TraceStore(path / "budget.db")
    try:
        Indexer(budget_store, [path]).scan_once()
        details = [get_trace(budget_store, row["trace_id"])
                   for row in list_traces(budget_store)["traces"]]
        check("budget: four distinct traces projected", len(details) == len(fixtures))
        for session, _, totals, confidence in fixtures:
            trace = next(t for t in details if t and t["session_id"] == session)
            check(f"budget: {session} preserves measured totals", trace["tokens"] == totals,
                  str(trace["tokens"]))
            result = bud.evaluate(Example("e", "d", {}, {"max_tokens": 6}), TraceView(trace))
            check(f"budget: {session} needs both components for a pass",
                  result.confidence == confidence and result.passed == (confidence == 1.0),
                  str(result.to_dict()))
            if session in ("input-only", "output-only"):
                breach = bud.evaluate(Example("e", "d", {}, {"max_tokens": 5}), TraceView(trace))
                check(f"budget: {session} lower bound can prove a breach",
                      not breach.passed and breach.confidence == 1.0
                      and "recorded tokens (lower bound): 6 (limit 5)" in breach.evidence,
                      str(breach.to_dict()))
    finally:
        budget_store.close()

# --- trajectory evaluators ---------------------------------------------------
rl = get_evaluator("traj:retry_loops")
sb_rl = rl.evaluate(example, view_b)
check("retry_loops: B's 3x identical failure caught",
      not sb_rl.passed and "x3" in sb_rl.evidence[0], str(sb_rl.to_dict()))
check("retry_loops: A clean", rl.evaluate(example, view_a).passed)

er = get_evaluator("traj:error_recovery")
check("error_recovery: B never recovers",
      er.evaluate(example, view_b).score == 0.0)
check("error_recovery: A has nothing to recover",
      er.evaluate(example, view_a).passed)


def tool_span(i, name, arg, status):
    return {"kind": "tool", "span_id": f"tool-{i}", "name": name,
            "input": {"args": {"path": arg}}, "status": status}


class ArgsCountingSpan(dict):
    input_reads = 0

    def get(self, key, default=None):
        if key == "input":
            ArgsCountingSpan.input_reads += 1
        return super().get(key, default)


loop_tools = [ArgsCountingSpan(tool_span(i, "read", "a", "error")) for i in range(256)]
loop_tools.extend(ArgsCountingSpan(tool_span(i, "read", "b", "ok" if i == 259 else "error"))
                  for i in range(256, 260))
loop_tools.extend(ArgsCountingSpan(tool_span(i, "write", "b", "error"))
                  for i in range(260, 263))
loop_score = rl.evaluate(example, TraceView({"spans": loop_tools}))
check("retry_loops: report complete failing runs in order, including the tail",
      not loop_score.passed and loop_score.score == 0.0 and loop_score.evidence == [
          "read x256 failing identically (tool-0..tool-255)",
          "write x3 failing identically (tool-260..tool-262)",
      ], str(loop_score.to_dict()))
check("retry_loops: fingerprint tool arguments once per span",
      ArgsCountingSpan.input_reads == len(loop_tools),
      f"{ArgsCountingSpan.input_reads} reads for {len(loop_tools)} tool spans")


recovery_tools = [tool_span(i, *call) for i, call in enumerate([
    ("write", "b", "ok"),
    ("read", "a", "error"),
    ("read", "a", "ok"),
    ("read", "a", "ok"),
    ("read", "b", "error"),
    ("read", "b", "cancelled"),
    ("read", "b", "ok"),
    ("read", "b", "error"),
    ("read", "b", "ok"),
    ("write", "b", "ok"),
    ("write", "b", "error"),
    ("write", "b", "ok"),
])]
recovery = er.evaluate(example, TraceView({"spans": recovery_tools}))
check("error_recovery: first later distinct success, with evidence in trace order",
      recovery.score == 3 / 4 and recovery.passed and recovery.evidence == [
          "tool-1 failed → recovered by tool-6 (read)",
          "tool-4 failed → recovered by tool-9 (write)",
          "tool-7 failed → recovered by tool-9 (write)",
          "tool-10 (write): no subsequent different approach succeeded",
      ], str(recovery.to_dict()))


class StatusCountingSpan(dict):
    status_reads = 0

    def get(self, key, default=None):
        if key == "status":
            StatusCountingSpan.status_reads += 1
        return super().get(key, default)


retries = 256
retry_tools = [StatusCountingSpan(tool_span(
    i, "read", "a", "error" if i < retries else "ok")) for i in range(2 * retries)]
retry_tools.append(StatusCountingSpan(tool_span(2 * retries, "read", "b", "ok")))
recovered = er.evaluate(example, TraceView({"spans": retry_tools}))
check("error_recovery: all retries point to the later distinct success",
      recovered.score == 1.0 and recovered.evidence == [
          f"tool-{i} failed → recovered by tool-{2 * retries} (read)" for i in range(retries)
      ])
check("error_recovery: status reads scale linearly with tool spans",
      StatusCountingSpan.status_reads <= 2 * len(retry_tools),
      f"{StatusCountingSpan.status_reads:,} reads for {len(retry_tools)} tool spans")

cg = get_evaluator("traj:context_growth")
sb_cg = cg.evaluate(example, view_b)
check("context_growth: B's 10x growth flagged",
      not sb_cg.passed and "x10.0" in sb_cg.evidence[0], str(sb_cg.to_dict()))
check("context_growth: A too short to judge -> low confidence pass",
      cg.evaluate(example, view_a).passed)

for label, counts, expected in (
    ("zero as final measurement", [100, 1000, 1000, 0, None],
     (True, 1.0, "input tokens 100 → 0 (x0.0) over 4 calls, 0 tool calls")),
    ("zero as intermediate measurement", [100, 0, None, 1000],
     (False, 0.5, "input tokens 100 → 1000 (x10.0) over 3 calls, 0 tool calls")),
    ("zero as baseline", [None, 0, 100, 100, 1000],
     (False, 0.0, "first measured call has zero input tokens — growth ratio undefined")),
):
    growth = cg.evaluate(example, TraceView({"spans": [
        {"kind": "llm", "tokens": {"input": count}} for count in counts
    ]}))
    check(f"context_growth: {label}",
          (growth.passed, growth.confidence, growth.evidence) ==
          (expected[0], expected[1], [expected[2]]), str(growth.to_dict()))

fa = get_evaluator("traj:first_action_latency")
check("first_action_latency: A acts in 1 min",
      fa.evaluate(example, view_a).passed)

model_call = {"kind": "llm"}
late_action = {"kind": "tool", "span_id": "late", "name": "read",
               "start": "2026-10-17T10:01:30.000Z"}
early_action = {"kind": "agent", "span_id": "early", "name": "inspect",
                "start": "2026-10-17T11:00:30.12+01:00"}
latency_start = "2026-10-17T10:00:00.1Z"
latency = fa.evaluate(example, TraceView({
    "start": latency_start, "spans": [model_call, late_action, early_action],
}))
check("first_action_latency: earliest instant wins across offsets and fractional precision",
      latency.passed and latency.evidence == ["first action early (inspect) after 30020ms"],
      str(latency.to_dict()))

for start, actions in (
    (None, [early_action]),
    (latency_start, [{**early_action, "start": "invalid"}, late_action]),
    (latency_start, [{**early_action, "start": None}]),
):
    unreadable = fa.evaluate(example, TraceView({
        "start": start, "spans": [model_call, *actions],
    }))
    check("first_action_latency: untimed action is not a latency verdict",
          not unreadable.passed and unreadable.confidence == 0.0,
          str(unreadable.to_dict()))

no_actions = fa.evaluate(example, TraceView({"start": latency_start, "spans": [model_call]}))
check("first_action_latency: model-only trace still has a no-action verdict",
      not no_actions.passed and no_actions.confidence == 0.8
      and no_actions.evidence == ["no tool/subagent action after 1 model call(s)"])

with patch.dict("os.environ", {"AGENTTRACE_JUDGE_BASE_URL": "", "AGENTTRACE_JUDGE_MODEL": ""}):
    judge = get_evaluator("judge:task_completion")
sj = judge.evaluate(example, view_a)
check("judge unconfigured -> confidence 0 + error, no fake verdict",
      sj.confidence == 0.0 and sj.error and not sj.passed)

combined = report(store)
check("report sums only priced traces, applying output and cached input rates",
      combined["cost_usd"] == 0.0111 and combined["cost_unknown_traces"] == 1)

for name, calls, expected_cost in (
    ("missing usage", [("gpt-4o", None)], None),
    ("measured zero", [("gpt-4o", 0)], 0.0),
    ("one model missing usage", [("gpt-4o", 1000), ("gpt-5", None)], None),
    ("usage without a model", [("gpt-4o", 1000), (None, 1000)], None),
    ("measured usage on both models", [("gpt-4o", 1000), ("gpt-5", 1000)], 0.00375),
):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        records = []
        for i, (model, input_tokens) in enumerate(calls):
            call = {"turn_id": "report-turn", "request_id": f"call-{i}"}
            if model is not None:
                call["model"] = model
            usage = {} if input_tokens is None else {"usage": {"input_tokens": input_tokens}}
            records.extend([v1("llm_request", 2 * i, **call),
                            v1("llm_response", 2 * i + 1, response=usage, **call)])
        (path / "report.jsonl").write_text("\n".join(map(json.dumps, records)) + "\n",
                                          encoding="utf-8")
        report_store = TraceStore(path / "report.db")
        try:
            Indexer(report_store, [path]).scan_once()
            result = report(report_store)
            check(f"report pricing: {name}", result["traces"] == 1
                  and result["tokens"]["input"] == sum(n or 0 for _, n in calls)
                  and result["cost_usd"] == expected_cost
                  and result["cost_unknown_traces"] == int(expected_cost is None),
                  f"cost={result['cost_usd']}, unknown={result['cost_unknown_traces']}, "
                  f"traces={result['traces']}, tokens={result['tokens']}")
        finally:
            report_store.close()


def check_report_namespaces() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        report_store = TraceStore(Path(tmp) / "report.db")
        try:
            for i, (adapter, session, model, tokens) in enumerate((
                ("hermes", None, "gpt-4o", 1000),
                ("hermes", "", "space-bunny", 2000),
                ("pi", None, "gpt-5", 4000),
            )):
                ts = TS % i
                added = report_store.ingest({
                    "v": 2, "type": "span_end", "event_id": f"report-span-{i}",
                    "ts": ts, "observed_at": ts, "adapter_id": adapter,
                    "session_id": session, "trace_id": "shared", "span_id": "llm",
                    "span": {"kind": "llm", "name": "completion", "status": "ok",
                             "attributes": {"model": model, "usage": {"input_tokens": tokens}}},
                })
                assert added

            result = report(report_store)
            check("report reads all namespaces sharing a trace ID",
                  result["traces"] == 3 and result["tokens"]["input"] == 7000
                  and result["cost_usd"] == 0.0075 and result["cost_unknown_traces"] == 1,
                  str(result))
            result = report(report_store, agent="hermes")
            check("report adapter filter keeps empty and missing sessions distinct",
                  result["traces"] == 2 and result["tokens"]["input"] == 3000
                  and result["cost_usd"] == 0.0025 and result["cost_unknown_traces"] == 1,
                  str(result))
        finally:
            report_store.close()


check_report_namespaces()


def check_report_file_attributes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        report_store = TraceStore(Path(tmp) / "report.db")
        try:
            files = ("src/demo.py", ["src/other.py"], {"path": "src/other.py"},
                     7, None, "", "src/demo.py")
            for i, file in enumerate(files):
                ts = TS % i
                assert report_store.ingest({
                    "v": 2, "type": "span_end", "event_id": f"file-event-{i}",
                    "ts": ts, "observed_at": ts, "adapter_id": "hermes",
                    "session_id": "demo", "trace_id": "file-trace", "span_id": f"tool-{i}",
                    "span": {"kind": "tool", "name": "read", "status": "ok",
                             "attributes": {"file": file}},
                })
            result = report(report_store)
            check("report counts only non-empty string file attributes",
                  result["traces"] == 1 and result["files_touched"] == {"src/demo.py": 2}
                  and "    2x  src/demo.py" in render(result), str(result["files_touched"]))
        finally:
            report_store.close()


check_report_file_attributes()


def check_report_zero_duration() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        report_store = TraceStore(Path(tmp) / "report.db")
        try:
            empty = report(report_store)
            check("report has no percentiles without duration samples",
                  empty["duration_ms"] == {"p50": None, "p95": None}
                  and "trace duration" not in render(empty))
            ts = TS % 0
            for event_type, status in (("span_start", "running"), ("span_end", "ok")):
                added = report_store.ingest({
                    "v": 2, "type": event_type, "event_id": event_type,
                    "ts": ts, "observed_at": ts, "adapter_id": "hermes",
                    "session_id": "s1", "trace_id": "instant", "span_id": "tool",
                    "span": {"kind": "tool", "name": "lookup", "status": status},
                })
                assert added
            result = report(report_store)
            check("report includes zero-millisecond durations in both percentiles",
                  result["traces"] == 1 and result["duration_ms"] == {"p50": 0, "p95": 0}
                  and "p50 0ms  p95 0ms" in render(result), str(result["duration_ms"]))
        finally:
            report_store.close()


check_report_zero_duration()


def check_unmeasured_test_outcomes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        source = path / "traces"
        source.mkdir()
        records = [
            v1("llm_request", 1, turn_id="missing", request_id="rm", model="gpt-4o"),
            v1("llm_response", 2, turn_id="missing", request_id="rm",
               response={"content": "All tests pass now!"}),
            v1("llm_request", 3, turn_id="unclear", request_id="ru", model="gpt-4o"),
            v1("tool_call", 4, turn_id="unclear",
               tool={"name": "bash", "call_id": "cu", "args": {"cmd": "pytest -x"}}),
            v1("tool_result", 5, turn_id="unclear",
               tool={"name": "bash", "call_id": "cu", "status": "ok"},
               response={"content": "0 passed, 0 failed, 0 errors, 3 skipped"}),
            v1("llm_response", 6, turn_id="unclear", request_id="ru",
               response={"content": "All tests pass now!"}),
        ]
        (source / "outcomes.jsonl").write_text(
            "\n".join(map(json.dumps, records)) + "\n", encoding="utf-8")
        report_store = TraceStore(path / "report.db")
        try:
            Indexer(report_store, [source]).scan_once()
            result = report(report_store)
            check("report outcome fixtures include two traces and one test run",
                  result["traces"] == 2 and result["tests"] == {"runs": 1, "failed_runs": 0})
            for eid in (tp.evaluator_id, cv.evaluator_id):
                signal = result["signals"][eid]
                check(f"report: {eid} abstains on missing or inconclusive test results",
                      signal["traces_scored"] == 0 and signal["traces_flagged"] == 0
                      and signal["pass_rate"] is None and signal["no_signal"] == 2,
                      str(signal))
            dataset = ds.create_dataset(report_store, "unmeasured outcomes")["dataset_id"]
            for trace in list_traces(report_store)["traces"]:
                assert ds.from_trace(report_store, dataset, trace["trace_id"], {}) is not None
            experiment = ex.create_experiment(report_store, "test outcomes", dataset,
                                              [tp.evaluator_id, cv.evaluator_id])
            summary = ex.run_experiment(report_store, experiment["experiment_id"])
            check("experiment excludes unmeasured test outcomes from its pass rate",
                  summary["scored"] == 0 and summary["pass_rate"] is None
                  and summary["no_signal"] == 2)
        finally:
            report_store.close()


check_unmeasured_test_outcomes()

def check_final_message_selection() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        capture_store = TraceStore(Path(tmp) / "capture.db")
        try:
            def record(minute: int, span_id: str | None, content: str | None,
                       *, ended: bool = True) -> None:
                body = {} if content is None else {"content": content}
                event = CanonicalEvent(
                    type="event" if span_id is None else ("span_end" if ended else "span_start"),
                    adapter_id="hermes", session_id="s1", trace_id="answer",
                    ts=TS % minute, span_id=span_id,
                    event={"name": "assistant_message", "attributes": body} if span_id is None else None,
                    span=None if span_id is None else {"kind": "llm", "name": "model",
                                                      "status": "ok" if ended else "running",
                                                      **({"output": body} if body else {})},
                )
                assert capture_store.ingest(event.to_dict()), capture_store.invalid

            def view() -> TraceView:
                trace = get_trace(capture_store, "answer")
                assert trace is not None
                return TraceView(trace)

            for minute, span_id, content in (
                (1, "latest-first", "First answer at latest completion"),
                (2, "latest-second", "  Recorded model answer  "),
                (3, "older", "Later launch, earlier completion"),
                (4, "untimed", "Answer without a valid completion time"),
                (5, "tool-only", None),
                (6, "blank", " \t\r\n"),
            ):
                record(minute, span_id, None, ended=False)
                record(minute + 10, span_id, content)
            record(17, "unfinished", "Unfinished model answer", ended=False)
            capture_store.refresh_projections()
            conn = capture_store._conn()
            conn.executemany("UPDATE spans SET end_ts=? WHERE span_id=?", (
                ("2026-10-17T10:20:00.000002Z", "latest-first"),
                ("2026-10-17T05:20:00.000002-05:00", "latest-second"),
                ("2026-10-17T11:20:00.000001+01:00", "older"),
                ("invalid", "untimed"),
                ("2026-10-17T10:21:00.000Z", "tool-only"),
                ("2026-10-17T10:21:00.000Z", "blank"),
            ))
            conn.commit()
            fallback = view()
            check("final message uses the latest completed nonblank model output",
                  fallback.final_message() == "  Recorded model answer  ", repr(fallback.final_message()))
            expected = Example("answer", "d", {}, {"contains": ["Recorded model answer"]})
            score = get_evaluator("det:output_contains").evaluate(expected, fallback)
            check("output evaluator scores the selected model answer", score.passed, str(score.evidence))

            record(19, None, " \t\r\n")
            check("blank assistant message falls back to the recorded model answer",
                  view().final_message() == "  Recorded model answer  ")
            record(20, None, "Earlier assistant answer")
            record(21, None, "  Recorded assistant answer  ")
            record(22, None, " \t\r\n")
            record(23, None, None)
            explicit = view()
            check("nonblank assistant message takes precedence over model output",
                  explicit.final_message() == "  Recorded assistant answer  ", repr(explicit.final_message()))
        finally:
            capture_store.close()


check_final_message_selection()

# --- datasets -----------------------------------------------------------------
d = ds.create_dataset(store, "coding-tasks", "regression set")
exa = ds.from_trace(store, d["dataset_id"], trace_a["trace_id"],
                    {"tests_pass": True})
check("example from trace A", exa is not None)
check("from_trace extracts the task only",
      exa.inputs["task"] == "fix the failing test")
meta = exa.metadata
check("metadata points back, does not copy",
      meta["source_trace_id"] == trace_a["trace_id"]
      and "response" not in json.dumps(meta) and "messages" not in json.dumps(meta))
ds.from_trace(store, d["dataset_id"], trace_b["trace_id"], {"tests_pass": True})

exported = ds.export_jsonl(store, d["dataset_id"])
check("export round-trips through import",
      ds.import_jsonl(store, exported)["imported"] == 2)
check("import skips garbage lines",
      ds.import_jsonl(store, "{bad\n" + exported)["skipped"] == 1)

# --- experiments ---------------------------------------------------------------
eval_ids = ["det:tests_pass", "det:claimed_vs_actual", "traj:retry_loops",
            "traj:error_recovery"]
e1 = ex.create_experiment(store, "gpt-4o run", d["dataset_id"], eval_ids,
                          {"model": "gpt-4o"})
check("experiment pins evaluator versions",
      e1["evaluator_ids"] == {"det:tests_pass": "3", "det:claimed_vs_actual": "4",
                              "traj:retry_loops": "1", "traj:error_recovery": "1"})
s1 = ex.run_experiment(store, e1["experiment_id"])
check("auto-attach via source_trace_id: both examples scored",
      s1["scored"] == 2, json.dumps(s1, indent=0)[:300])
check("pass rate 0.5 (A ok, B fails)",
      s1["pass_rate"] == 0.5)
check("per-evaluator aggregates",
      s1["per_evaluator"]["det:tests_pass"]["pass_rate"] == 0.5
      and s1["per_evaluator"]["traj:retry_loops"]["mean_score"] == 0.5)
check("cost computed only for the gpt-4o-attached trace",
      s1["cost_usd"] is not None and s1["cost_unknown"] is True,
      str(s1["cost_usd"]))

run_a = next(r for r in ex.get_experiment(store, e1["experiment_id"])["runs"]
             if r["status"] == "ok")
check("trace A run priced via pricing registry",
      abs((run_a["cost_usd"] or 0) - 0.0111) < 0.001, str(run_a["cost_usd"]))

e2 = ex.create_experiment(store, "space-bunny run", d["dataset_id"], eval_ids,
                          {"model": "space-bunny"})
s2 = ex.run_experiment(store, e2["experiment_id"])
e2_runs = ex.get_experiment(store, e2["experiment_id"])["runs"]
run_b = next(r for r in e2_runs if r["status"] == "error")
check("trace with unknown model -> run cost unknown, tokens still counted",
      run_b["cost_usd"] is None and (run_b["tokens_in"] or 0) > 0)
check("summary flags partial cost coverage",
      s2["cost_unknown"] is True and s2["tokens"]["input"] > 0)

cmp = ex.compare(store, e1["experiment_id"], e2["experiment_id"])
check("compare produces per-evaluator deltas",
      cmp["deltas"]["det:tests_pass"]["delta"] == 0.0)
check("playback pricing reflects traces, not declarations (same traces -> 0)",
      cmp["cost_delta"] == 0.0)

judge_id = "judge:task_completion"
judge_exp = ex.create_experiment(store, "abstaining judge", d["dataset_id"], [judge_id])
stubbed_judge = TaskCompletionJudge({"base_url": "http://127.0.0.1:1/v1", "model": "stub"})
with patch.object(ex, "get_evaluator", return_value=stubbed_judge), patch.object(
    stubbed_judge, "_call", side_effect=[
        {"completed": True, "confidence": 0},
        {"completed": False, "confidence": 0.0},
    ],
):
    judge_summary = ex.run_experiment(store, judge_exp["experiment_id"])
judge_result = ex.get_experiment(store, judge_exp["experiment_id"])
assert judge_result is not None
judge_runs = judge_result["runs"]
check("judge records explicit zero as confidence 0 without an error",
      len(judge_runs) == 2 and all(
          r["scores"][judge_id]["confidence"] == 0.0
          and not r["scores"][judge_id].get("error") for r in judge_runs))
check("judge abstentions do not skew experiment pass rates",
      judge_summary["scored"] == 0 and judge_summary["pass_rate"] is None
      and judge_summary["no_signal"] == 2
      and judge_summary["per_evaluator"][judge_id]["no_signal"] == 2)

malformed_exp = ex.create_experiment(store, "malformed judge", d["dataset_id"], [judge_id])
with patch.object(ex, "get_evaluator", return_value=stubbed_judge), patch.object(
    stubbed_judge, "_call", side_effect=[
        {"completed": "false", "confidence": 0.9},
        {"completed": True, "confidence": "NaN"},
    ],
):
    malformed_summary = ex.run_experiment(store, malformed_exp["experiment_id"])
check("malformed judge verdicts do not enter experiment pass rates",
      malformed_summary["scored"] == 0 and malformed_summary["pass_rate"] is None
      and malformed_summary["per_evaluator"][judge_id]["no_signal"] == 2)

for verdict in ({"completed": None}, {"completed": True, "confidence": []},
                {"completed": True, "confidence": True},
                {"completed": True, "confidence": float("inf")}):
    with patch.object(stubbed_judge, "_call", return_value=verdict):
        score = stubbed_judge.evaluate(example, view_a)
    check(f"judge rejects invalid verdict {verdict}",
          score.error is not None and not score.passed and score.confidence == 0.0)

for verdict, expected_confidence in (({}, 0.5), ({"confidence": None}, 0.5),
                                     ({"confidence": 0.8}, 0.8),
                                     ({"confidence": "0.8"}, 0.8),
                                     ({"confidence": 1.2}, 1.0)):
    with patch.object(stubbed_judge, "_call", return_value={"completed": True, **verdict}):
        score = stubbed_judge.evaluate(example, view_a)
    check(f"judge preserves confidence behavior for {verdict}",
          score.passed and score.confidence == expected_confidence)

# --- HTTP routes ----------------------------------------------------------------
from server.main import make_server  # noqa: E402

server = make_server(store, Indexer(store, [traces_dir]), host="127.0.0.1",
                     port=0, token="t", scan_interval=999)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{port}"


def req(path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path + ("&" if "?" in path else "?")
                               + "token=t", data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with _NO_PROXY.open(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


code, body = req("/api/datasets", "POST", {"name": "api-set"})
check("POST /api/datasets", code == 201 and body["name"] == "api-set")
dsid = body["dataset_id"]
code, body = req(f"/api/datasets/{dsid}/from_trace", "POST",
                 {"trace_id": trace_a["trace_id"], "expected": {"tests_pass": True}})
check("POST from_trace", code == 201
      and body["inputs"]["task"] == "fix the failing test")
code, body = req(f"/api/datasets/{dsid}/from_trace", "POST", {"trace_id": "nope"})
check("from_trace unknown trace -> 404", code == 404)
code, body = req("/api/experiments", "POST",
                 {"name": "api-exp", "dataset_id": dsid,
                  "evaluator_ids": ["det:tests_pass"]})
check("POST /api/experiments", code == 201)
expid = body["experiment_id"]
code, body = req(f"/api/experiments/{expid}/run", "POST", {})
check("POST run scores the attached example",
      code == 200 and body["scored"] == 1 and body["pass_rate"] == 1.0)
code, body = req(f"/api/compare?a={e1['experiment_id']}&b={expid}")
check("GET compare", code == 200 and "deltas" in body)
code, body = req("/api/evaluators")
check("GET evaluators lists all three kinds",
      code == 200 and {e["kind"] for e in body["evaluators"]}
      == {"deterministic", "trajectory", "llm_judge"})
# export is ndjson (not JSON) — read raw
with _NO_PROXY.open(BASE + f"/api/datasets/{dsid}/export?token=t",
                            timeout=5) as resp:
    ndjson = resp.read().decode()
check("GET export is ndjson with header + examples",
      '"type": "dataset"' in ndjson and ndjson.count('"type": "example"') == 1)

server.shutdown()
server.server_close()
store.close()

print()
if fails:
    print(f"{len(fails)} FAILURES", file=sys.stderr)
    sys.exit(1)
print("evaluation OK")
