#!/usr/bin/env python3
"""Isolated namespace/ISO contracts: python3 test/session-identity.test.py.

Only disposable SQLite databases and an ephemeral loopback HTTP listener; no
indexer scan, profile files, token generation, or running service are touched.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import quote, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import query
from core.storage.indexer import Indexer
from core.storage.sqlite_store import TraceStore
from server.main import Handler, make_server

TS = "2026-11-12T00:00:00.000Z"


class ClosingHandler(Handler):
    def finish(self):
        try:
            super().finish()
        finally:
            self.state.store.close()  # Disposable request thread connection.


class SessionIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.store = TraceStore(Path(self.tmp.name) / "isolated.db")
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.thread.join(5)
            self.server.server_close()
        self.store.close()
        self.tmp.cleanup()

    def insert(self, table, **values):
        conn = self.store._conn()
        conn.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES"
                     f" ({','.join('?' for _ in values)})", tuple(values.values()))
        conn.commit()

    def session(self, sid="same", agent="a", ts=TS, model="model_%"):
        self.insert("sessions", session_id=sid, adapter_id=agent,
                    first_ts=ts, last_ts=ts, model=model, cwd="/workspace")

    def span(self, sid="same", agent="a", trace="t", span="p", **kw):
        values = dict(session_id=sid, adapter_id=agent, trace_id=trace,
                      span_id=span, kind="llm", name=f"{agent}-{span}",
                      start_ts=TS, end_ts=TS, duration_ms=10, ended=1,
                      synthetic=0, status="ok", input_tokens=3,
                      output_tokens=2, cache_read_tokens=1, model="model_%")
        values.update(kw)
        self.insert("spans", **values)

    def populate(self, sid="same"):
        for agent, n in (("a", 3), ("b", 100)):
            self.session(sid, agent)
            self.span(sid, agent, trace=agent, span=agent,
                      kind="task", synthetic=1, input_tokens=None,
                      output_tokens=None, cache_read_tokens=None)
            self.span(sid, agent, trace=agent, span=agent + "-child",
                      input_tokens=n, duration_ms=n,
                      status="error" if agent == "b" else "ok",
                      ended=0 if agent == "b" else 1)

    def get(self, path):
        if self.server is None:
            self.server = make_server(self.store, Indexer(self.store, []),
                                      host="127.0.0.1", port=0, token="test-token")
            self.server.RequestHandlerClass = ClosingHandler
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            conn.request("GET", path, headers={"Authorization": "Bearer test-token"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_list_correlated_totals_and_exact_filters(self):
        self.populate()
        self.span(agent="b", trace="b2", span="extra", input_tokens=7)
        rows = {r["adapter_id"]: r for r in query.list_sessions(self.store)["sessions"]}
        self.assertEqual(rows["a"]["tokens"], {"input": 3, "output": 2})
        self.assertEqual(rows["a"]["trace_count"], 1)
        self.assertEqual(rows["b"]["tokens"]["input"], 107)
        self.assertEqual(rows["b"]["trace_count"], 2)
        for agent in ("a", "b", "a%", "' OR 1=1 --", ""):
            result = query.list_sessions(self.store, agent=agent, model="model_%")
            self.assertEqual(result["total"], int(agent in ("a", "b")))
        self.assertEqual(query.list_sessions(self.store, model="model")["total"], 0)
        status, result = self.get("/api/sessions?" + urlencode(dict(agent="a", model="model_%")))
        self.assertEqual(status, 200)
        self.assertEqual(result["sessions"], [rows["a"]])

    def test_resolution_http_and_sql(self):
        self.populate()
        for fn in (query.session_detail, query.session_metrics):
            with self.assertRaises(query.AmbiguousSessionError) as raised:
                fn(self.store, "same")
            self.assertIsInstance(raised.exception, ValueError)
            self.assertIn("--agent", str(raised.exception))
            self.assertEqual(raised.exception.adapters, ["a", "b"])
            for selected in ("unknown", "a%", "' OR 1=1 --", ""):
                self.assertIsNone(fn(self.store, "same", agent=selected))
            self.assertIsNone(fn(self.store, "absent"))
        for suffix in ("", "/metrics"):
            path = "/api/sessions/same" + suffix
            status, result = self.get(path)
            self.assertEqual(status, 409)
            self.assertIn("choose agent", result["error"])
            self.assertEqual(result["adapters"], ["a", "b"])
            for selected in ("unknown", "a%", ""):
                self.assertEqual(self.get(path + "?" + urlencode(dict(agent=selected)))[0], 404)
            self.assertEqual(self.get("/api/sessions/absent" + suffix)[0], 404)
            for selected in ("a", "b"):
                status, result = self.get(path + "?agent=" + selected)
                self.assertEqual(status, 200)
                self.assertEqual(result["adapter_id"], selected)
                self.assertEqual(result["tokens"]["input"], 3 if selected == "a" else 100)
        metrics = query.session_metrics(self.store, "same", agent="a")
        assert metrics is not None
        self.assertEqual((metrics["spans"], metrics["traces"], metrics["errors"], metrics["unclosed"]),
                         (2, 1, 0, 0))
        self.assertEqual(metrics["llm"]["max_ms"], 3)
        self.assertEqual([r["name"] for r in metrics["slowest"]], ["a-a-child"])
        self.assertEqual([r["adapter_id"] for r in metrics["recent_traces"]], ["a"])
        detail = query.session_detail(self.store, "same", agent="a")
        assert detail is not None
        self.assertEqual((detail["turn_count"], detail["turns"][0]["spans"], detail["errors"]), (1, 1, 0))

    def test_unique_backcompat_and_literal_once_decode(self):
        for i, sid in enumerate(("Unicode雪/part%2F/metrics", "Unicode雪/part/metrics", "  raw % /  ")):
            self.session(sid)
            self.span(sid, trace=str(i), span=str(i), kind="task", synthetic=1)
            for suffix, fn in (("", query.session_detail), ("/metrics", query.session_metrics)):
                status, result = self.get("/api/sessions/" + quote(sid, safe="") + suffix)
                self.assertEqual(status, 200)
                self.assertEqual(result["session_id"], sid)
                self.assertEqual(result["adapter_id"], "a")
                direct = fn(self.store, sid)
                assert direct is not None
                self.assertEqual(direct["adapter_id"], "a")

    def test_literal_adapter_once_decode(self):
        for i, agent in enumerate(("适配器%2F/raw", "适配器//raw")):
            self.session(agent=agent)
            self.span(agent=agent, trace=str(i), span=str(i), kind="task")
        for agent in ("适配器%2F/raw", "适配器//raw"):
            for suffix in ("", "/metrics"):
                status, result = self.get("/api/sessions/same" + suffix + "?" +
                                          urlencode(dict(agent=agent)))
                self.assertEqual(status, 200)
                self.assertEqual(result["adapter_id"], agent)

    def test_trace_collisions_stay_in_namespace(self):
        # Current schema permits shared trace IDs with distinct span IDs. This
        # catches both unscoped child reads and root JOIN multiplication/leaks.
        self.session()
        self.session(agent="b")
        self.session("other", "a")
        self.span(trace="shared", span="shared", kind="task", synthetic=1,
                  input_tokens=None, output_tokens=None, cache_read_tokens=None)
        self.span(trace="shared", span="own", input_tokens=5)
        self.span(agent="b", trace="shared", span="foreign", input_tokens=900,
                  duration_ms=900, status="error")
        self.span(sid="other", trace="shared", span="other-session", input_tokens=800)
        # A foreign root matches trace/span IDs unless the join is namespaced.
        self.span(agent="b", trace="collision", span="collision", kind="task", name="foreign-root")
        self.span(trace="collision", span="own-child", input_tokens=7)
        detail = query.session_detail(self.store, "same", agent="a")
        assert detail is not None
        self.assertEqual(detail["tokens"]["input"], 5)
        self.assertEqual(detail["turns"][0]["spans"], 1)
        metrics = query.session_metrics(self.store, "same", agent="a")
        assert metrics is not None
        self.assertEqual(metrics["tokens"]["input"], 12)
        self.assertEqual(metrics["errors"], 0)
        self.assertEqual(metrics["spans"], 3)
        recent = {r["trace_id"]: r for r in metrics["recent_traces"]}
        self.assertEqual(recent["shared"]["tokens"]["input"], 5)
        self.assertEqual(recent["collision"]["name"], "trace")
        self.assertEqual(recent["collision"]["span_count"], 1)

    def test_session_interruption_uses_strict_window_boundaries(self):
        self.session()
        stamp = "2026-11-12T00:00:{:02d}.000Z".format
        windows = (
            ("adjacent", 0, 2, 2000),
            ("same-start", 0, 1, 1000),
            ("end-only", None, 1, None),
            ("interrupted", 2, 6, 4000),
            ("open-inside", 4, None, None),
            ("last", 6, 7, 1000),
        )
        for trace, start, end, duration in windows:
            self.span(trace=trace, span=trace, kind="task", ended=int(end is not None),
                      start_ts=stamp(start) if start is not None else None,
                      end_ts=stamp(end) if end is not None else None, duration_ms=duration)
        detail = query.session_detail(self.store, "same")
        assert detail is not None
        flags = {row["trace_id"]: row["interrupted"] for row in detail["turns"]
                 if "interrupted" in row}
        self.assertEqual(flags, {"adjacent": False, "same-start": False,
                                 "interrupted": True, "last": False})
        self.assertEqual(detail["work_excluded_turns"], 1)
        self.assertEqual(detail["work_ms"], 4000)
        self.assertEqual(detail["outside_ms"], 3000)

    def test_session_timeline_compares_instants_across_offsets(self):
        first = "2026-11-11T23:59:59.9Z"
        last = "2026-11-11T19:00:06-05:00"
        for trace, start, end, duration in (
            ("resumed", "2026-11-12T08:00:00.1+08:00", "2026-11-12T00:00:04Z", 3900),
            ("inside", "2026-11-12T00:00:02Z", None, None),
            ("adjacent", "2026-11-12T01:00:04+01:00", "2026-11-12T01:00:05.12+01:00", 1120),
            ("open-last", last, None, None),
            ("end-only", None, first, None),
            ("unknown", None, None, None),
        ):
            self.span(trace=trace, span=trace, kind="task", ended=int(end is not None),
                      start_ts=start, end_ts=end, duration_ms=duration)
        status, detail = self.get("/api/sessions/same")
        self.assertEqual(status, 200)
        self.assertEqual((detail["start"], detail["end"], detail["wall_ms"]), (first, last, 6100))
        self.assertEqual([row["trace_id"] for row in detail["turns"]],
                         ["end-only", "resumed", "inside", "adjacent", "open-last", "unknown"])
        flags = {row["trace_id"]: row["interrupted"] for row in detail["turns"]
                 if "interrupted" in row}
        self.assertEqual(flags, {"resumed": True, "adjacent": False})
        self.assertEqual((detail["work_ms"], detail["outside_ms"], detail["turn_p95_ms"]),
                         (1120, 4980, 1120))

    def test_integrations_last_activity_uses_latest_valid_instant_per_adapter(self):
        latest = "2026-11-11T19:00:00.100001-05:00"
        for span, start, end in (
            ("closed", "2026-11-12T00:00:00Z", "2026-11-12T08:00:00.100000+08:00"),
            ("open", "2026-11-12T00:00:00.100000Z", None),
            ("valid-start", latest, "invalid-end"),
            ("untimed", None, None),
        ):
            self.span(agent="hermes", span=span, start_ts=start, end_ts=end,
                      ended=int(span != "open"))
        pi_end = "2026-11-12T19:00:00.1-05:00"
        self.span(agent="pi", start_ts=None, end_ts=pi_end)
        self.span(agent="pi", span="earlier", start_ts="2026-11-13T08:00:00.099999+08:00",
                  end_ts=None, ended=0)
        self.span(agent="codex", start_ts="invalid-start", end_ts=None, ended=0)

        status, body = self.get("/api/adapters")
        self.assertEqual(status, 200)
        observed = {row["adapter_id"]: row["observed"] for row in body["adapters"]}
        self.assertEqual(observed["pi"], {
            "adapter_id": "pi", "spans": 2, "unclosed": 1, "last_activity": pi_end})
        self.assertEqual(observed["hermes"], {
            "adapter_id": "hermes", "spans": 4, "unclosed": 1, "last_activity": latest})
        self.assertEqual(observed["codex"], {
            "adapter_id": "codex", "spans": 1, "unclosed": 1, "last_activity": None})

    def test_open_span_totals_count_only_observed_spans(self):
        self.span(agent="hermes", trace="derived", span="derived", kind="task",
                  synthetic=1, ended=0, status="running", end_ts=None)
        self.span(agent="hermes", trace="derived", span="closed", parent_span_id="derived")
        self.span(agent="pi", trace="native", span="native", kind="task",
                  ended=0, status="running", end_ts=None)
        self.store.refresh_projections()

        with self.subTest(endpoint="overview"):
            status, body = self.get("/api/overview")
            self.assertEqual(status, 200)
            self.assertEqual((body["traces"], body["spans"], body["unclosed"]), (2, 3, 1))
        with self.subTest(endpoint="adapters"):
            status, body = self.get("/api/adapters")
            self.assertEqual(status, 200)
            observed = {row["adapter_id"]: row["observed"] for row in body["adapters"]}
            self.assertEqual(observed["hermes"], {
                "adapter_id": "hermes", "spans": 2, "unclosed": 0, "last_activity": TS})
            self.assertEqual(observed["pi"], {
                "adapter_id": "pi", "spans": 1, "unclosed": 1, "last_activity": TS})

    def test_session_turn_status_matches_observed_trace_status(self):
        self.session()
        for trace, synthetic, root_ended, root_status, child_status in (
            ("derived-closed", 1, 0, "running", "ok"),
            ("derived-open", 1, 1, "ok", "running"),
            ("derived-failed", 1, 1, "ok", "error"),
            ("native-child-open", 0, 1, "ok", "running"),
            ("native-root-failed", 0, 1, "error", "ok"),
            ("native-failure-before-close", 0, 0, "running", "error"),
        ):
            self.span(trace=trace, span=trace, kind="task", synthetic=synthetic,
                      ended=root_ended, status=root_status, end_ts=TS if root_ended else None)
            self.span(trace=trace, span="child", parent_span_id=trace, status=child_status,
                      ended=int(child_status != "running"),
                      end_ts=None if child_status == "running" else TS)
        self.store.refresh_projections()

        status, detail = self.get("/api/sessions/same?agent=a")
        self.assertEqual(status, 200)
        self.assertEqual(detail["turn_count"], 6)
        turns = {turn["trace_id"]: (turn["status"], turn["errors"]) for turn in detail["turns"]}
        self.assertEqual(turns, {
            "derived-closed": ("ok", 0),
            "derived-open": ("incomplete", 0),
            "derived-failed": ("error", 1),
            "native-child-open": ("incomplete", 0),
            "native-root-failed": ("error", 1),
            "native-failure-before-close": ("error", 1),
        })
        self.assertEqual(detail["errors"], 3)
        status, metrics = self.get("/api/sessions/same/metrics?agent=a")
        self.assertEqual(status, 200)
        self.assertEqual(metrics["errors"], detail["errors"])
        self.assertEqual({row["trace_id"]: row["status"] for row in metrics["recent_traces"]},
                         {trace: result[0] for trace, result in turns.items()})

    def test_session_percentiles_distinguish_missing_and_zero_durations(self):
        self.session()
        for i in range(3):
            trace = f"open-{i}"
            self.span(trace=trace, span=trace, kind="task", ended=0,
                      end_ts=None, duration_ms=None)
        for trace, end, duration, expected in (
            (None, None, None, (None, None)),
            ("instant", TS, 0, (0, 0)),
            ("measured", "2026-11-12T00:00:01.000Z", 1000, (1000, 1000)),
        ):
            with self.subTest(trace=trace):
                if trace is not None:
                    self.span(trace=trace, span=trace, kind="task",
                              end_ts=end, duration_ms=duration)
                detail = query.session_detail(self.store, "same")
                assert detail is not None
                self.assertEqual((detail["turn_p50_ms"], detail["turn_p95_ms"]), expected)
                self.assertEqual(detail["work_ms"], duration or 0)

    def test_trace_duration_flags_use_other_traces_first_start_in_same_namespace(self):
        stamp = "2026-11-12T00:00:{:02d}.000Z".format
        for span, start, end in (
            ("boundary-only", 10, 20),
            ("interrupted", 20, 40),
            ("own-spans-only", 40, 50),
            ("start-only", 41, None),
            ("end-only", None, 42),
        ):
            self.span(trace="target", span=span,
                      start_ts=stamp(start) if start is not None else None,
                      end_ts=stamp(end) if end is not None else None,
                      ended=int(end is not None))
        self.span(trace="a-later", span="point-inside", start_ts=stamp(35), end_ts=None, ended=0)
        self.span(trace="b-boundaries", span="at-start", start_ts=stamp(10), end_ts=stamp(10))
        self.span(trace="b-boundaries", span="not-first", start_ts=stamp(15), end_ts=stamp(15))
        self.span(trace="c-adjacent", span="at-end", start_ts=stamp(20), end_ts=stamp(20))
        for sid, agent in (("same", "b"), ("foreign", "a")):
            self.span(sid, agent, trace="foreign", start_ts=stamp(16), end_ts=stamp(16))
        detail = query.get_trace(self.store, "target")
        assert detail is not None
        flags = {span["span_id"]: span["duration_suspect"] for span in detail["spans"]
                 if "duration_suspect" in span}
        self.assertEqual(flags, {"boundary-only": False, "interrupted": True,
                                 "own-spans-only": False})

    def test_trace_pagination_orders_timestamp_ties_by_full_identity(self):
        rows = [("b", "same", "trace"), ("a", "same", "trace"), ("a", "other", "trace"),
                ("a", "same", "earlier-id"), ("a", None, "trace")]
        for i, (agent, sid, tid) in enumerate(rows):
            self.span(sid, agent, trace=tid, span=f"span-{i}")
        newer = "2026-11-12T00:00:01.000Z"
        self.span(agent="b", trace="newer", start_ts=newer, end_ts=newer)
        expected = [("b", "same", "newer"), rows[4], rows[2], rows[3], rows[1], rows[0]]
        actual = []
        for offset in range(0, len(expected), 2):
            page = query.list_traces(self.store, limit=2, offset=offset)
            self.assertEqual(page["total"], len(expected))
            actual.extend((r["adapter_id"], r["session_id"], r["trace_id"]) for r in page["traces"])
        self.assertEqual(actual, expected)

    def test_since_equivalent_instants_inclusive_sql_and_http(self):
        timestamps = (TS, "2026-11-12T08:00:00+08:00", "2026-11-12T00:00:00Z",
                      "2026-11-12", "2026-11-11T19:00:00-05:00")
        for i, ts in enumerate(timestamps):
            self.session(str(i), ts=ts)
            self.span(str(i), trace=str(i), span=str(i), start_ts=ts, end_ts=ts)
        self.session("older", ts="2026-11-11T23:59:59.999999Z")
        self.span("older", trace="older", span="older", start_ts="2026-11-11T23:59:59.999999Z")
        for since in timestamps:
            for route, fn in (("sessions", query.list_sessions), ("traces", query.list_traces)):
                with self.subTest(since=since, route=route):
                    result = fn(self.store, since=since)
                    self.assertEqual(result["total"], len(timestamps))
                    status, http = self.get("/api/" + route + "?" + urlencode(dict(since=since)))
                    self.assertEqual(status, 200)
                    self.assertEqual(http["total"], len(timestamps))
        self.assertEqual(query.list_sessions(self.store, since="2026-11-12T00:00:00.000001Z")["total"], 0)

    def test_session_pagination_orders_last_activity_by_instant(self):
        rows = [
            ("same", "b", "2026-11-12T01:00:02.1+01:00"),
            ("same", "a", "2026-11-12T00:00:02.100000Z"),
            ("newest", "a", "2026-11-11T19:00:03-05:00"),
            ("older", "a", "2026-11-12T08:00:02.099999+08:00"),
            ("unknown", "a", "invalid"),
        ]
        for sid, agent, ts in rows:
            self.session(sid, agent, ts=ts)

        actual = []
        for offset in (0, 2, 4):
            status, page = self.get("/api/sessions?" + urlencode({"limit": 2, "offset": offset}))
            self.assertEqual(status, 200)
            self.assertEqual(page["total"], len(rows))
            self.assertEqual(page["has_more"], offset < 4)
            actual.extend((r["session_id"], r["adapter_id"], r["last_ts"]) for r in page["sessions"])
        self.assertEqual(actual, [rows[2], rows[1], rows[0], rows[3], rows[4]])

        status, page = self.get("/api/sessions?" + urlencode({"since": rows[1][2]}))
        self.assertEqual(status, 200)
        self.assertEqual(page["total"], 3)
        self.assertEqual([(r["session_id"], r["adapter_id"]) for r in page["sessions"]],
                         [("newest", "a"), ("same", "a"), ("same", "b")])

    def test_trace_since_uses_earliest_instant_across_span_offsets(self):
        earliest = "2026-11-12T01:00:00+01:00"
        later = "2026-11-11T19:00:01-05:00"
        self.span(trace="mixed", span="earliest", start_ts=None, end_ts=earliest)
        self.span(trace="mixed", span="later", start_ts=later, end_ts=later)
        self.span(trace="later", start_ts=later, end_ts=later)
        self.span(trace="unknown", start_ts=None, end_ts=None)

        for since, expected in ((TS, {"mixed": 2, "later": 1}),
                                ("2026-11-12T00:00:00.000001Z", {"later": 1})):
            with self.subTest(since=since):
                result = query.list_traces(self.store, since=since)
                self.assertEqual(result["total"], len(expected))
                self.assertEqual({row["trace_id"]: row["span_count"] for row in result["traces"]},
                                 expected)
                status, http = self.get("/api/traces?" + urlencode({"since": since}))
                self.assertEqual(status, 200)
                self.assertEqual(http, result)

    def test_trace_list_bounds_and_pagination_use_actual_instants(self):
        first = "2026-11-12T01:00:00.00101+01:00"
        last = "2026-11-11T19:00:02.00201-05:00"
        self.span(trace="mixed", span="first", start_ts="invalid", end_ts=first)
        self.span(trace="mixed", span="last", start_ts=last, end_ts=None)
        self.span(trace="mixed", span="middle", start_ts="2026-11-12T00:00:01.000Z",
                  end_ts="2026-11-12T00:00:02.002009Z")
        self.span(trace="newest", start_ts="2026-11-11T19:00:01-05:00", end_ts=None)
        self.span(trace="same-start", start_ts="2026-11-12T00:00:00.001010Z", end_ts=None)
        self.span(trace="pre-epoch", start_ts="1969-12-31T23:59:59.999999Z", end_ts=None)
        self.span(trace="unknown", start_ts=None, end_ts=None)

        status, listing = self.get("/api/traces")
        self.assertEqual(status, 200)
        self.assertEqual(listing["total"], 5)
        self.assertEqual([row["trace_id"] for row in listing["traces"]],
                         ["newest", "mixed", "same-start", "pre-epoch", "unknown"])
        status, page = self.get("/api/traces?" + urlencode({"since": first, "limit": 1, "offset": 1}))
        self.assertEqual(status, 200)
        self.assertEqual(page["total"], 3)
        row, = page["traces"]
        self.assertEqual((row["trace_id"], row["start"], row["end"], row["duration_ms"]),
                         ("mixed", first, last, 2001))
        status, detail = self.get("/api/traces/mixed")
        self.assertEqual(status, 200)
        keys = ("start", "end", "duration_ms")
        self.assertEqual(tuple(row[key] for key in keys), tuple(detail[key] for key in keys))
        self.assertEqual(tuple(listing["traces"][-1][key] for key in keys), (None, None, None))
        status, metrics = self.get("/api/sessions/same/metrics")
        self.assertEqual(status, 200)
        self.assertEqual(metrics["recent_traces"], listing["traces"])

    def test_trace_detail_bounds_use_instants_and_ignore_missing_times(self):
        first = "2026-11-12T01:00:00.00101+01:00"
        last = "2026-11-11T19:00:02.00201-05:00"
        self.span(span="first", start_ts=first, end_ts=None)
        self.span(span="last", start_ts=None, end_ts=last)
        self.span(span="middle", start_ts="2026-11-12T00:00:01.000Z",
                  end_ts="2026-11-12T00:00:02.002009Z")
        self.span(span="untimed", start_ts=None, end_ts=None)
        self.span(trace="unknown", start_ts=None, end_ts=None)

        status, trace = self.get("/api/traces/t")
        self.assertEqual(status, 200)
        self.assertEqual((trace["start"], trace["end"], trace["duration_ms"]), (first, last, 2001))
        self.assertEqual({span["span_id"] for span in trace["spans"]},
                         {"first", "last", "middle", "untimed"})
        status, unknown = self.get("/api/traces/unknown")
        self.assertEqual(status, 200)
        self.assertEqual((unknown["start"], unknown["end"], unknown["duration_ms"]), ("", "", None))

    def test_invalid_since_is_400(self):
        for since in ("2026-02-30", "2026-13-01", "2026-11-12T25:00:00Z", "yesterday", "",
                      "2026-11-12T00:00:00", "2026-11-12T00:00:00+08:99", "2026-11-12' OR 1=1 --"):
            for route, fn in (("sessions", query.list_sessions), ("traces", query.list_traces)):
                with self.subTest(since=since, route=route):
                    with self.assertRaises(query.InvalidSinceError):
                        fn(self.store, since=since)
                    status, result = self.get("/api/" + route + "?" + urlencode(dict(since=since)))
                    self.assertEqual(status, 400)
                    self.assertIn("UTC", result["error"])


if __name__ == "__main__":
    unittest.main()
