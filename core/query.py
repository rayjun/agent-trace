"""Query service — the semantic layer between the store and every surface
(HTTP API now, SDK later). Returns plain dicts; transport lives elsewhere.

Trace listing derives traces by GROUPing spans on trace_id rather than from a
materialized table: one less projection to keep consistent, and at local
scale (tens of thousands of spans) the group-by is milliseconds.

Status rollup rule (used everywhere, defined once):
  error      — any span in a failure terminal state
  incomplete — no failure, but at least one span never closed
  ok         — everything closed cleanly
"""

from __future__ import annotations

import json
import re
import sqlite3
from bisect import bisect_right
from datetime import datetime, timezone
from typing import Any

from core.storage.sqlite_store import TraceStore

class AmbiguousSessionError(ValueError):
    """A literal session ID exists in more than one adapter namespace."""

    def __init__(self, session_id: str, adapters: list[str]) -> None:
        self.session_id = session_id
        self.adapters = adapters
        super().__init__("session ID is ambiguous; choose agent with ?agent=ADAPTER or --agent ADAPTER")


class AmbiguousTraceError(ValueError):
    """A trace ID needs an adapter/session selector to identify its namespace."""

    def __init__(self, trace_id: str) -> None:
        self.trace_id = trace_id
        super().__init__("trace ID is ambiguous; choose agent and session with ?agent=ADAPTER&session=SESSION")


def _trace_context(store: TraceStore, trace_id: str, agent: str | None,
                   session: str | None, *, sessionless: bool) -> tuple[str, str | None] | None:
    where, params = ["trace_id = ?"], [trace_id]
    for column, value in (("adapter_id", agent), ("session_id", session)):
        if value is not None:
            where.append(f"{column} = ?")
            params.append(value)
    if sessionless:
        where.append("session_id IS NULL")
    rows = store.query("SELECT DISTINCT adapter_id, session_id FROM spans WHERE "
                       + " AND ".join(where), tuple(params))
    if len(rows) > 1:
        raise AmbiguousTraceError(trace_id)
    return (rows[0]["adapter_id"], rows[0]["session_id"]) if rows else None


class InvalidSinceError(ValueError):
    """The since filter is not an accepted ISO date/timestamp."""


_ISO_SINCE = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}:\d{2}"
    r"(?:\.(\d{1,6}))?(?:[Zz]|[+-]\d{2}:\d{2}))?", re.ASCII)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _instant_us(value: str | None) -> int | None:
    """Exact UTC microseconds; date-only means UTC, naive timestamps rejected.

    No machine-local timezone inference, float rounding, or lexical timestamp
    comparison. Invalid stored timestamps do not match a since filter.
    """
    if not isinstance(value, str) or (match := _ISO_SINCE.fullmatch(value)) is None:
        return None
    try:
        # fromisoformat accepts out-of-range offset minutes; reject them first.
        if value[-6:-5] in ("+", "-"):
            if int(value[-5:-3]) > 23 or int(value[-2:]) > 59:
                return None
        fraction = match[1]
        if fraction and len(fraction) not in (3, 6):
            value = value[:match.start(1)] + fraction.ljust(6, "0") + value[match.end(1):]
        dt = datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
        dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
        delta = dt.astimezone(timezone.utc) - _EPOCH
        return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    except (ValueError, OverflowError):
        return None


def _register_instant_us(store: TraceStore) -> None:
    # Connections are thread-local; register on the connection doing this query.
    store._conn().create_function("trace_instant_us", 1, _instant_us, deterministic=True)


def _since_instant(since: str) -> int:
    instant = _instant_us(since)
    if instant is None:
        raise InvalidSinceError(
            "invalid since: expected ISO YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS"
            "[.ffffff](Z|+HH:MM); dates use UTC, timestamps require a timezone")
    return instant


def _session_agent(store: TraceStore, session_id: str, agent: str | None) -> str | None:
    # Spans also count: older indexes can have spans before session refresh.
    sql = ("SELECT adapter_id FROM sessions WHERE session_id = ?"
           " UNION SELECT adapter_id FROM spans WHERE session_id = ?")
    params: tuple[Any, ...] = (session_id, session_id)
    if agent is not None:
        sql = "SELECT adapter_id FROM (" + sql + ") WHERE adapter_id = ?"
        params += (agent,)
    adapters = sorted(r["adapter_id"] for r in store.query(sql, params))
    if len(adapters) > 1:
        raise AmbiguousSessionError(session_id, adapters)
    return adapters[0] if adapters else None


_INSTANT_BYTES = 8


def _instant_key(instant: int) -> bytes:
    # Bias signed microseconds so SQLite's byte order matches chronological order.
    return (instant + (1 << 63)).to_bytes(_INSTANT_BYTES, "big")


def _trace_time_key(primary: str | None, fallback: str | None) -> bytes | None:
    instant = _instant_us(primary)
    text = primary
    if instant is None:
        instant = _instant_us(fallback)
        text = fallback
    return _instant_key(instant) + text.encode() if instant is not None and text is not None else None


def _register_trace_time_key(store: TraceStore) -> None:
    store._conn().create_function("trace_time_key", 2, _trace_time_key, deterministic=True)


_TRACE_FIRST_KEY = "MIN(trace_time_key(s.start_ts, s.end_ts))"
_TRACE_FIRST_INSTANT = f"substr({_TRACE_FIRST_KEY}, 1, {_INSTANT_BYTES})"
_TRACE_UNCLOSED = "SUM(s.ended = 0 AND s.synthetic = 0)"
_TRACE_ERRORS = "SUM(s.status IN ('error','interrupted','cancelled') AND s.synthetic = 0)"
_TRACE_GROUP_BY = " GROUP BY s.adapter_id, s.session_id, s.trace_id"
_TRACE_STATUS_FILTERS = {
    "error": f"{_TRACE_ERRORS} > 0",
    "incomplete": f"{_TRACE_ERRORS} = 0 AND {_TRACE_UNCLOSED} > 0",
    "ok": f"{_TRACE_ERRORS} = 0 AND {_TRACE_UNCLOSED} = 0",
}


_TRACE_SELECT = f"""
SELECT s.trace_id AS trace_id,
       {_TRACE_FIRST_KEY} AS first_key,
       MAX(trace_time_key(s.end_ts, s.start_ts)) AS last_key,
       COUNT(*) AS span_count,
       -- Synthetic task rows only MIRROR their children, so letting them vote
       -- in these aggregates is self-fulfilling: a root marked `interrupted`
       -- because a child is open would itself count as an error and flip the
       -- trace from `incomplete` to `error`. Same rule as overview/per_agent.
       {_TRACE_UNCLOSED} AS unclosed,
       {_TRACE_ERRORS} AS errors,
       SUM(COALESCE(s.input_tokens, 0)) AS input_tokens,
       SUM(COALESCE(s.output_tokens, 0)) AS output_tokens,
       SUM(COALESCE(s.cache_read_tokens, 0)) AS cache_read_tokens,
       MIN(s.adapter_id) AS adapter_id,
       MAX(s.session_id) AS session_id,
       root.name AS root_name,
       root.status AS root_status
FROM spans s
LEFT JOIN spans root ON root.span_id = s.trace_id
    AND root.trace_id = s.trace_id AND root.kind = 'task'
    AND root.adapter_id = s.adapter_id AND root.session_id IS s.session_id
"""


def _trace_status(errors: int, unclosed: int) -> str:
    if errors:
        return "error"
    if unclosed:
        return "incomplete"
    return "ok"


def _row_to_trace(row: sqlite3.Row) -> dict[str, Any]:
    first: bytes | None = row["first_key"]
    last: bytes | None = row["last_key"]
    duration_ms = None
    if first is not None and last is not None:
        elapsed_us = int.from_bytes(last[:_INSTANT_BYTES], "big") - int.from_bytes(first[:_INSTANT_BYTES], "big")
        duration_ms = max(0, elapsed_us) // 1000
    return {
        "trace_id": row["trace_id"],
        "name": row["root_name"] or "trace",
        "adapter_id": row["adapter_id"],
        "session_id": row["session_id"],
        "status": _trace_status(row["errors"], row["unclosed"]),
        "start": first[_INSTANT_BYTES:].decode() if first is not None else None,
        "end": last[_INSTANT_BYTES:].decode() if last is not None else None,
        "duration_ms": duration_ms,
        "span_count": row["span_count"],
        "unclosed": row["unclosed"],
        "tokens": {
            "input": row["input_tokens"],
            "output": row["output_tokens"],
            "cache_read": row["cache_read_tokens"],
        },
    }


def list_traces(store: TraceStore, *, agent: str | None = None,
                session: str | None = None,
                status: str | None = None, since: str | None = None,
                limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """Trace list. `since` filters WHOLE traces by their earliest known instant.

    The filter is applied to the aggregate, not spliced into the span WHERE
    clause: filtering rows first would clamp `start` upward and drop the
    tokens/spans of earlier work, so a long trace would silently report a
    partial duration and a partial token count.
    """
    where: list[str] = []
    having: list[str] = []
    params: list[Any] = []
    if agent:
        where.append("s.adapter_id = ?")
        params.append(agent)
    if session is not None:
        where.append("s.session_id = ?")
        params.append(session)
    if status is not None and status in _TRACE_STATUS_FILTERS:
        having.append(_TRACE_STATUS_FILTERS[status])
    if since is not None:
        having.append(f"{_TRACE_FIRST_INSTANT} >= ?")
        params.append(_instant_key(_since_instant(since)))
    _register_trace_time_key(store)

    filters = (" WHERE " + " AND ".join(where) if where else "") + _TRACE_GROUP_BY
    if having:
        filters += " HAVING " + " AND ".join(having)
    total_row = store.one(f"SELECT COUNT(*) AS n FROM (SELECT 1 FROM spans s{filters})",
                          tuple(params))
    total = total_row["n"] if total_row else 0
    rows = store.query(
        _TRACE_SELECT + filters
        + f" ORDER BY {_TRACE_FIRST_INSTANT} DESC, s.adapter_id, s.session_id, s.trace_id LIMIT ? OFFSET ?",
        tuple(params) + (limit, offset))
    return {"total": total, "traces": [_row_to_trace(r) for r in rows]}


def list_trace_adapters(store: TraceStore) -> list[str]:
    return [row["adapter_id"] for row in store.query(
        "SELECT DISTINCT adapter_id FROM spans ORDER BY adapter_id")]


# Deliberately explicit: summary/metrics must never fetch payload columns.
_SPAN_METADATA = (
    "span_id, trace_id, session_id, parent_span_id, kind, name, status,"
    " start_ts, end_ts, duration_ms, model, input_tokens, output_tokens,"
    " cache_read_tokens, agent_version, synthetic, ended"
)


_OTHER_TRACE_STARTS = (
    "SELECT MIN(trace_instant_us(start_ts)) AS start_us FROM spans"
    " WHERE session_id = ? AND adapter_id = ? AND trace_id != ? AND start_ts IS NOT NULL"
    " GROUP BY trace_id HAVING start_us IS NOT NULL"
)


def get_trace(store: TraceStore, trace_id: str, *,
              summary: bool = False, agent: str | None = None,
              session: str | None = None, sessionless: bool = False) -> dict[str, Any] | None:
    context = _trace_context(store, trace_id, agent, session, sessionless=sessionless)
    if context is None:
        return None
    adapter, session_id = context
    params = (trace_id, adapter, session_id)
    _register_instant_us(store)
    columns = _SPAN_METADATA if summary else "*"
    rows = store.query(
        f"SELECT {columns}, COALESCE(trace_instant_us(start_ts), trace_instant_us(end_ts)) AS span_instant"
        " FROM spans WHERE trace_id = ? AND adapter_id = ? AND session_id IS ?"
        " ORDER BY span_instant IS NULL, span_instant, rowid", params)
    if not rows:
        return None
    if summary:
        return {"trace_id": trace_id, "session_id": session_id, "adapter_id": adapter,
                "spans": [_row_to_span_metadata(r) for r in rows]}
    spans = [_row_to_span(r) for r in rows]
    events = [
        {
            # Every envelope field a discrete event needs to round-trip. Each
            # omission here is invisible until something compares payloads:
            # `privacy` and `observed_at` were both being dropped, which made
            # an exported event come back different from the one on disk.
            "event_id": e.get("event_id"),
            "ts": e["ts"],
            "observed_at": e.get("observed_at"),
            "name": (e.get("event") or {}).get("name"),
            "attributes": (e.get("event") or {}).get("attributes"),
            "span_id": e.get("span_id"),
            "privacy": e.get("privacy"),
            "source": e.get("source"),
            "agent_version": e.get("agent_version"),
        }
        for e in (json.loads(r["payload"]) for r in store.query(
            "SELECT payload FROM events WHERE trace_id = ? AND adapter_id = ?"
            " AND session_id IS ? AND type = 'event' ORDER BY ts, rowid", params))
    ]
    # A span whose window CONTAINS the start of another trace in the same session
    # was interrupted: the process died or the session was resumed between its
    # two halves, so its duration is a gap rather than work (one codex span
    # "took" 26 days that way). Structural, so no threshold to tune, and a
    # genuine long call has nothing else starting inside it.
    starts: list[int] = []
    if session_id is not None:
        starts = [r["start_us"] for r in store.query(
            _OTHER_TRACE_STARTS + " ORDER BY start_us", (session_id, adapter, trace_id))]

    first_ts = last_ts = ""
    first_us: int | None = None
    last_us: int | None = None
    for span in spans:
        start, end = span["start"], span["end"]
        start_us, end_us = _instant_us(start), _instant_us(end)
        if start and end:
            next_start = bisect_right(starts, start_us) if start_us is not None else len(starts)
            span["duration_suspect"] = (end_us is not None and next_start < len(starts)
                                        and starts[next_start] < end_us)
        if start_us is None:
            start, start_us = end, end_us
        if end_us is None:
            end, end_us = start, start_us
        if start_us is not None and (first_us is None or start_us < first_us):
            first_ts, first_us = start, start_us
        if end_us is not None and (last_us is None or end_us > last_us):
            last_ts, last_us = end, end_us
    errors = sum(1 for s in spans
                 if s["status"] in ("error", "interrupted", "cancelled")
                 and not s["synthetic"])
    unclosed = sum(1 for s in spans if not s["ended"] and not s["synthetic"])
    # Summing with `or 0` per span turns "no adapter captured usage" into a
    # confident 0, which downstream turns into a token budget that passes and
    # a cost of zero. Report None when NO span has any token figure.
    has_usage = any(t is not None for s in spans
                    for t in (s["tokens"]["input"], s["tokens"]["output"],
                              s["tokens"]["cache_read"]))
    # The workspace belongs to the SESSION, and the adapter records it on a
    # session-level event (the only cheap place: once per session, not per
    # span). Looking only at this trace's spans therefore found nothing on every
    # trace. Prefer a snapshot that carries `git` — a bare `cwd` is not what a
    # reader came for — and fall back to any resource at all.
    workspace = _session_workspace(store, rows[0]["session_id"],
                                   [s.get("resource") for s in spans], adapter)
    return {
        "trace_id": trace_id,
        "adapter_id": rows[0]["adapter_id"],
        "session_id": rows[0]["session_id"],
        "workspace": workspace,
        "status": _trace_status(errors, unclosed),
        "start": first_ts,
        "end": last_ts,
        "duration_ms": (max(0, last_us - first_us) // 1000
                        if first_us is not None and last_us is not None else None),
        "tokens": {
            "input": (sum(s["tokens"]["input"] or 0 for s in spans)
                      if has_usage else None),
            "output": (sum(s["tokens"]["output"] or 0 for s in spans)
                       if has_usage else None),
            "cache_read": (sum(s["tokens"]["cache_read"] or 0 for s in spans)
                           if has_usage else None),
        },
        "spans": spans,
        "events": events,
    }


def _session_workspace(store: TraceStore, session_id: str | None,
                       own: list[Any], adapter: str) -> dict[str, Any] | None:
    """The workspace of the session a trace belongs to.

    Read from the session's events, because that is where an adapter puts it.
    `own` (this trace's spans) is tried first so a per-span resource still wins
    for an adapter that records one there.
    """
    candidates = [r for r in own if isinstance(r, dict)]
    if session_id is not None:
        for row in store.query(
                "SELECT payload FROM events WHERE session_id = ? AND adapter_id = ?"
                ' AND payload LIKE \'%"resource"%\' LIMIT 20', (session_id, adapter)):
            try:
                event = json.loads(row["payload"])
            except (json.JSONDecodeError, TypeError):
                continue
            resource = event.get("resource")
            if isinstance(resource, dict):
                candidates.append(resource)
    if not candidates:
        return None
    for resource in candidates:
        if isinstance(resource.get("git"), dict):
            return resource
    return candidates[0]


def _row_to_span_metadata(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "span_id": row["span_id"],
        "parent_span_id": row["parent_span_id"],
        "kind": row["kind"],
        "name": row["name"],
        # `incomplete` is derived HERE, at read time, not stored: the stored
        # status stays `running` so that a late span_end can self-heal the
        # display without a rewrite. Consumers that read the spans table
        # directly see `running` — docs/schema.md says so.
        "status": row["status"] if row["ended"] else "incomplete",
        "start": row["start_ts"],
        "end": row["end_ts"],
        "duration_ms": row["duration_ms"],
        "model": row["model"],
        "tokens": {
            "input": row["input_tokens"],
            "output": row["output_tokens"],
            "cache_read": row["cache_read_tokens"],
        },
        "agent_version": row["agent_version"],
        "synthetic": bool(row["synthetic"]),
        "ended": bool(row["ended"]),
    }


def _row_to_span(row: sqlite3.Row) -> dict[str, Any]:
    return {
        **_row_to_span_metadata(row),
        **{key: _load(row[key + "_json"]) for key in
           ("input", "output", "error", "attributes", "privacy", "source", "resource")},
    }


def get_span(store: TraceStore, trace_id: str, span_id: str, *,
             agent: str | None = None, session: str | None = None,
             sessionless: bool = False) -> dict[str, Any] | None:
    context = _trace_context(store, trace_id, agent, session, sessionless=sessionless)
    if context is None:
        return None
    adapter, session_id = context
    row = store.one("SELECT * FROM spans WHERE trace_id = ? AND span_id = ?"
                    " AND adapter_id = ? AND session_id IS ?",
                    (trace_id, span_id, adapter, session_id))
    if row is None:
        return None
    span = _row_to_span(row)
    begin, finish = span["start"], span["end"]
    if begin and finish:
        begin_us, finish_us = _instant_us(begin), _instant_us(finish)
        span["duration_suspect"] = False
        if session_id is not None and begin_us is not None and finish_us is not None:
            _register_instant_us(store)
            other = store.one(f"SELECT 1 FROM ({_OTHER_TRACE_STARTS})"
                              " WHERE start_us > ? AND start_us < ? LIMIT 1",
                              (session_id, adapter, trace_id, begin_us, finish_us))
            span["duration_suspect"] = other is not None
    return {**span, "trace_id": row["trace_id"], "session_id": session_id,
            "adapter_id": adapter}


def list_sessions(store: TraceStore, *, limit: int = 100, offset: int = 0,
                  search: str | None = None, agent: str | None = None,
                  model: str | None = None, since: str | None = None) -> dict[str, Any]:
    limit, offset = min(200, max(0, limit)), max(0, offset)
    where: list[str] = []
    params: list[Any] = []
    if search:
        # LIKE metacharacters are literal user text, including the escape itself.
        literal = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("(" + " OR ".join(
            f"s.{column} LIKE ? ESCAPE '\\'" for column in
            ("session_id", "model", "cwd", "adapter_id")) + ")")
        params.extend([f"%{literal}%"] * 4)
    for column, value in (("adapter_id", agent), ("model", model)):
        if value is not None:
            where.append(f"s.{column} = ?")
            params.append(value)
    if since is not None:
        where.append("trace_instant_us(s.last_ts) >= ?")
        params.append(_since_instant(since))
    _register_instant_us(store)
    clause = " WHERE " + " AND ".join(where) if where else ""
    total_row = store.one("SELECT COUNT(*) AS n FROM sessions s" + clause,
                          tuple(params))
    total = total_row["n"] if total_row else 0
    rows = store.query(
        "SELECT s.*, "
        " (SELECT COUNT(DISTINCT trace_id) FROM spans sp"
        "   WHERE sp.session_id = s.session_id AND sp.adapter_id = s.adapter_id) AS trace_count,"
        " (SELECT SUM(sp.input_tokens) FROM spans sp"
        "   WHERE sp.session_id = s.session_id AND sp.adapter_id = s.adapter_id) AS input_tokens,"
        " (SELECT SUM(sp.output_tokens) FROM spans sp"
        "   WHERE sp.session_id = s.session_id AND sp.adapter_id = s.adapter_id) AS output_tokens"
        " FROM sessions s" + clause +
        " ORDER BY trace_instant_us(s.last_ts) DESC, s.session_id, s.adapter_id LIMIT ? OFFSET ?",
        tuple(params) + (limit, offset))
    return {"total": total, "limit": limit, "offset": offset,
            "has_more": offset + len(rows) < total, "sessions": [
        {
            "session_id": r["session_id"],
            "adapter_id": r["adapter_id"],
            "first_ts": r["first_ts"],
            "last_ts": r["last_ts"],
            "ended": bool(r["ended"]),
            "model": r["model"],
            "cwd": r["cwd"],
            "trace_count": r["trace_count"],
            "tokens": {"input": r["input_tokens"], "output": r["output_tokens"]},
        } for r in rows]}


def session_metrics(store: TraceStore, session_id: str, *,
                    agent: str | None = None) -> dict[str, Any] | None:
    """Session-scoped counters and measured work, never synthetic root latency.

    Unknown token components stay null independently. Latencies use nearest-rank
    percentiles over positive, finite, ended, non-synthetic measurements only.
    """
    import math

    adapter = _session_agent(store, session_id, agent)
    if adapter is None:
        return None
    rows = store.query(f"SELECT {_SPAN_METADATA} FROM spans"
                       " WHERE session_id = ? AND adapter_id = ?", (session_id, adapter))
    measured = [r for r in rows if r["ended"] and not r["synthetic"]
                and isinstance(r["duration_ms"], (int, float))
                and math.isfinite(r["duration_ms"]) and r["duration_ms"] > 0]

    def latency(kind: str) -> dict[str, Any]:
        values = sorted(r["duration_ms"] for r in measured if r["kind"] == kind)
        n = len(values)
        return {"n": n, "p50_ms": values[math.ceil(n * .50) - 1] if n else None,
                "p95_ms": values[math.ceil(n * .95) - 1] if n >= 5 else None,
                "max_ms": values[-1] if n else None}

    tokens = {}
    for key, column in (("input", "input_tokens"), ("output", "output_tokens"),
                        ("cache_read", "cache_read_tokens")):
        values = [r[column] for r in rows if r[column] is not None]
        tokens[key] = sum(values) if values else None
    recent_sql = (_TRACE_SELECT + " WHERE s.session_id = ? AND s.adapter_id = ?"
                  + _TRACE_GROUP_BY)
    for column in ("input_tokens", "output_tokens", "cache_read_tokens"):
        recent_sql = recent_sql.replace(f"SUM(COALESCE(s.{column}, 0))",
                                        f"SUM(s.{column})")
    _register_trace_time_key(store)
    recent = store.query(recent_sql +
                         f" ORDER BY {_TRACE_FIRST_INSTANT} DESC, s.trace_id LIMIT 24", (session_id, adapter))
    slowest = sorted(measured, key=lambda r: (-r["duration_ms"], r["trace_id"],
                                             r["span_id"]))[:10]
    return {
        "session_id": session_id,
        "adapter_id": adapter,
        "traces": len({r["trace_id"] for r in rows}), "spans": len(rows),
        "errors": sum(r["status"] in ("error", "interrupted", "cancelled")
                      and not r["synthetic"] for r in rows),
        "unclosed": sum(not r["ended"] and not r["synthetic"] for r in rows),
        "tokens": tokens, "llm": latency("llm"), "tools": latency("tool"),
        "slowest": [{**_row_to_span_metadata(r), "trace_id": r["trace_id"],
                     "session_id": r["session_id"]} for r in slowest],
        "recent_traces": [_row_to_trace(r) for r in recent],
    }


def session_detail(store: TraceStore, session_id: str, *,
                   agent: str | None = None) -> dict[str, Any] | None:
    """One session as a CONVERSATION: every turn, with its own duration.

    A trace is one turn (that is what "Trace: one task execution" means), so a
    reader looking at a trace sees one round and cannot tell how long the
    conversation took, where the time went, or how much of it was the agent
    working rather than the person typing. Those are different numbers and both
    are useful:

      active_ms     — the sum of a session's turn ACTIVE time (what the agent
                      actually spent: the work of each span, added up)
      wall_ms       — first turn's start to last turn's end
      outside_ms    — the difference: the person thinking, the machine idle, or
                      the session sitting open between resumes

    A turn also carries both, because a turn's wall clock is not its work: a
    session that is resumed the next day has a turn whose start and end straddle
    the gap, and summing THOSE produced a session "agent time" of 9.5 days inside
    a 1.1-day window — an impossible number that hid the real one. `active_ms` is
    the sum of a turn's own spans, which cannot exceed the work done.
    """
    adapter = _session_agent(store, session_id, agent)
    if adapter is None:
        return None
    rows = store.query(
        "SELECT * FROM spans WHERE session_id = ? AND adapter_id = ? AND kind = 'task'"
        " ORDER BY COALESCE(start_ts, end_ts)", (session_id, adapter))
    if not rows:
        return None

    timeline = [(row, _instant_us(row["start_ts"]), _instant_us(row["end_ts"]))
                for row in rows]
    timeline.sort(key=lambda item: item[1] if item[1] is not None else (
        item[2] if item[2] is not None else float("inf")))
    first = last = ""
    first_us: int | None = None
    last_us: int | None = None
    turns: list[dict[str, Any]] = []
    _register_instant_us(store)
    for row, begin, finish in timeline:
        start, end = row["start_ts"], row["end_ts"]
        lower, upper = begin, finish
        if lower is None:
            start, lower = end, upper
        if upper is None:
            end, upper = start, lower
        if lower is not None and (first_us is None or lower < first_us):
            first, first_us = start, lower
        if upper is not None and (last_us is None or upper > last_us):
            last, last_us = end, upper
        trace_id = row["trace_id"]
        children = store.query(
            "SELECT kind, name, status, duration_ms, model, synthetic, ended,"
            "       input_tokens, output_tokens, cache_read_tokens,"
            "       COALESCE(trace_instant_us(start_ts), trace_instant_us(end_ts)) AS child_start"
            " FROM spans WHERE trace_id = ? AND span_id != ?"
            " AND session_id = ? AND adapter_id = ?"
            " ORDER BY child_start IS NULL, child_start, rowid",
            (trace_id, row["span_id"], session_id, adapter))
        kinds = sorted({c["kind"] for c in children})
        observed = [c for c in children if not c["synthetic"]]
        if not row["synthetic"]:
            observed.append(row)
        errors = sum(c["status"] in ("error", "interrupted", "cancelled") for c in observed)
        unclosed = sum(not c["ended"] for c in observed)
        child_models = [c["model"] for c in children if c["model"]]
        # The work of this turn: its spans' own durations. Bounded by reality in
        # a way the span's start-end difference is not (a resume gap between a
        # request and its response is not time spent working).
        active = sum(c["duration_ms"] or 0 for c in children)
        turns.append({
            "trace_id": trace_id,
            "name": row["name"],
            "start": row["start_ts"],
            "end": row["end_ts"],
            "duration_ms": row["duration_ms"],
            "active_ms": active,
            "status": _trace_status(errors, unclosed),
            "spans": len(children),
            "kinds": kinds,
            "errors": errors,
            "model": child_models[0] if child_models else None,
            "tokens": {
                "input": sum(c["input_tokens"] or 0 for c in children),
                "output": sum(c["output_tokens"] or 0 for c in children),
                "cache_read": sum(c["cache_read_tokens"] or 0 for c in children),
            },
        })

    # Structural, not a threshold: a turn whose window CONTAINS another turn's
    # start was interrupted — the session was resumed, or the process died and
    # was restarted — so its wall clock is a gap, not work. No magic number, and
    # it cannot be fooled by a slow model: nothing else starts inside a genuine
    # 20-minute call.
    starts = sorted(begin for _, begin, _ in timeline if begin is not None)
    for turn, (_, begin, finish) in zip(turns, timeline):
        if begin is not None and finish is not None:
            next_start = bisect_right(starts, begin)
            turn["interrupted"] = next_start < len(starts) and starts[next_start] < finish

    # Statistics over the turns we can trust. A turn whose window contains
    # another turn's start was interrupted, so its wall clock is partly a gap;
    # including it would report the gap as work (that is how codex's flushed
    # turns produced an 18-hour "average latency"). The count of excluded turns
    # is reported rather than hidden, and `work_ms` is a floor, not a guess.
    trusted = [t for t in turns if not t.get("interrupted")]
    durations: list[int] = []
    for turn in trusted:
        duration: int | None = turn["duration_ms"]
        if duration is not None:
            durations.append(duration)
    durations.sort()
    total = sum(durations)
    wall = (max(0, last_us - first_us) // 1000
            if first_us is not None and last_us is not None else 0)

    def _pct(q: float) -> int | None:
        if not durations:
            return None
        return durations[min(len(durations) - 1, int(q * len(durations)))]

    models: dict[str, dict[str, int]] = {}
    for turn in turns:
        if not turn["model"]:
            continue
        bucket = models.setdefault(turn["model"], {"turns": 0, "input": 0})
        bucket["turns"] += 1
        bucket["input"] += turn["tokens"]["input"]

    return {
        "session_id": session_id,
        "adapter_id": rows[0]["adapter_id"],
        "start": first,
        "end": last,
        "turns": turns,
        "turn_count": len(turns),
        "work_ms": total,
        "work_excluded_turns": len(turns) - len(trusted),
        "turn_p50_ms": _pct(0.50),
        "turn_p95_ms": _pct(0.95),
        "wall_ms": wall,
        # Never negative: clocks in the source data are not guaranteed monotone,
        # and a negative "outside" would read as a bug in the agent.
        # Outside the turns: the session was open but the agent was not running
        # (the person thinking, or the process gone). Measured against the
        # TRUSTED turns only — an interrupted turn's wall clock is itself mostly
        # a gap, and subtracting it made a 27-hour session report zero idle time,
        # i.e. "the agent worked the whole time".
        "outside_ms": max(0, wall - total),
        "interrupted_turns": len(turns) - len(trusted),
        "errors": sum(t["errors"] for t in turns),
        "tokens": {
            "input": sum(t["tokens"]["input"] for t in turns),
            "output": sum(t["tokens"]["output"] for t in turns),
            "cache_read": sum(t["tokens"]["cache_read"] for t in turns),
        },
        "models": models,
    }


def overview(store: TraceStore) -> dict[str, Any]:
    # errors exclude synthetic task rows: a synthetic root only MIRRORS its
    # children's failure — counting it double-counts every real error.
    totals_row = store.one(
        "SELECT (SELECT COUNT(*) FROM (SELECT 1 FROM spans"
        " GROUP BY adapter_id, session_id, trace_id)) AS traces, COUNT(*) AS spans,"
        " SUM(status IN ('error','interrupted','cancelled')"
        "     AND synthetic = 0) AS errors,"
        " SUM(ended = 0 AND synthetic = 0) AS unclosed,"
        " COALESCE(SUM(input_tokens),0) AS in_tok,"
        " COALESCE(SUM(output_tokens),0) AS out_tok,"
        " COALESCE(SUM(cache_read_tokens),0) AS cache_tok"
        " FROM spans")
    # Explicit dict, not the Row: this function reads nine keys and a Row's
    # missing-key behaviour is an exception, so the shape is made total here
    # once instead of trusted at every use.
    totals: dict[str, Any] = dict(totals_row) if totals_row else {}
    per_agent = store.query(
        "SELECT adapter_id, (SELECT COUNT(*) FROM (SELECT 1 FROM spans scoped"
        " WHERE scoped.adapter_id = spans.adapter_id"
        " GROUP BY scoped.session_id, scoped.trace_id)) AS traces,"
        " COUNT(*) AS spans,"
        # synthetic task rows only MIRROR a child's failure; counting them
        # would report two errors for one real one (and disagree with the
        # totals query above, which already excludes them).
        " SUM(status IN ('error','interrupted','cancelled')"
        "     AND synthetic = 0) AS errors,"
        " COALESCE(SUM(input_tokens),0) AS in_tok,"
        " COALESCE(SUM(output_tokens),0) AS out_tok"
        " FROM spans GROUP BY adapter_id ORDER BY traces DESC")
    # Only rows that actually have a duration. `COALESCE(duration_ms, 0)`
    # reported p50/p95 = 0ms for every trace whose task span carried none,
    # which reads as "all tasks are instant" rather than "not measured".
    durations = sorted(r[0] for r in store.query(
        "SELECT duration_ms FROM spans"
        " WHERE kind = 'task' AND duration_ms IS NOT NULL"))
    sessions = store.one("SELECT COUNT(*) AS n FROM sessions")
    return {
        "traces": totals["traces"] or 0,
        "spans": totals["spans"] or 0,
        "errors": totals["errors"] or 0,
        "unclosed": totals["unclosed"] or 0,
        "sessions": sessions["n"] if sessions else 0,
        "tokens": {"input": totals["in_tok"], "output": totals["out_tok"],
                   "cache_read": totals["cache_tok"]},
        "task_duration_ms": {
            "p50": _pct(durations, 0.50),
            "p95": _pct(durations, 0.95),
        },
        "per_agent": [dict(r) for r in per_agent],
    }


def list_adapters(store: TraceStore, *,
                  index_ready: bool = True) -> dict[str, Any]:
    """Registry declarations + what the data actually shows. Both, side by
    side — the Integrations page's job is to make drift between the two
    visible, not to hide it.

    M4 additions: `source` (builtin / entry_point / manifest) answers "where
    did this come from", and `compatibility` answers "what test proves it".
    A claim without a test renders as `unverified` rather than being hidden.
    """
    from adapter_sdk import compatibility, discovery
    from core import coverage as coverage_mod

    # Coverage answers a question the registry cannot: "the adapter is
    # installed" and "the adapter is capturing" are different facts. A live
    # hook is loaded at PROCESS START, so an agent that was already running
    # when the adapter was installed keeps writing nothing at all.
    # Index-backed: the indexer already stores (session_id, adapter_id) for
    # every event, so this is one indexed SELECT. Reading the raw trace files
    # here meant re-parsing 1.1 GB inside a request, which timed out the
    # dashboard's own adapters page.
    #
    # Until the first index pass finishes, the honest answer is "not yet": the
    # sessions projection is written at the END of a pass, so mid-pass every
    # adapter whose file has not been read looks like it captures nothing.
    if index_ready:
        provider = coverage_mod.store_session_provider(store.path)
        cov = {c.adapter_id: c for c in coverage_mod.cached(traced_provider=provider)}
        coverage_note = None
    else:
        cov = {}
        coverage_note = ("the index is still building its first pass; coverage "
                         "will be judged once it finishes")

    _register_trace_time_key(store)
    observed = {}
    for row in store.query(
        "SELECT adapter_id, COUNT(*) AS spans, SUM(ended = 0 AND synthetic = 0) AS unclosed,"
        " MAX(trace_time_key(end_ts, start_ts)) AS last_key"
        " FROM spans GROUP BY adapter_id"
    ):
        activity = dict(row)
        last = activity.pop("last_key")
        activity["last_activity"] = last[_INSTANT_BYTES:].decode() if last is not None else None
        observed[row["adapter_id"]] = activity
    files = [
        dict(r) for r in store.query(
            "SELECT path, indexed_bytes, corrupt_lines, last_error, updated_at"
            " FROM ingest_files ORDER BY updated_at DESC LIMIT 50")
    ]
    adapters = []
    for entry in discovery.discover():
        compat = compatibility.for_adapter(entry.adapter_id)
        adapters.append({
            **entry.to_dict(),
            "observed": observed.get(entry.adapter_id),
            "coverage": cov[entry.adapter_id].to_dict()
            if entry.adapter_id in cov else None,
            "compatibility": ({"target": compat.target,
                               "status": compat.status,
                               "verified_by": compat.verified_by,
                               "notes": compat.notes} if compat else None),
        })
    return {
        "adapters": adapters,
        "ingest_files": files,
        "coverage_ready": index_ready,
        "coverage_note": coverage_note,
        "coverage_warnings": [c.warning() for c in cov.values() if c.warning()],
    }


def _load(raw: str | None) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _pct(sorted_vals: list[int], q: float) -> int | None:
    if not sorted_vals:
        return None
    idx = min(len(sorted_vals) - 1, int(q * len(sorted_vals)))
    return sorted_vals[idx]
