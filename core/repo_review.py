"""Repository review and explicitly recorded local verification."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import signal
import sqlite3
import subprocess
from typing import Any, BinaryIO, Iterator

from core import query
from core.review import _informational, _snapshot, session_history
from core.review_git import GitReviewError, Worktree, checkout_identity, file_diff, worktree, worktree_status
from core.review_tasks import checkout_key, task_activity, worktree_task
from core.schema.model import now_iso
from core.storage.sqlite_store import TraceStore
from core.workspace import _common

CONFIG = ".agenttrace-review.json"
CHECK_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}\Z")
OUTPUT_LIMIT = 8_000
LABEL = {
    "passed": "Required checks passed on this snapshot",
    "failed": "A current check failed",
    "missing": "Required checks are missing",
    "stale": "Check evidence is out of date",
    "unknown": "Check result is unknown",
    "running": "A check is running",
    "unverified": "Choose which checks this change requires",
}


def _check_name(name: str) -> str:
    if not CHECK_NAME.fullmatch(name):
        raise ValueError("Check names must use letters, digits, dots, underscores or hyphens")
    return name


def _configuration(root: Path) -> dict[str, list[str]]:
    path = root / CONFIG
    try:
        with path.open("rb") as stream:
            body = stream.read(32_001)
    except FileNotFoundError:
        return {}
    if len(body) > 32_000:
        raise ValueError(f"{CONFIG} exceeds 32 KB")
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise ValueError(f"{CONFIG} must contain valid JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("checks"), dict):
        raise ValueError(f'{CONFIG} requires a "checks" object')
    checks = {}
    for key, args in data["checks"].items():
        if not _valid_argv(args):
            raise ValueError(f"Check {key!r} requires a non-empty array of command arguments")
        checks[_check_name(key)] = args
    return checks


def _valid_argv(args: Any) -> bool:
    return isinstance(args, list) and bool(args) and all(isinstance(arg, str) and arg and "\0" not in arg for arg in args)


def _argv_digest(argv: list[str]) -> str:
    return sha256(json.dumps(argv, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


class CheckAlreadyRunning(ValueError):
    """Another recorder owns this check."""


@dataclass(frozen=True)
class CheckExpectation:
    checkout: str
    fingerprint: str
    argv_digest: str


def _check_lock_path(store: TraceStore, root: Path, name: str) -> Path:
    db = store.path.resolve()
    if db.parent.is_relative_to(root):
        # Keep lock files with platform data for custom in-tree indexes.
        directory = _common.platform_dir() / "review-locks"
    else:
        directory = db.parent / "review-locks"
    key = sha256(b"\0".join((os.fsencode(db), os.fsencode(root), name.encode()))).hexdigest()
    return directory / key


@contextmanager
def _check_lease(path: Path, *, create: bool) -> Iterator[int | None]:
    fcntl = _common.fcntl
    if fcntl is None:
        yield None
        return
    try:
        stream = path.open("ab" if create else "rb")
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    with stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CheckAlreadyRunning("This check is already running in this worktree") from exc
        # Closing this copy preserves the lock if the check command still owns
        # its inherited descriptor after the recorder is killed.
        yield stream.fileno()


@contextmanager
def _check_slot(path: Path, *, timeout: float = 0, create_lease: bool = False) -> Iterator[int | None]:
    # The lock uses a separate file. Its open transaction cannot block trace
    # indexing or review queries against the archive.
    try:
        conn = sqlite3.connect(path, timeout=timeout)
    except sqlite3.Error as exc:
        raise GitReviewError("Could not open the review check lock") from exc
    with closing(conn):
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorname", "").startswith("SQLITE_BUSY") or str(exc) == "database is locked":
                raise CheckAlreadyRunning("This check is already running in this worktree") from exc
            raise GitReviewError("Could not acquire the review check lock") from exc
        with _check_lease(path.with_suffix(".lease"), create=create_lease) as lease:
            yield lease


def _check_is_running(store: TraceStore, root: Path, name: str) -> bool:
    path = _check_lock_path(store, root, name)
    if path.is_file():
        try:
            with _check_slot(path):
                return False
        except CheckAlreadyRunning:
            return True
        except (GitReviewError, OSError):
            pass
    return False


def _related_sessions(store: TraceStore, root: Path, *, agent: str | None,
                      limit: int = 12) -> list[dict[str, Any]]:
    prefix = str(root).rstrip(os.sep) + os.sep
    query._register_instant_us(store)
    return [dict(row) for row in store.query(
        "SELECT adapter_id, session_id, cwd, last_ts FROM sessions"
        " WHERE (cwd=? OR substr(cwd,1,?)=?) AND (? IS NULL OR adapter_id=?)"
        " ORDER BY trace_instant_us(last_ts) DESC, adapter_id, session_id LIMIT ?",
        (str(root), len(prefix), prefix, agent, agent, limit),
    )]


class WorktreeSessionUnavailable(ValueError):
    """The requested session is missing or belongs to another worktree."""


def _session(store: TraceStore, root: Path, sid: str, agent: str | None) -> dict[str, Any]:
    adapter = query._session_agent(store, sid, agent)
    row = store.one("SELECT adapter_id, session_id, cwd, last_ts FROM sessions WHERE adapter_id=? AND session_id=?",
                    (adapter, sid))
    if row is None or not row["cwd"] or not Path(row["cwd"]).resolve().is_relative_to(root):
        raise WorktreeSessionUnavailable("Choose an indexed session from this worktree")
    return dict(row)


def _evidence(store: TraceStore, tree: Worktree, expected: dict[str, list[str]],
              require: list[str]) -> tuple[list[dict[str, Any]], str]:
    rows = store.query(
        """SELECT r.* FROM review_check_runs r
           JOIN (SELECT name, MAX(id) AS id FROM review_check_runs WHERE root=? GROUP BY name) latest
             ON r.id=latest.id ORDER BY r.name""",
        (str(tree.root),),
    )
    by_name = {row["name"]: dict(row) for row in rows}
    checks = []
    names = dict.fromkeys([*expected, *(_check_name(name) for name in require)])
    for name in list(names) + [name for name in by_name if name not in names]:
        evidence = by_name.get(name)
        required = name in names
        argv = expected.get(name)
        configured_digest = _argv_digest(argv) if argv is not None else None
        if evidence is None:
            checks.append({"name": name, "state": "missing", "required": required,
                           "configured": argv is not None, "argv": _public_argv(argv) if argv else None,
                           "configured_argv_digest": configured_digest, "id": None})
            continue
        state = evidence["state"]
        if tree.fingerprint is None:
            state = "unknown"
        elif evidence["fingerprint"] != tree.fingerprint or (
            configured_digest is not None and configured_digest != evidence["argv_digest"]
        ):
            state = "stale"
        elif state == "running" and not _check_is_running(store, tree.root, name):
            state = "unknown"
            evidence["output"] = "The check ended before a result was recorded. Run it again to verify this snapshot."
        checks.append({
            **evidence, "argv": json.loads(evidence["argv"]), "required": required,
            "configured": argv is not None, "configured_argv_digest": configured_digest,
            "recorded_state": evidence["state"], "state": state,
        })
    required_states = {check["state"] for check in checks if check["required"]}
    if "failed" in required_states or any(check["state"] == "failed" for check in checks):
        state = "failed"
    elif tree.fingerprint is None:
        state = "unknown"
    elif not names:
        state = "unverified"
    else:
        state = next((s for s in ("missing", "stale", "running", "unknown") if s in required_states), "passed")
    return checks, state


def _public_argv(argv: list[str]) -> list[str]:
    if not _common.capture_content():
        return [Path(argv[0]).name]
    return [_common.redact_string(arg) for arg in argv]


def repository_review(store: TraceStore, root: Path, *, required: list[str] | None = None,
                      session: str | None = None, agent: str | None = None,
                      from_turn: str | None = None, auto_select_session: bool = True,
                      allow_missing_session: bool = False, include_task: bool = False,
                      include_history: bool = True) -> dict[str, Any]:
    policy_error = None
    try:
        expected = _configuration(root)
    except (OSError, ValueError) as exc:
        expected = {}
        policy_error = str(exc)
    tree = worktree(root)
    if policy_error is None:
        try:
            if expected != _configuration(root):
                policy_error = "Check configuration changed during the snapshot; refresh the review"
        except (OSError, ValueError) as exc:
            policy_error = str(exc)
    if from_turn is not None and session is None:
        raise ValueError("Choose a session before selecting its starting turn")
    with _snapshot(store):
        checks, state = _evidence(store, tree, expected, required or [])
        checkout = checkout_key(tree.branch, tree.head)
        task = worktree_task(store, tree.root, checkout) if include_task else None
        activity = task_activity(store, tree.root, checkout) if include_task else None
        sessions: list[dict[str, Any]] = []
        selected = None
        if include_history:
            if task and session is None and task["session_id"]:
                session, agent = task["session_id"], task["agent"]
            sessions = _related_sessions(store, tree.root, agent=agent if session is None else None)
            selected = sessions[0] if session is None and auto_select_session and sessions else None
            if session is not None:
                try:
                    selected = _session(store, tree.root, session, agent)
                except WorktreeSessionUnavailable:
                    if not allow_missing_session:
                        raise
        history = session_history(store, selected["session_id"], agent=selected["adapter_id"],
                                  from_turn=from_turn) if selected else {"turns": [], "total": 0, "limited": False}
    if policy_error and state != "failed":
        state = "unknown"
    review = {"kind": "repository", **asdict(tree), "root": str(tree.root), "state": state,
              "label": LABEL[state], "checks": checks, "sessions": sessions, "selected": selected,
              "history": history, "session_selected": session is not None and selected is not None,
              "policy_error": policy_error}
    if include_task:
        review.update(task=task, checkout=checkout, activity=activity)
    return review


def _process(argv: list[str], root: Path, output: bytearray, terminal: BinaryIO | None,
             lease: int | None) -> int:
    with subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=os.name == "posix",
                          pass_fds=(lease,) if lease is not None else ()) as proc:
        assert proc.stdout is not None
        try:
            while chunk := os.read(proc.stdout.fileno(), 4096):
                output.extend(chunk)
                if len(output) > OUTPUT_LIMIT:
                    del output[:-OUTPUT_LIMIT]
                if terminal is not None:
                    terminal.write(chunk)
                    terminal.flush()
            return proc.wait()
        except BaseException:
            if proc.poll() is None:
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
            raise


def record_check(store: TraceStore, root: Path, name: str, argv: list[str], *,
                 session: str | None = None, agent: str | None = None,
                 terminal: BinaryIO | None = None, expected: CheckExpectation | None = None) -> dict[str, Any]:
    _check_name(name)
    root = root.resolve()
    path = _check_lock_path(store, root, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _check_slot(path, timeout=.15, create_lease=True) as lease:
        return _record_check(store, root, name, argv, session=session, agent=agent, terminal=terminal,
                             expected=expected, lease=lease)


def _record_check(store: TraceStore, root: Path, name: str, argv: list[str], *,
                  session: str | None, agent: str | None, terminal: BinaryIO | None,
                  expected: CheckExpectation | None, lease: int | None) -> dict[str, Any]:
    configured = _configuration(root).get(name)
    argv = argv or configured or []
    if not _valid_argv(argv):
        raise ValueError(f"Supply a command after -- or define {name!r} in {CONFIG}")
    if configured and argv != configured:
        raise ValueError(f"Use the configured command for {name!r} or choose another check name")
    if _informational(argv[1:]):
        raise ValueError("Choose a command that actually runs the check")
    # Explicit checks use argv so the process exit observed here belongs to the
    # requested runner. Shell cookbooks can be a tracked script with its own
    # deliberate exit contract. Reject inline shell programs.
    exe = Path(argv[0]).name
    if exe in {"sh", "bash", "zsh", "fish", "ksh", "dash"} and any(
        arg.startswith("-") and "c" in arg for arg in argv[1:]
    ):
        raise ValueError("Use a script file or a direct command instead of an inline shell program")

    argv_digest = _argv_digest(argv)
    tree = worktree(root)
    if expected:
        if checkout_key(tree.branch, tree.head) != expected.checkout or tree.fingerprint != expected.fingerprint:
            raise ValueError("The worktree changed since this review. Refresh before running the check.")
        if not configured or argv_digest != expected.argv_digest:
            raise ValueError("The configured check changed. Refresh before running it.")
    if not tree.fingerprint:
        raise GitReviewError(tree.unavailable or "The worktree snapshot is unavailable")
    source = _session(store, root, session, agent) if session is not None else None
    trace_id = None
    if source:
        history = session_history(store, source["session_id"], agent=source["adapter_id"], limit=1)
        if history["turns"]:
            trace_id = history["turns"][0]["trace_id"]
    output = bytearray()
    record_argv = _public_argv(argv)
    if expected and checkout_key(*checkout_identity(root)) != expected.checkout:
        raise ValueError("The checkout changed. Refresh before running the check.")
    conn = store._conn()
    with store.transaction():
        run_id = conn.execute(
            """INSERT INTO review_check_runs
               (root,name,argv,argv_digest,fingerprint,head,adapter_id,session_id,trace_id,started_at,state)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (str(root), name, json.dumps(record_argv), argv_digest, tree.fingerprint,
             tree.head, source["adapter_id"] if source else None, session, trace_id, now_iso(), "running"),
        ).lastrowid
    code = None
    state = "unknown"
    detail = None
    try:
        code = _process(argv, root, output, terminal, lease)
        after = worktree(root)
        if after.fingerprint != tree.fingerprint or (expected and checkout_key(after.branch, after.head) != expected.checkout):
            detail = after.unavailable or "Worktree changed while the check was running"
        else:
            state = "passed" if code == 0 else "failed"
    except OSError as exc:
        detail = str(exc)
    except KeyboardInterrupt:
        detail = "Check was interrupted"
    except GitReviewError as exc:
        detail = str(exc)
    finally:
        text = output.decode(errors="replace") if _common.capture_content() else ""
        excerpt = _common.redact_string((text + ("\n" + detail if detail else "")).strip()) or None
        with store.transaction():
            conn.execute("UPDATE review_check_runs SET state=?,exit_code=?,output=?,finished_at=? WHERE id=?",
                         (state, code, excerpt, now_iso(), run_id))
    return {"id": run_id, "state": state, "exit_code": code, "detail": detail}


def repository_diff(root: Path, path: str, *, allow_clean: bool = False) -> dict[str, str]:
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Choose a file inside the current worktree")
    status = worktree_status(root)
    item = next((item for item in status if item["path"] == path), None)
    if item is None:
        if allow_clean:
            return {}
        raise ValueError("This file no longer has changes in the worktree")
    return file_diff(root, path, untracked=item["index"] == item["worktree"] == "?")


def repository_markdown(review: dict[str, Any]) -> str:
    def quote(value: str) -> str:
        return "\n".join("    " + line for line in value.splitlines()) or "    —"

    lines = ["# Repository review", "", review["label"], "",
             quote(f"Repository {review['root']}\nHEAD {review['head'] or 'unborn'}\n"
                   f"Snapshot {review['fingerprint'] or 'unavailable'}")]
    if task := review.get("task"):
        lines.extend(["", "## Worktree task", "", quote(task["goal"])])
        if checkpoint := review["activity"]["checkpoint"]:
            lines.extend(["", quote("Checkpoint: " + checkpoint)])
    lines.extend(["", "## Changed files", "",
                  quote("\n".join(f"{f['index']}{f['worktree']} {f['path']}" for f in review["files"])),
                  "", "## Local checks", ""])
    if not review["staged_matches_worktree"]:
        lines.append("The working tree contains changes outside the Git index. Checks cover the working copy.")
    if review.get("policy_error"):
        lines.extend(["Check configuration could not be evaluated.", quote(review["policy_error"])])
    for check in review["checks"]:
        source = [str(check.get("id") or "—"), check.get("adapter_id"), check.get("session_id"), check.get("trace_id")]
        lines.extend([quote(f"{check['name']}  {check['state']}  · run / session / turn "
                            + " / ".join(s for s in source if s)),
                      quote(f"Snapshot {check.get('fingerprint') or '—'} · exit "
                            f"{check.get('exit_code')} · {check.get('finished_at') or 'unavailable'}"),
                      quote(shlex.join(check.get("argv") or [])), quote(check.get("output") or ""), ""])
    history = review["history"]
    if history["turns"]:
        selected = review["selected"]
        lines.extend(["## Session evidence", "",
                      quote(f"{selected['adapter_id']} / {selected['session_id']}"),
                      "Recorded trace checks have no code snapshot binding.", ""])
        for turn in reversed(history["turns"]):
            lines.extend([quote(f"Turn {turn['trace_id']}\n{turn['task'] or 'Task unavailable'}"),
                          quote("Agent reported: " + (turn["conclusion"] or "No conclusion recorded")), ""])
            for check in turn["checks"]:
                lines.append(quote(f"{check['state']} · {check['command']} · span {check['span_id']}"))
        if history["limited"]:
            lines.extend(["", f"Showing {len(history['turns'])} of {history['total']} turns."])
    return "\n".join(lines).strip() + "\n"
