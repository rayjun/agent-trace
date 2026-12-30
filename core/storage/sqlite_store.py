"""SQLite materialized store — the queryable projection over the JSONL truth.

Two tiers, mirroring the architecture (docs/architecture.md):

* `events` — the raw canonical archive. Idempotent by `event_id`; each row
  points back at its source file+line so a shrunk/rotated file can be
  deleted selectively and the projections rebuilt.
* `spans` / `sessions` — PROJECTIONS. They are rebuilt from `events`
  (`rebuild_projections`) or maintained incrementally (`ingest` +
  `refresh_projections`). A projection bug is fixed by rebuilding, never by
  patching rows: JSONL is the only truth.

Design rules inherited from cli/trace_index.py:

* Append-only ingest: only bytes past a file's last offset are parsed. A
  file that shrank invalidates its events (they would re-materalize from
  stale bytes) and is re-ingested from zero.
* WAL + busy_timeout: the CLI, the indexer and the HTTP server may all have
  the DB open; a writer must not transiently block readers into errors.
* Token/model columns on `spans` are a projection (like trace_index's
  PROJECTED): extracted once at ingest so stats never parse JSON in SQL.

Stdlib only (sqlite3).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, cast

from core.schema.model import TERMINAL_STATUSES, now_iso, validate_event

DB_SCHEMA_VERSION = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- Explicit local verification survives trace rebuilds. Each run belongs to
-- one worktree and the code snapshot observed when its process started.
CREATE TABLE IF NOT EXISTS review_check_runs (
  id INTEGER PRIMARY KEY,
  root TEXT NOT NULL,
  name TEXT NOT NULL,
  argv TEXT NOT NULL,
  argv_digest TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  head TEXT,
  adapter_id TEXT,
  session_id TEXT,
  trace_id TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  exit_code INTEGER,
  state TEXT NOT NULL,
  output TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_check_root ON review_check_runs (root, name, id DESC);

-- User-authored task context outlives the terminal and trace index rebuilds.
CREATE TABLE IF NOT EXISTS worktree_tasks (
  root TEXT NOT NULL,
  checkout TEXT NOT NULL,
  goal TEXT NOT NULL,
  pane_id TEXT,
  terminal_id TEXT,
  agent TEXT,
  session_id TEXT,
  PRIMARY KEY (root, checkout)
);

CREATE TABLE IF NOT EXISTS worktree_task_events (
  id INTEGER PRIMARY KEY,
  root TEXT NOT NULL,
  checkout TEXT NOT NULL,
  kind TEXT NOT NULL,
  goal TEXT NOT NULL,
  detail TEXT NOT NULL,
  check_id INTEGER,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_events_checkout ON worktree_task_events (root, checkout, id DESC);

-- Durable redo queue: archive commits never leave an unrecorded projection gap.
CREATE TABLE IF NOT EXISTS projection_pending (
  event_id TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS ingest_files (
  path TEXT PRIMARY KEY,
  size INTEGER NOT NULL,
  mtime REAL NOT NULL,
  -- Identity of the file, so a REPLACEMENT is detected. Size alone only catches
  -- truncation: a file swapped for a different, LARGER one looked like an
  -- append, and the offset then landed in the middle of a record.
  inode INTEGER,
  indexed_bytes INTEGER NOT NULL,
  corrupt_lines INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY,
  type TEXT NOT NULL,
  ts TEXT NOT NULL,
  adapter_id TEXT NOT NULL,
  session_id TEXT,
  trace_id TEXT,
  span_id TEXT,
  payload TEXT NOT NULL,
  source_file TEXT,
  source_line INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_trace ON events(trace_id);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS spans (
  span_id TEXT NOT NULL,
  trace_id TEXT NOT NULL,
  session_id TEXT,
  parent_span_id TEXT,
  adapter_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  status TEXT NOT NULL,
  start_ts TEXT,
  end_ts TEXT,
  duration_ms INTEGER,
  model TEXT,
  input_tokens INTEGER,
  output_tokens INTEGER,
  cache_read_tokens INTEGER,
  input_json TEXT,
  output_json TEXT,
  error_json TEXT,
  attributes_json TEXT,
  privacy_json TEXT,
  source_json TEXT,
  resource_json TEXT,
  agent_version TEXT,
  synthetic INTEGER NOT NULL DEFAULT 0,
  ended INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (adapter_id, session_id, trace_id, span_id)
);
-- SQLite composite primary keys permit NULL duplicates. Keep a missing session
-- distinct from an empty session while enforcing uniqueness for both.
CREATE UNIQUE INDEX IF NOT EXISTS idx_spans_namespace ON spans(
  adapter_id, (session_id IS NULL), COALESCE(session_id, ''), trace_id, span_id);
CREATE INDEX IF NOT EXISTS idx_spans_span ON spans(span_id);
CREATE INDEX IF NOT EXISTS idx_spans_trace ON spans(trace_id, start_ts);
CREATE INDEX IF NOT EXISTS idx_spans_session ON spans(session_id);
CREATE INDEX IF NOT EXISTS idx_spans_parent ON spans(parent_span_id);
-- Root detection asks "which traces have children" on every projection
-- refresh (a timer-driven path). Covering the answer with
-- (parent_span_id, trace_id) makes it an index-only scan: reading trace_id
-- from the table instead dragged in each row's child bodies, 400ms of
-- payload pages per refresh on a 3GB index.
CREATE INDEX IF NOT EXISTS idx_spans_parent_trace ON spans(parent_span_id, trace_id);

-- The human turn each session is currently inside, per adapter. The converter
-- keys a task on (session, turn_id, episode) because adapters restart turn_id at
-- every user prompt; an INCREMENTAL ingest only sees a file's tail, so without
-- this row it would mint a different identity for the same records than a full
-- read would, and the same turn would appear twice.
-- Where a session was when the last pass stopped: the episode tracker's state,
-- so an incremental tail mints the same event ids a full read would. Without it
-- a turn that continues across two scans would appear twice.
CREATE TABLE IF NOT EXISTS session_episodes (
  session_id TEXT NOT NULL,
  adapter_id TEXT NOT NULL,
  episode_ts TEXT,
  block_turn TEXT,
  block_first_ts TEXT,
  open_spans TEXT,
  updated_at TEXT,
  PRIMARY KEY (session_id, adapter_id)
);

CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT NOT NULL,
  adapter_id TEXT NOT NULL,
  first_ts TEXT NOT NULL,
  last_ts TEXT NOT NULL,
  ended INTEGER NOT NULL DEFAULT 0,
  model TEXT,
  cwd TEXT,
  PRIMARY KEY (session_id, adapter_id)
);

-- M3: evaluation. Datasets hold inputs/expected/metadata ONLY — never a
-- wholesale copy of the source trace (proposal §7.1). Experiments pin the
-- dataset version + evaluator ids so a result is reproducible; runs link an
-- example to a recorded trace (playback scoring; real replay is M5).
CREATE TABLE IF NOT EXISTS datasets (
  dataset_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dataset_examples (
  example_id TEXT PRIMARY KEY,
  dataset_id TEXT NOT NULL,
  inputs TEXT NOT NULL,
  expected TEXT,
  metadata TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_examples_dataset ON dataset_examples(dataset_id);

CREATE TABLE IF NOT EXISTS experiments (
  experiment_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  dataset_id TEXT NOT NULL,
  dataset_version INTEGER NOT NULL,
  agent_config TEXT,
  evaluator_ids TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'created',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_runs (
  run_id TEXT PRIMARY KEY,
  experiment_id TEXT NOT NULL,
  example_id TEXT NOT NULL,
  trace_id TEXT,
  status TEXT NOT NULL,
  tokens_in INTEGER,
  tokens_out INTEGER,
  cache_read INTEGER,
  duration_ms INTEGER,
  cost_usd REAL,
  scores TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_experiment ON experiment_runs(experiment_id);
"""

_TS_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"

#: The spans table definition, kept separate so the key migration can rebuild
#: it without duplicating the DDL above.
_SPANS_TABLE = """
CREATE TABLE IF NOT EXISTS spans (
  span_id TEXT NOT NULL,
  trace_id TEXT NOT NULL,
  session_id TEXT,
  parent_span_id TEXT,
  adapter_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  status TEXT NOT NULL,
  start_ts TEXT,
  end_ts TEXT,
  duration_ms INTEGER,
  model TEXT,
  input_tokens INTEGER,
  output_tokens INTEGER,
  cache_read_tokens INTEGER,
  input_json TEXT,
  output_json TEXT,
  error_json TEXT,
  attributes_json TEXT,
  privacy_json TEXT,
  source_json TEXT,
  resource_json TEXT,
  agent_version TEXT,
  synthetic INTEGER NOT NULL DEFAULT 0,
  ended INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (adapter_id, session_id, trace_id, span_id)
);
-- SQLite composite primary keys permit NULL duplicates. Keep a missing session
-- distinct from an empty session while enforcing uniqueness for both.
CREATE UNIQUE INDEX IF NOT EXISTS idx_spans_namespace ON spans(
  adapter_id, (session_id IS NULL), COALESCE(session_id, ''), trace_id, span_id);
CREATE INDEX IF NOT EXISTS idx_spans_span ON spans(span_id);
CREATE INDEX IF NOT EXISTS idx_spans_trace_id ON spans(trace_id, start_ts);
CREATE INDEX IF NOT EXISTS idx_spans_session ON spans(session_id);
CREATE INDEX IF NOT EXISTS idx_spans_parent ON spans(parent_span_id);
-- Root detection asks "which traces have children" on every projection
-- refresh (a timer-driven path). Covering the answer with
-- (parent_span_id, trace_id) makes it an index-only scan: reading trace_id
-- from the table instead dragged in each row's child bodies, 400ms of
-- payload pages per refresh on a 3GB index.
CREATE INDEX IF NOT EXISTS idx_spans_parent_trace ON spans(parent_span_id, trace_id);
"""


def _spans_key_is_wrong(conn: sqlite3.Connection) -> bool:
    """Whether spans still use an identity without the adapter/session scope."""
    rows = conn.execute("PRAGMA table_info(spans)").fetchall()
    if not rows:
        return False
    pk_columns = [r[1] for r in sorted(rows, key=lambda r: r[5]) if r[5]]
    return pk_columns != ["adapter_id", "session_id", "trace_id", "span_id"]

#: Columns added after the first release. `CREATE TABLE IF NOT EXISTS` cannot
#: add them to an existing database, and a projection that silently lacks a
#: column would make get_trace() hand out spans with missing keys — so the
#: migration is explicit and additive.
_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("ingest_files", "inode INTEGER"),
    ("spans", "resource_json TEXT"),
    ("spans", "privacy_json TEXT"),
    ("spans", "source_json TEXT"),
    ("spans", "agent_version TEXT"),
    # session_episodes gained the rest of the tracker's state; an index built by
    # an earlier build of this schema has only episode_ts.
    ("session_episodes", "block_turn TEXT"),
    ("session_episodes", "block_first_ts TEXT"),
    ("session_episodes", "open_spans TEXT"),
)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, _TS_FMT)
    except (ValueError, TypeError):
        return None


def _duration_ms(start: str | None, end: str | None) -> int | None:
    a, b = _parse_ts(start), _parse_ts(end)
    if a is None or b is None:
        return None
    return max(0, (b - a) // timedelta(milliseconds=1))


class TraceStore:
    """One SQLite database of canonical events + projections.

    Thread-safe by connection-per-thread (the HTTP server is threaded; a
    shared sqlite3.Connection across threads is not safe by default).
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        #: Per-ingest counters. "Rejected" used to cover three very different
        #: things — an event already present (idempotent re-read, expected), an
        #: event whose id already carried a DIFFERENT payload (an adapter bug),
        #: and a contract violation (also a bug). Reporting 28 of them for a
        #: clean run over real data made a healthy ingest look broken.
        self.added = 0
        self.duplicates = 0
        self.duplicate_conflicts = 0
        self.invalid = 0
        self._init_schema()
        self.recover_projections()

    def _commit(self, conn: sqlite3.Connection) -> None:
        if not getattr(self._local, "transaction_depth", 0):
            conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Atomically publish file events, episode seed and complete-line cursor.

        Nested operations use savepoints so a failed file can roll back without
        discarding other files. Abrupt exit rolls back the outer transaction.
        """
        with self._write_lock:
            conn = self._conn()
            depth = getattr(self._local, "transaction_depth", 0)
            if not depth:
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute(f"SAVEPOINT trace_tx_{depth}")
            self._local.transaction_depth = depth + 1
            counters = (self.added, self.duplicates, self.duplicate_conflicts, self.invalid)
            try:
                yield
                if not depth:
                    conn.commit()
                else:
                    conn.execute(f"RELEASE SAVEPOINT trace_tx_{depth}")
            except BaseException:
                if not depth:
                    conn.rollback()
                else:
                    conn.execute(f"ROLLBACK TO SAVEPOINT trace_tx_{depth}")
                    conn.execute(f"RELEASE SAVEPOINT trace_tx_{depth}")
                (self.added, self.duplicates,
                 self.duplicate_conflicts, self.invalid) = counters
                raise
            finally:
                self._local.transaction_depth = depth

    def recover_projections(self) -> None:
        """Replay interrupted span writes, then finish the durable dirty refresh.

        Redo deletion and refresh-marker deletion are atomic with their effects;
        recovery can itself be interrupted and repeated.
        """
        if not self.one("SELECT 1 FROM projection_pending LIMIT 1") and not self.one(
                "SELECT 1 FROM meta WHERE key IN ('projections_dirty', 'namespace_rebuild')"):
            return  # Idle scans need neither a SQLite writer nor a refresh.
        with self.transaction():
            conn = self._conn()
            if conn.execute("SELECT 1 FROM meta WHERE key='namespace_rebuild'").fetchone():
                self.rebuild_projections()
                conn.execute("DELETE FROM meta WHERE key='namespace_rebuild'")
                return
            rows = conn.execute(
                "SELECT e.payload FROM projection_pending p CROSS JOIN events e"
                " ON e.event_id=p.event_id ORDER BY e.ts, e.rowid").fetchall()
            for row in rows:
                self._apply_to_spans(json.loads(row[0]))
            conn.execute("DELETE FROM projection_pending")
            if rows or conn.execute(
                    "SELECT 1 FROM meta WHERE key='projections_dirty'").fetchone():
                self.refresh_projections()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.path), timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("PRAGMA foreign_keys=ON")
            # Give deleted pages back automatically. This store DELETES in bulk —
            # `clear_archive` on every rebuild, `drop_files` when a trace file is
            # removed — and without auto-vacuum those pages stay in the file
            # forever: 4.24 GiB of a 9.18 GiB database was freelist after three
            # rebuilds. FULL (not INCREMENTAL) because INCREMENTAL still needs
            # someone to call `PRAGMA incremental_vacuum`, and nobody does.
            # The mode only takes effect on a database that has been vacuumed
            # once; compact() does that.
            conn.execute("PRAGMA auto_vacuum=FULL")
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = self._conn()
            # Create first (the script is all IF NOT EXISTS), THEN read what the
            # index says about itself: on a brand-new file the same read would
            # fail against a table that does not exist yet.
            conn.executescript(_SCHEMA)
            with self.transaction():
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'").fetchone()
                stored = int(row[0]) if row and str(row[0]).isdigit() else None
                migrated = self._migrate(conn)
                if migrated and conn.execute("SELECT 1 FROM events LIMIT 1").fetchone():
                    # Only projections change identity; archive/cursors stay intact.
                    # Recovery replays archived events atomically before serving reads.
                    conn.execute("INSERT OR REPLACE INTO meta VALUES ('namespace_rebuild','1')")
                if stored is not None and stored < DB_SCHEMA_VERSION:
                    # Do NOT stamp the new version over an older index. The stored
                    # events were minted by an identity scheme this build no longer
                    # produces, so an incremental pass would add second copies under
                    # the new ids next to the old ones — the index needs a rebuild.
                    # Overwriting the marker here (which happens as soon as any
                    # reader opens the file, including the dashboard) hid that fact
                    # from `doctor` before the user ever saw the warning.
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES('needs_rebuild', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"indexed by schema v{stored}; this build is "
                         f"v{DB_SCHEMA_VERSION}",))
                else:
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (str(DB_SCHEMA_VERSION),))
                    conn.execute("DELETE FROM meta WHERE key='needs_rebuild'")
                self._commit(conn)

    def compact(self, *, full: bool = True) -> tuple[int, int]:
        """Give freed pages back to the filesystem. Returns (before, after) bytes.

        `clear_archive` deletes every row of a multi-GB database and the rebuild
        re-inserts it, so the file keeps the old pages in its freelist. Measured
        here: 9.18 GiB on disk holding 4.94 GiB of data. A full VACUUM rewrites
        the file once (needs room to grow, takes a minute at this size); after
        that, `auto_vacuum=INCREMENTAL` reclaims page by page as rows go away.
        """
        def on_disk() -> int:
            # The main file is only part of it: with WAL enabled a fresh index
            # leaves everything in `-wal`, and reporting the main file alone said
            # "0 bytes reclaimed" for a database that was entirely in the log.
            total = 0
            for suffix in ("", "-wal", "-shm"):
                try:
                    total += Path(str(self.path) + suffix).stat().st_size
                except OSError:
                    continue
            return total

        # Checkpoint BEFORE measuring: with WAL, an index that just finished
        # lives mostly in `-wal`, and a "before" taken then compared against an
        # after-VACUUM total reported a NEGATIVE reclaim on a fresh database.
        try:
            with self._write_lock:
                self._conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        before = on_disk()
        with self._write_lock:
            conn = self._conn()
            try:
                if full:
                    # Turn on incremental auto-vacuum IN THE SAME SESSION as the
                    # rewrite: the mode only changes when a VACUUM follows the
                    # pragma, so setting it on connect (which we also do) is a
                    # no-op until this runs. Afterwards, deletions give pages back
                    # as they happen instead of waiting for the next rebuild.
                    conn.execute("PRAGMA auto_vacuum=FULL")
                    conn.execute("VACUUM")
                else:
                    conn.execute("PRAGMA incremental_vacuum")
                # VACUUM writes through the WAL, so the file has not shrunk until
                # the log is folded back in. Measuring before this reported the
                # rewritten database PLUS its unflushed log — 17.8 MiB becoming
                # "35.4", i.e. a negative reclaim on a database that only shrank.
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                return before, before
        return before, on_disk()

    def freelist_bytes(self) -> int:
        """Bytes the file holds but no row uses — the size a VACUUM would reclaim."""
        row = self.one("PRAGMA freelist_count")
        page = self.one("PRAGMA page_size")
        free = int(row[0]) if row else 0
        size = int(page[0]) if page else 0
        return free * size

    def mark_rebuilt(self) -> None:
        """A full rebuild just minted fresh ids: clear the rebuild marker."""
        with self._write_lock:
            conn = self._conn()
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(DB_SCHEMA_VERSION),))
            conn.execute("DELETE FROM meta WHERE key='needs_rebuild'")
            self._commit(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> bool:
        """Add missing columns and migrate span identities without losing rows.

        The caller holds a writer transaction. Nullable session IDs require an
        expression index as well as the composite primary key: NULL and empty
        session IDs are different namespaces, and neither may duplicate a span.
        """
        for table, column_def in _MIGRATIONS:
            column = column_def.split()[0]
            existing = {r[1] for r in conn.execute(
                f"PRAGMA table_info({table})").fetchall()}
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")
        if _spans_key_is_wrong(conn):
            conn.execute("ALTER TABLE spans RENAME TO spans_old_key")
            # The old table's indexes keep their names in sqlite_master even
            # though they now belong to the renamed table, so `CREATE INDEX IF
            # NOT EXISTS` inside _SPANS_TABLE would skip them and DROP TABLE
            # would take them with it — leaving span/session/parent lookups as
            # full scans. Drop them first.
            for index in ("idx_spans_trace", "idx_spans_span", "idx_spans_trace_id",
                          "idx_spans_session", "idx_spans_parent", "idx_spans_parent_trace",
                          "idx_spans_namespace"):
                conn.execute(f"DROP INDEX IF EXISTS {index}")
            for statement in _SPANS_TABLE.split(";"):
                if statement.strip():
                    conn.execute(statement)
            names = [
                "span_id", "trace_id", "session_id", "parent_span_id",
                "adapter_id", "kind", "name", "status", "start_ts", "end_ts",
                "duration_ms", "model", "input_tokens", "output_tokens",
                "cache_read_tokens", "input_json", "output_json", "error_json",
                "attributes_json", "privacy_json", "source_json",
                "resource_json", "agent_version", "synthetic", "ended",
            ]
            columns = ", ".join(names)
            # The inner list is DERIVED from the same names, with one change:
            # trace_id was nullable under the old schema and is NOT NULL in the
            # new one, so a null falls back to the span's own id (which is what
            # the ingest path does anyway). Two hand-written lists is how
            # `resource_json` ended up in the outer one only, making the
            # database unopenable — a column can no longer be added to one list
            # and missed in the other because there is only one list.
            inner = ", ".join(
                "COALESCE(trace_id, span_id) AS trace_id" if name == "trace_id"
                else name for name in names)
            conn.execute(
                f"INSERT OR REPLACE INTO spans ({columns})"
                f" SELECT {columns} FROM (SELECT {inner} FROM spans_old_key)")
            conn.execute("DROP TABLE spans_old_key")
            return True
        return False

    # ------------------------------------------------------------------
    # ingest
    # ------------------------------------------------------------------

    def ingest(self, event: dict[str, Any], source_file: str | None = None,
               source_line: int | None = None) -> bool:
        """Validate + archive one event, then update projections.

        False means rejected (contract violation) or duplicated — either way
        nothing changed. Rejection never raises: a corrupt line in a 10k-line
        file must not take the rest of the file down with it.
        """
        if validate_event(event):
            self.invalid += 1
            return False
        with self._write_lock:
            conn = self._conn()
            try:
                existing = conn.execute(
                    "SELECT payload FROM events WHERE event_id = ?",
                    (event["event_id"],)).fetchone()
                if existing is not None:
                    # Same id, DIFFERENT payload means the id is not an
                    # identity — a contract violation. Dropping it silently
                    # hid the problem from every surface; it is counted and
                    # reported instead.
                    if _identity(json.loads(existing["payload"])) != _identity(event):
                        self.duplicate_conflicts += 1
                    else:
                        self.duplicates += 1
                    return False
                cur = conn.execute(
                    "INSERT INTO events"
                    " (event_id, type, ts, adapter_id, session_id, trace_id,"
                    "  span_id, payload, source_file, source_line)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (event["event_id"], event["type"], event["ts"],
                     event["adapter_id"], event.get("session_id"),
                     event.get("trace_id"), event.get("span_id"),
                     json.dumps(event, ensure_ascii=False),
                     source_file, source_line))
                conn.execute("INSERT OR IGNORE INTO projection_pending VALUES (?)",
                             (event["event_id"],))
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('projections_dirty','1')")
                self._commit(conn)
            except sqlite3.Error:
                if not getattr(self._local, "transaction_depth", 0):
                    conn.rollback()
                raise
        if cur.rowcount == 0:
            self.duplicates += 1
            return False  # duplicate event_id: deduped, projections unchanged
        self.added += 1
        with self.transaction():
            self._apply_to_spans(event)
            self._conn().execute("DELETE FROM projection_pending WHERE event_id=?",
                                 (event["event_id"],))
        return True

    def _apply_to_spans(self, event: dict[str, Any]) -> None:
        etype = event["type"]
        if etype == "span_start":
            self._upsert_span(event, is_start=True)
        elif etype == "span_end":
            self._upsert_span(event, is_start=False)

    def _upsert_span(self, event: dict[str, Any], is_start: bool) -> None:
        """Merge one half of a span into its row.

        The row is the join of both halves; either may arrive first (a hook
        flushing late, a crash). End attributes overlay start attributes
        because in converted v1 data the facts (usage, duration) live on the
        end. Token/model columns are projected from the merged attributes.
        """
        span = event.get("span") or {}
        span_id = event["span_id"]
        trace_id = event.get("trace_id") or span_id
        ts = event["ts"]
        attrs = span.get("attributes") or {}
        usage = attrs.get("usage") or {}

        with self._write_lock:
            conn = self._conn()
            # INSERT-or-ignore FIRST, then merge if it was already there. The
            # old shape was SELECT-then-INSERT, and two writers — the indexer
            # thread in a running `agenttrace serve` and a one-shot
            # `agenttrace index --full` — could both find no row and both
            # insert, one of them dying on the UNIQUE constraint. SQLite
            # decides the conflict atomically in one statement, so no window
            # remains; the SELECT afterwards is only to read what the merge
            # needs, and the row is guaranteed to exist by then.
            cur = conn.execute(
                "INSERT OR IGNORE INTO spans"
                    " (span_id, trace_id, session_id, parent_span_id, adapter_id,"
                    "  kind, name, status, start_ts, end_ts, duration_ms, model,"
                    "  input_tokens, output_tokens, cache_read_tokens,"
                    "  input_json, output_json, error_json, attributes_json,"
                    "  privacy_json, source_json, resource_json,"
                    "  agent_version, synthetic, ended)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (span_id, trace_id,
                     event.get("session_id"), event.get("parent_span_id"),
                     event["adapter_id"], span.get("kind", "chain"),
                     span.get("name", "?"),
                     span.get("status") or ("running" if is_start else "ok"),
                     ts if is_start else None,
                     None if is_start else ts,
                     attrs.get("duration_ms"),
                     attrs.get("model"),
                     usage.get("input_tokens"),
                     usage.get("output_tokens"),
                     usage.get("cache_read_tokens"),
                     _dump_or_none(span.get("input")),
                     _dump_or_none(span.get("output")),
                     _dump_or_none(span.get("error")),
                     _dump_or_none(attrs) if attrs else None,
                     _dump_or_none(event.get("privacy")),
                     _dump_or_none(event.get("source")),
                     _dump_or_none(event.get("resource")),
                     event.get("agent_version"),
                     1 if attrs.get("synthetic") else 0,
                     0 if is_start else 1))
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT * FROM spans WHERE span_id = ? AND trace_id = ?"
                    " AND adapter_id = ? AND session_id IS ?",
                    (span_id, trace_id, event["adapter_id"], event.get("session_id"))).fetchone()
            else:
                row = None
            if row is not None:
                merged_attrs = _merge_json(row["attributes_json"], attrs)
                usage = merged_attrs.get("usage") or {}
                start_ts = row["start_ts"] or (ts if is_start else None)
                if is_start:
                    end_ts = row["end_ts"]
                elif row["end_ts"] is None or ts >= row["end_ts"]:
                    end_ts = ts
                else:
                    end_ts = row["end_ts"]        # stale duplicate end
                duration = merged_attrs.get("duration_ms")
                if duration is None:
                    duration = _duration_ms(start_ts, end_ts)
                # A late span_start must never downgrade a row that already
                # reached a terminal state back to 'running' — but a TERMINAL
                # incoming status must always win, or a synthetic task row
                # (which is stored ended=1 from the moment it is derived)
                # swallows the real span_end's error and the failure becomes
                # invisible.
                incoming = span.get("status")
                # A terminal status arriving with an EARLIER timestamp than the
                # end we already have is a stale duplicate (a re-emitted hook
                # event, a replayed archive): accepting it would leave
                # end_ts=10:00:05 with the error from 10:00:02, a row that is
                # internally inconsistent. Compare against end_ts, and take a
                # terminal status only when it is at least as recent.
                stale = (row["end_ts"] is not None and ts < row["end_ts"])
                if incoming in TERMINAL_STATUSES and not stale:
                    status = incoming
                elif row["status"] in TERMINAL_STATUSES:
                    status = row["status"]
                else:
                    status = incoming or row["status"]
                # Kind/name/synthetic are identity facts the FIRST writer may
                # not have known: a synthetic task row materialized by
                # refresh_projections must yield to a real span_start that
                # arrives later, or a genuine task error stays invisible
                # (overview excludes synthetic rows).
                incoming_synthetic = 1 if attrs.get("synthetic") else 0
                is_start_update = 1 if is_start else 0
                conn.execute(
                    "UPDATE spans SET"
                    " start_ts=?, end_ts=?, status=?, duration_ms=?, model=?,"
                    " input_tokens=?, output_tokens=?, cache_read_tokens=?,"
                    " kind=CASE WHEN ? THEN ? ELSE kind END,"
                    " name=CASE WHEN ? THEN ? ELSE name END,"
                    " synthetic=CASE WHEN ? THEN 0 ELSE synthetic END,"
                    " privacy_json=COALESCE(privacy_json, ?),"
                    " source_json=COALESCE(source_json, ?),"
                    " resource_json=COALESCE(resource_json, ?),"
                    " agent_version=COALESCE(agent_version, ?),"
                    " input_json=COALESCE(input_json, ?),"
                    " output_json=COALESCE(output_json, ?),"
                    " error_json=COALESCE(error_json, ?),"
                    " attributes_json=?, ended=MAX(ended, ?)"
                    " WHERE span_id=? AND trace_id=? AND adapter_id=? AND session_id IS ?",
                    (start_ts, end_ts, status, duration,
                     merged_attrs.get("model") or row["model"],
                     usage.get("input_tokens") if usage else row["input_tokens"],
                     usage.get("output_tokens") if usage else row["output_tokens"],
                     (usage.get("cache_read_tokens") if usage
                      else row["cache_read_tokens"]),
                     is_start_update, span.get("kind"),
                     is_start_update, span.get("name"),
                     # a real (non-synthetic) start clears the synthetic flag
                     (is_start and not incoming_synthetic),
                     _dump_or_none(event.get("privacy")),
                     _dump_or_none(event.get("source")),
                     _dump_or_none(event.get("resource")),
                     event.get("agent_version"),
                     _dump_or_none(span.get("input")),
                     _dump_or_none(span.get("output")),
                     _dump_or_none(span.get("error")),
                     json.dumps(merged_attrs, ensure_ascii=False),
                     0 if is_start else 1,
                     span_id, trace_id, event["adapter_id"], event.get("session_id")))
            self._commit(conn)

    # ------------------------------------------------------------------
    # projections
    # ------------------------------------------------------------------

    def refresh_projections(self) -> None:
        """Derive synthetic task spans + session rows from current data.

        Run after each ingest pass. Synthetic tasks are how a v1 turn (which
        no adapter ever delimited explicitly) gets a trace root: children
        converted from v1 point at parent_span_id == trace_id, so any trace
        with such children gets a task row bounding them. Bounds and status
        are RECOMPUTED each pass — an incremental ingest that appends to a
        turn widens its task instead of freezing it at first sight.
        """
        with self.transaction():
            conn = self._conn()
            # Roots are traces that HAVE children (v1-converted turns) OR
            # traces that carry only discrete events. The second case matters:
            # a turn whose only records are user_prompt/assistant_message has
            # events but no span, and without a task row those events are
            # unreachable from list_traces/get_trace — the data exists in the
            # archive and no surface can show it.
            roots = conn.execute(
                "SELECT adapter_id, session_id, trace_id FROM spans"
                " WHERE parent_span_id = trace_id"
                " UNION SELECT adapter_id, session_id, trace_id FROM events"
                " WHERE type = 'event' AND trace_id IS NOT NULL"
                " UNION SELECT adapter_id, session_id, trace_id FROM spans"
                " WHERE synthetic = 1 AND span_id = trace_id"
                " ORDER BY adapter_id, session_id, trace_id").fetchall()
            for adapter, session, trace_id in roots:
                context = (trace_id, adapter, session)
                existing = conn.execute(
                    "SELECT synthetic FROM spans WHERE span_id = trace_id"
                    " AND trace_id = ? AND adapter_id = ? AND session_id IS ?",
                    context).fetchone()
                if existing is not None and not existing["synthetic"]:
                    continue  # a native task span outranks the synthetic one
                children = conn.execute(
                    "SELECT MIN(COALESCE(start_ts, end_ts)) AS first_ts,"
                    "       MAX(COALESCE(end_ts, start_ts)) AS last_ts,"
                    "       SUM(status IN ('error','interrupted','cancelled')"
                    "           AND synthetic = 0) AS bad,"
                    "       SUM(ended = 0) AS open_children,"
                    "       MIN(COALESCE(model, '')) AS model"
                    " FROM spans WHERE trace_id = ? AND adapter_id = ?"
                    " AND session_id IS ? AND span_id != trace_id",
                    context).fetchone()
                event_bounds = conn.execute(
                    "SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts"
                    " FROM events WHERE trace_id = ? AND adapter_id = ?"
                    " AND session_id IS ?", context).fetchone()
                first_ts = children["first_ts"] or event_bounds["first_ts"]
                last_ts = children["last_ts"] or event_bounds["last_ts"]
                if first_ts is None:
                    continue
                bad = children["bad"] or 0
                open_children = children["open_children"] or 0
                status = ("error" if bad else
                          "interrupted" if open_children else "ok")
                attrs: dict[str, Any] = {"synthetic": True}
                model = children["model"]
                if model:
                    attrs["model"] = model
                conn.execute(
                    "INSERT INTO spans"
                    " (span_id, trace_id, session_id, parent_span_id, adapter_id,"
                    "  kind, name, status, start_ts, end_ts, duration_ms,"
                    "  attributes_json, synthetic, ended)"
                    " VALUES (?,?,?,NULL,?, 'task', ?, ?, ?, ?, ?, ?, 1, 1)"
                    " ON CONFLICT DO UPDATE SET"
                    "   start_ts=excluded.start_ts, end_ts=excluded.end_ts,"
                    "   status=excluded.status,"
                    "   duration_ms=excluded.duration_ms,"
                    "   attributes_json=excluded.attributes_json",
                    (trace_id, trace_id, session, adapter,
                     "task" if not model else f"task ({model})",
                     status, first_ts, last_ts, _duration_ms(first_ts, last_ts),
                     json.dumps(attrs)))
            self._refresh_sessions(conn)
            conn.execute("DELETE FROM meta WHERE key='projections_dirty'")
            self._commit(conn)

    def _refresh_sessions(self, conn: sqlite3.Connection) -> None:
        """Sessions from events; `ended` when a session_end event exists.

        Two statements rather than one, because the session_end test has to read
        the payload (`json_extract`) and the bounds do not:

        * bounds aggregate only small columns, so a scan never touches the
          payload overflow pages — that alone was 7.6s of the 8.7s a refresh
          cost on a 19k-event database;
        * `ended` reads payloads, so it is restricted to `type = 'event'` rows,
          the only ones that can be a session_end. 4.2s -> 10ms.

        Wrapping the json_extract in a CASE was not enough: SQLite still read
        every payload page to evaluate the surrounding row.
        """
        conn.execute(
            "INSERT INTO sessions (session_id, adapter_id, first_ts, last_ts, ended)"
            " SELECT session_id, adapter_id, MIN(ts), MAX(ts), 0"
            " FROM events WHERE session_id IS NOT NULL"
            " GROUP BY session_id, adapter_id"
            " ON CONFLICT(session_id, adapter_id) DO UPDATE SET"
            "   first_ts=MIN(first_ts, excluded.first_ts),"
            "   last_ts=MAX(last_ts, excluded.last_ts)")
        # Recompute these values in the selected namespace. This also repairs
        # metadata previously inherited from another adapter's same-named session.
        conn.execute(
            "UPDATE sessions SET ended = EXISTS ("
            "  SELECT 1 FROM events e"
            "  WHERE e.type = 'event' AND e.session_id = sessions.session_id"
            "    AND e.adapter_id = sessions.adapter_id"
            "    AND json_extract(e.payload, '$.event.name') = 'session_end')")
        # model/cwd: first known per session, from llm/tool span projections
        conn.execute(
            "UPDATE sessions SET model = ("
            "   SELECT model FROM spans s"
            "   WHERE s.session_id = sessions.session_id AND s.model IS NOT NULL"
            "     AND s.adapter_id = sessions.adapter_id"
            "   LIMIT 1)")
        conn.execute(
            "UPDATE sessions SET cwd = ("
            "   SELECT json_extract(s.attributes_json, '$.cwd') FROM spans s"
            "   WHERE s.session_id = sessions.session_id"
            "     AND s.adapter_id = sessions.adapter_id"
            "     AND json_extract(s.attributes_json, '$.cwd') IS NOT NULL"
            "   LIMIT 1)")

    def clear_archive(self) -> None:
        """Drop the archived events and every projection; keep USER data.

        Datasets, experiments and their runs are the user's own work, not
        derived from the traces, so a re-ingest must not touch them. Everything
        else here is reproducible from the JSONL files, which is the whole point
        of the archive being the truth: it can be thrown away.
        """
        with self._write_lock:
            conn = self._conn()
            for table in ("events", "spans", "sessions", "ingest_files",
                          "session_episodes", "projection_pending"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM meta WHERE key IN"
                         " ('projections_dirty','source_replay','scan_incomplete')")
            self._commit(conn)

    def rebuild_projections(self) -> None:
        """Drop and replay every projection from the events archive.

        The recovery path for any projection inconsistency: JSONL is truth,
        SQLite is derived. Replay in ts order so span upserts see starts
        before ends where the source had them so.
        """
        with self.transaction():
            conn = self._conn()
            conn.execute("DELETE FROM spans")
            conn.execute("DELETE FROM sessions")
            # Stream archived payloads: an upgrade can replay a multi-GB index.
            # Only the projection tables change while this cursor is active.
            for (payload,) in conn.execute("SELECT payload FROM events ORDER BY ts, rowid"):
                event = json.loads(payload)
                if event["type"] in ("span_start", "span_end"):
                    self._upsert_span(event, is_start=event["type"] == "span_start")
            conn.execute("DELETE FROM projection_pending")
            self.refresh_projections()

    # ------------------------------------------------------------------
    # ingest file bookkeeping
    # ------------------------------------------------------------------

    def file_state(self, path: str) -> sqlite3.Row | None:
        return cast(sqlite3.Row | None, self._conn().execute(
            "SELECT * FROM ingest_files WHERE path = ?", (path,)).fetchone())

    def note_file(self, path: str, size: int, mtime: float, indexed_bytes: int,
                  corrupt_lines: int = 0, last_error: str | None = None,
                  inode: int | None = None) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute(
                "INSERT INTO ingest_files"
                " (path, size, mtime, inode, indexed_bytes, corrupt_lines,"
                "  last_error, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(path) DO UPDATE SET"
                "   size=excluded.size, mtime=excluded.mtime,"
                "   inode=excluded.inode,"
                "   indexed_bytes=excluded.indexed_bytes,"
                "   corrupt_lines=excluded.corrupt_lines,"
                "   last_error=excluded.last_error, updated_at=excluded.updated_at",
                (path, size, mtime, inode, indexed_bytes, corrupt_lines,
                 last_error, now_iso()))
            self._commit(conn)

    def session_seeds(self) -> dict[tuple[str, str], Any]:
        """Episode-tracker state per (adapter, session), for EpisodeTracker."""
        out: dict[tuple[str, str], Any] = {}
        for row in self.query(
                "SELECT adapter_id, session_id, episode_ts, block_turn,"
                "       block_first_ts, open_spans FROM session_episodes"):
            key = (row[0], row[1])
            # "" means "no episode known yet". The column predates the nullable
            # design and carries NOT NULL in tables created by an earlier build;
            # an empty string keeps that constraint without inventing a timestamp.
            episode = row[2] or None
            out[key] = (episode, row[3], row[4],
                        tuple(json.loads(row[5] or "[]")))
        return out

    def session_episodes(self) -> dict[tuple[str, str], tuple[str, str | None]]:
        """(episode start, block turn) per (adapter, session) — for diagnostics."""
        return {(r[0], r[1]): (r[2], r[3]) for r in self.query(
            "SELECT adapter_id, session_id, episode_ts, block_turn"
            " FROM session_episodes")}

    def note_session_seed(self, adapter: str, session: str,
                          episode_ts: str | None, block_turn: str | None = None,
                          block_first_ts: str | None = None,
                          open_keys: tuple[str, ...] = ()) -> None:
        """Persist one session's tracker state. Called once per file, not per record."""
        with self._write_lock:
            conn = self._conn()
            conn.execute(
                "INSERT INTO session_episodes"
                " (adapter_id, session_id, episode_ts, block_turn,"
                "  block_first_ts, open_spans, updated_at)"
                " VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(adapter_id, session_id) DO UPDATE SET"
                "   episode_ts=excluded.episode_ts,"
                "   block_turn=excluded.block_turn,"
                "   block_first_ts=excluded.block_first_ts,"
                "   open_spans=excluded.open_spans,"
                "   updated_at=excluded.updated_at",
                (adapter, session, episode_ts or "", block_turn, block_first_ts,
                 json.dumps(list(open_keys)), now_iso()))
            self._commit(conn)

    def indexed_files(self) -> list[str]:
        """Every source file the projection currently claims to have read."""
        return [r[0] for r in self.query(
            "SELECT path FROM ingest_files ORDER BY path")]

    def replay_required(self) -> bool:
        return self.one("SELECT 1 FROM meta WHERE key='source_replay'") is not None

    def scan_was_incomplete(self) -> bool:
        return self.one("SELECT 1 FROM meta WHERE key='scan_incomplete'") is not None

    def mark_scan_incomplete(self) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('scan_incomplete','1')")
            self._commit(conn)

    def prepare_replay(self, paths: list[str]) -> None:
        """Reset a complete source set for atomic, ordered identity replay.

        Removing an earlier boundary can change identities in surviving files.
        Keeping old rows and merely deduping a replay preserves obsolete ids.
        Missing indexed sources MUST defer the entire reset: their archive and
        cursor cannot be reconstructed from the reachable subset's end seeds.
        The caller holds the writer transaction and rolls back on read failure.
        """
        missing = set(self.indexed_files()) - set(paths)
        if missing:
            raise OSError("source replay deferred; unavailable sources: " + ", ".join(sorted(missing)))
        conn = self._conn()
        # Recreate cursors as full-file ingests, including source line numbers.
        conn.execute("DELETE FROM ingest_files")
        conn.execute("DELETE FROM session_episodes")
        conn.executemany("DELETE FROM events WHERE source_file=?", ((p,) for p in paths))
        self.rebuild_projections()

    def finish_replay(self) -> None:
        self._conn().execute("DELETE FROM meta WHERE key IN ('source_replay','scan_incomplete')")

    def rekey_file(self, old: str, new: str) -> None:
        """Move a file's rows onto the canonical spelling of its path.

        Index keys used to be whatever the caller spelled, so a database built
        through a symlinked dir holds `~/.pi/...` while a scan resolves to
        `/Users/.../...`. Left alone, that one file is re-read in full on every
        start and reported as permanently "behind". Merging (not duplicating)
        keeps one row per file.
        """
        with self._write_lock:
            conn = self._conn()
            if conn.execute("SELECT 1 FROM ingest_files WHERE path = ?",
                            (new,)).fetchone() is None:
                conn.execute("UPDATE ingest_files SET path = ? WHERE path = ?",
                             (new, old))
            else:
                # Both spellings are indexed; the canonical row wins and the
                # old one goes, so the file stops being counted twice.
                conn.execute("DELETE FROM ingest_files WHERE path = ?", (old,))
            conn.execute("UPDATE events SET source_file = ? WHERE source_file = ?",
                         (new, old))
            self._commit(conn)

    def drop_files(self, paths: list[str]) -> int:
        """Forget source files that no longer exist, and their rows with them.

        Same shape as invalidate_file but batched, so deleting N files costs one
        projection rebuild instead of N. Request an ordered source replay to
        recover records deduped into a removed file; preserve surviving cursors
        and seeds until that complete replay can commit.
        """
        if not paths:
            return 0
        # Resolve like every other path key: a caller that passes `/var/...`
        # while the rows are keyed `/private/var/...` deletes nothing and says
        # nothing, which is how a deleted trace file kept its rows forever.
        from core.storage.discovery import resolved_path
        paths = [resolved_path(p) for p in paths]
        dropped = 0
        with self.transaction():
            conn = self._conn()
            for path in paths:
                cur = conn.execute("DELETE FROM events WHERE source_file = ?", (path,))
                dropped += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                conn.execute("DELETE FROM ingest_files WHERE path = ?", (path,))
            # Preserve surviving cursors/seeds until a complete replay can
            # replace them atomically (some sources may be detached).
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('source_replay','1')")
            self._commit(conn)
            self.rebuild_projections()
        return dropped

    def invalidate_file(self, path: str) -> None:
        """A file shrank (rotation/truncation): drop what came from it.

        Offsets into stale bytes would re-ingest the WRONG records, so the
        rows attributed to this file must go. But `events.source_file` records
        only the file we FIRST read an event from: an event that was deduped
        across two files disappears from the archive even though the other
        file still holds it, and nothing would ever re-read it because that
        file's offset is already past it. Request ordered replay of every
        surviving source. The reset is deferred until the full source set can
        be read, so an unmounted source keeps its archive/cursor and healthy
        tails can still advance with the committed (provisional) episode seeds.
        """
        with self.transaction():
            conn = self._conn()
            conn.execute("DELETE FROM events WHERE source_file = ?", (path,))
            conn.execute("DELETE FROM ingest_files WHERE path = ?", (path,))
            # Preserve surviving cursors/seeds until a complete replay can
            # replace them atomically (some sources may be detached).
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('source_replay','1')")
            self._commit(conn)
            self.rebuild_projections()

    # ------------------------------------------------------------------
    # queries used by the HTTP layer (rows out; shaping lives in core/query)
    # ------------------------------------------------------------------

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self._conn().execute(sql, params).fetchall())

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return cast(sqlite3.Row | None,
                    self._conn().execute(sql, params).fetchone())

    def iter_events(self, trace_id: str) -> Iterator[dict[str, Any]]:
        rows = self.query(
            "SELECT payload FROM events WHERE trace_id = ? ORDER BY ts, rowid",
            (trace_id,))
        for (payload,) in rows:
            yield json.loads(payload)

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


def _dump_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


#: The fields that make an event THAT event. This is what "the same event_id
#: carried a different payload" must be judged on.
_IDENTITY_FIELDS = ("event_id", "type", "trace_id", "span_id", "ts")


def _identity(event: dict[str, Any]) -> tuple[Any, ...]:
    """The identity of a canonical event.

    A full-payload comparison was too strict: a round trip through OTLP
    legitimately normalises payloads (null keys cannot be represented at all;
    a span's two halves must agree on one name/kind, which the model itself
    requires; per-half attributes arrive as one merged set). Those are
    normalisations of the SAME event, and refusing the second write is the
    correct handling either way — but calling them an "event_id conflict"
    buried the one thing this counter exists to catch: an id reused for an
    event that is not the same event.
    """
    return tuple(event.get(field) for field in _IDENTITY_FIELDS)


def _merge_json(existing: str | None, overlay: dict[str, Any]) -> dict[str, Any]:
    base: dict[str, Any] = {}
    if existing:
        try:
            parsed = json.loads(existing)
            if isinstance(parsed, dict):
                base = parsed
        except json.JSONDecodeError:
            pass
    base.update(overlay or {})
    return base
