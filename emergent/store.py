from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import EmergentConfig
from .evidence import material_fingerprint, select_context, valuable_change, workpaper_savings
from .models import LoopResult, Usage
from .reactions import Reaction, apply_loop_reaction, matching_waiters, submission_reaction

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS interactions (
    id TEXT PRIMARY KEY,
    goal TEXT NOT NULL,
    constraints_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL,
    total_budget INTEGER NOT NULL,
    spent INTEGER NOT NULL DEFAULT 0,
    births INTEGER NOT NULL DEFAULT 0,
    final_result_id TEXT,
    memory_cursor INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    ended_at REAL,
    end_reason TEXT
);
CREATE TABLE IF NOT EXISTS loops (
    id TEXT PRIMARY KEY,
    interaction_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    status TEXT NOT NULL,
    mode TEXT NOT NULL,
    solo_cost INTEGER NOT NULL DEFAULT 0,
    spent INTEGER NOT NULL DEFAULT 0,
    activation_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    session_id TEXT,
    start_kind TEXT NOT NULL,
    start_result_id TEXT,
    local_summary TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    stopped_at REAL,
    end_reason TEXT,
    UNIQUE(interaction_id, ordinal)
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    interaction_id TEXT NOT NULL,
    loop_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    cost INTEGER NOT NULL DEFAULT 0,
    usage_json TEXT NOT NULL DEFAULT '{}',
    budget_limit INTEGER NOT NULL,
    session_id TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_run_per_loop
    ON runs(loop_id) WHERE status = 'running';
CREATE TABLE IF NOT EXISTS results (
    id TEXT PRIMARY KEY,
    interaction_id TEXT NOT NULL,
    loop_id TEXT,
    run_id TEXT,
    version INTEGER NOT NULL,
    line_id TEXT NOT NULL,
    depth INTEGER NOT NULL DEFAULT 1,
    content TEXT NOT NULL,
    summary TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    conditions_json TEXT NOT NULL,
    references_json TEXT NOT NULL,
    dedupe_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    resume_consumed INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS results_interaction ON results(interaction_id, created_at);
CREATE INDEX IF NOT EXISTS results_dedupe ON results(interaction_id, dedupe_hash);
CREATE TABLE IF NOT EXISTS result_references (
    result_id TEXT NOT NULL,
    cited_result_id TEXT NOT NULL,
    PRIMARY KEY(result_id, cited_result_id)
);
CREATE TABLE IF NOT EXISTS adoptions (
    id TEXT PRIMARY KEY,
    interaction_id TEXT NOT NULL,
    adopter_loop_id TEXT NOT NULL,
    source_loop_id TEXT,
    source_result_id TEXT NOT NULL,
    new_result_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(adopter_loop_id, source_result_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
    loop_id TEXT NOT NULL,
    result_id TEXT NOT NULL,
    delivered_at REAL NOT NULL,
    PRIMARY KEY(loop_id, result_id)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    interaction_id TEXT NOT NULL,
    loop_id TEXT,
    run_id TEXT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    cost INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_submission_settlement_per_run
    ON events(run_id) WHERE kind = 'submission' AND run_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS events_interaction ON events(interaction_id, seq);
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    statement TEXT NOT NULL,
    conditions_json TEXT NOT NULL,
    source_start_seq INTEGER NOT NULL,
    source_end_seq INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    supersedes_id TEXT,
    content_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(scope, content_hash)
);
"""

EVIDENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS material_changes (
    id TEXT PRIMARY KEY,
    interaction_id TEXT NOT NULL,
    material_id TEXT NOT NULL,
    version TEXT NOT NULL,
    change_kind TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    affects_json TEXT NOT NULL,
    fills_gaps_json TEXT NOT NULL,
    invalidates_json TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(interaction_id, content_hash)
);
CREATE TABLE IF NOT EXISTS review_opportunities (
    id TEXT PRIMARY KEY,
    interaction_id TEXT NOT NULL,
    judgment_key TEXT NOT NULL,
    change_id TEXT NOT NULL,
    status TEXT NOT NULL,
    loop_id TEXT,
    reason TEXT,
    created_at REAL NOT NULL,
    processed_at REAL,
    UNIQUE(interaction_id, judgment_key, change_id)
);
CREATE TABLE IF NOT EXISTS result_dependencies (
    result_id TEXT NOT NULL,
    material_id TEXT NOT NULL,
    version TEXT NOT NULL,
    PRIMARY KEY(result_id, material_id, version)
);
CREATE INDEX IF NOT EXISTS dependencies_material ON result_dependencies(material_id, result_id);
CREATE TABLE IF NOT EXISTS workpapers (
    id TEXT PRIMARY KEY,
    interaction_id TEXT NOT NULL,
    loop_id TEXT NOT NULL,
    judgment_key TEXT NOT NULL,
    content_json TEXT NOT NULL,
    depends_json TEXT NOT NULL,
    total_units INTEGER NOT NULL,
    remaining_units INTEGER NOT NULL,
    review_units INTEGER NOT NULL,
    valid_units INTEGER NOT NULL,
    shared INTEGER NOT NULL,
    separable INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS workpapers_loop ON workpapers(interaction_id, loop_id, judgment_key, created_at);
CREATE TABLE IF NOT EXISTS evidence_gaps (
    id TEXT PRIMARY KEY,
    interaction_id TEXT NOT NULL,
    loop_id TEXT NOT NULL,
    judgment_key TEXT NOT NULL,
    gap_key TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(interaction_id, gap_key)
);
CREATE TABLE IF NOT EXISTS reactions (
    id TEXT PRIMARY KEY,
    event_seq INTEGER NOT NULL,
    interaction_id TEXT NOT NULL,
    rule TEXT NOT NULL,
    target_loop_id TEXT,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(event_seq, rule, target_loop_id, action)
);
"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class EmergentStore:
    def __init__(self, path: Path, config: EmergentConfig):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.config = config
        self._lock = threading.RLock()
        self._change = threading.Condition()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(SCHEMA)
        self._conn.executescript(EVIDENCE_SCHEMA)
        for table, column, definition in (
            ("interactions", "revision", "INTEGER NOT NULL DEFAULT 0"),
            ("loops", "wait_json", "TEXT"),
            ("loops", "review_id", "TEXT"),
            ("loops", "judgment_key", "TEXT NOT NULL DEFAULT 'root'"),
            ("loops", "start_context_json", "TEXT"),
            ("runs", "review_id", "TEXT"),
            ("results", "judgment_key", "TEXT NOT NULL DEFAULT 'root'"),
            ("results", "validity", "TEXT NOT NULL DEFAULT 'valid'"),
            ("results", "invalidation_reason", "TEXT"),
        ):
            self._ensure_column(table, column, definition)

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        existing_columns = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing_columns:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()
                with self._change:
                    self._change.notify_all()

    def _event(
        self,
        conn: sqlite3.Connection,
        interaction_id: str,
        kind: str,
        payload: Any,
        *,
        loop_id: str | None = None,
        run_id: str | None = None,
        cost: int = 0,
    ) -> int:
        encoded = _json(payload)
        if len(encoded) > self.config.max_event_chars:
            encoded = _json({"truncated": True, "preview": encoded[: self.config.max_event_chars]})
        cursor = conn.execute(
            "INSERT INTO events(interaction_id, loop_id, run_id, kind, payload_json, cost, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (interaction_id, loop_id, run_id, kind, encoded, cost, time.time()),
        )
        conn.execute("UPDATE interactions SET revision=revision+1 WHERE id=?", (interaction_id,))
        return int(cursor.lastrowid)

    def wait_for_change(self, interaction_id: str, revision: int, timeout: float) -> bool:
        with self._change:
            if self.interaction(interaction_id)["revision"] != revision:
                return True
            self._change.wait(timeout=timeout)
            return self.interaction(interaction_id)["revision"] != revision

    def create_interaction(
        self,
        goal: str,
        *,
        constraints: list[str] | None = None,
        interaction_id: str | None = None,
    ) -> str:
        if not goal.strip():
            raise ValueError("goal must not be empty")
        interaction_id = interaction_id or _id("interaction")
        now = time.time()
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO interactions(id, goal, constraints_json, status, total_budget, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (interaction_id, goal.strip(), _json(constraints or []), "running", self.config.budget_units, now),
            )
            self._insert_loop(conn, interaction_id, 1, "normal", "original", None, now)
            self._event(conn, interaction_id, "interaction_started", {"goal": goal.strip(), "constraints": constraints or []})
        return interaction_id

    def _insert_loop(
        self,
        conn: sqlite3.Connection,
        interaction_id: str,
        ordinal: int,
        mode: str,
        start_kind: str,
        start_result_id: str | None,
        now: float,
    ) -> str:
        loop_id = f"{interaction_id}:L{ordinal}"
        conn.execute(
            "INSERT INTO loops(id, interaction_id, ordinal, status, mode, start_kind, start_result_id, created_at) "
            "VALUES(?,?,?,'ready',?,?,?,?)",
            (loop_id, interaction_id, ordinal, mode, start_kind, start_result_id, now),
        )
        return loop_id

    def recover_interrupted(self) -> int:
        with self._transaction() as conn:
            rows = conn.execute("SELECT id, loop_id, interaction_id, review_id FROM runs WHERE status='running'").fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE runs SET status='interrupted', ended_at=?, error=? WHERE id=? AND status='running'",
                    (time.time(), "runtime process restarted before settlement", row["id"]),
                )
                conn.execute(
                    "UPDATE loops SET status='ready', error_count=error_count+1, review_id=? WHERE id=? AND status='running'",
                    (row["review_id"], row["loop_id"]),
                )
                self._event(conn, row["interaction_id"], "run_interrupted", {"run_id": row["id"]}, loop_id=row["loop_id"], run_id=row["id"])
            return len(rows)

    def interaction(self, interaction_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM interactions WHERE id=?", (interaction_id,)).fetchone()
        if row is None:
            raise KeyError(interaction_id)
        result = dict(row)
        result["constraints"] = json.loads(result.pop("constraints_json"))
        result["remaining_budget"] = max(0, result["total_budget"] - result["spent"])
        return result

    def list_interactions(self) -> list[dict[str, Any]]:
        with self._lock:
            ids = [row["id"] for row in self._conn.execute("SELECT id FROM interactions ORDER BY created_at")]
        return [self.interaction(item) for item in ids]

    def claim_next(self, interaction_id: str, loop_id: str | None = None) -> dict[str, Any] | None:
        with self._transaction() as conn:
            interaction = conn.execute("SELECT * FROM interactions WHERE id=?", (interaction_id,)).fetchone()
            if interaction is None or interaction["status"] != "running":
                return None
            remaining = interaction["total_budget"] - interaction["spent"]
            if remaining <= 0:
                self._finish(conn, interaction_id, "budget_exhausted", "total cost budget exhausted")
                return None
            exhausted = conn.execute(
                "SELECT id FROM loops WHERE interaction_id=? AND status='ready' "
                "AND (error_count>=3 OR activation_count>=?)",
                (interaction_id, self.config.max_normal_activations),
            ).fetchall()
            for item in exhausted:
                conn.execute(
                    "UPDATE loops SET status='stopped', stopped_at=?, end_reason='activation/error limit exhausted' "
                    "WHERE id=? AND status='ready'",
                    (time.time(), item["id"]),
                )
            if exhausted:
                self._event(conn, interaction_id, "loops_exhausted", {"loop_ids": [item["id"] for item in exhausted]})
            if loop_id is None:
                loop = conn.execute(
                    "SELECT * FROM loops WHERE interaction_id=? AND status='ready' "
                    "AND error_count<3 AND activation_count<? "
                    "ORDER BY COALESCE((SELECT MAX(r.started_at) FROM runs r WHERE r.loop_id=loops.id),0), ordinal LIMIT 1",
                    (interaction_id, self.config.max_normal_activations),
                ).fetchone()
            else:
                scoped_loop_id = loop_id if loop_id.startswith(f"{interaction_id}:") else f"{interaction_id}:{loop_id}"
                loop = conn.execute(
                    "SELECT * FROM loops WHERE interaction_id=? AND id=? AND status='ready' "
                    "AND error_count<3 AND activation_count<?",
                    (interaction_id, scoped_loop_id, self.config.max_normal_activations),
                ).fetchone()
            if loop is None:
                self._finish_if_quiescent(conn, interaction_id)
                return None
            budget_limit = self.config.probe_budget_units - loop["spent"] if loop["mode"] == "probe" else remaining
            if budget_limit <= 0:
                conn.execute(
                    "UPDATE loops SET status='stopped', stopped_at=?, end_reason='probe budget exhausted' WHERE id=?",
                    (time.time(), loop["id"]),
                )
                self._finish_if_quiescent(conn, interaction_id)
                return None
            run_id = _id("run")
            now = time.time()
            conn.execute(
                "INSERT INTO runs(id, interaction_id, loop_id, kind, status, budget_limit, started_at, review_id) "
                "VALUES(?,?,?,?, 'running', ?, ?, ?)",
                (run_id, interaction_id, loop["id"], "probe" if loop["mode"] == "probe" else "normal", budget_limit, now, loop["review_id"]),
            )
            conn.execute(
                "UPDATE loops SET status='running', activation_count=activation_count+1, review_id=NULL WHERE id=?",
                (loop["id"],),
            )
            deliveries = self._deliver_results(conn, loop)
            self._event(conn, interaction_id, "run_started", {"run_id": run_id, "kind": "probe" if loop["mode"] == "probe" else "normal"}, loop_id=loop["id"], run_id=run_id)
            return {
                "run_id": run_id,
                "loop": dict(loop),
                "kind": "probe" if loop["mode"] == "probe" else "normal",
                "budget_limit": budget_limit,
                "deliveries": deliveries,
            }

    def _deliver_results(self, conn: sqlite3.Connection, loop: sqlite3.Row) -> list[dict[str, Any]]:
        if loop["start_kind"] == "original" and loop["mode"] == "probe":
            return []
        if loop["start_kind"] == "continuation" and loop["mode"] == "probe":
            if not loop["start_result_id"]:
                return []
            rows = conn.execute("SELECT * FROM results WHERE id=?", (loop["start_result_id"],)).fetchall()
        else:
            rows = conn.execute(
                "SELECT r.* FROM results r WHERE r.interaction_id=? "
                "AND (r.loop_id IS NULL OR r.loop_id<>?) "
                "AND NOT EXISTS(SELECT 1 FROM deliveries d WHERE d.loop_id=? AND d.result_id=r.id) "
                "ORDER BY r.created_at, r.id LIMIT 20",
                (loop["interaction_id"], loop["id"], loop["id"]),
            ).fetchall()
        now = time.time()
        for row in rows:
            conn.execute(
                "INSERT OR IGNORE INTO deliveries(loop_id, result_id, delivered_at) VALUES(?,?,?)",
                (loop["id"], row["id"], now),
            )
        return [self._result_dict(row) for row in rows]

    def context(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            run = self._conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            loop = self._conn.execute("SELECT * FROM loops WHERE id=?", (run["loop_id"],)).fetchone()
            interaction = self._conn.execute("SELECT * FROM interactions WHERE id=?", (run["interaction_id"],)).fetchone()
            deliveries = self._conn.execute(
                "SELECT r.* FROM deliveries d JOIN results r ON r.id=d.result_id "
                "WHERE d.loop_id=? ORDER BY d.delivered_at, r.id",
                (loop["id"],),
            ).fetchall()
            start_result = None
            if loop["start_result_id"]:
                start_result = self._conn.execute("SELECT * FROM results WHERE id=?", (loop["start_result_id"],)).fetchone()
            paper = self._conn.execute(
                "SELECT * FROM workpapers WHERE interaction_id=? AND loop_id=? AND judgment_key=? "
                "ORDER BY created_at DESC LIMIT 1",
                (interaction["id"], loop["id"], loop["judgment_key"]),
            ).fetchone()
        fresh_probe = loop["mode"] == "probe" and loop["start_kind"] == "original"
        start_context = json.loads(loop["start_context_json"] or "{}")
        workpaper = None
        if paper:
            workpaper = {
                "id": paper["id"], "content": json.loads(paper["content_json"]),
                "depends_on": json.loads(paper["depends_json"]), "total_units": paper["total_units"],
                "remaining_units": paper["remaining_units"], "review_units": paper["review_units"],
                "valid_units": paper["valid_units"], "shared": bool(paper["shared"]),
                "separable": bool(paper["separable"]),
            }
        return {
            "run_id": run_id,
            "interaction_id": interaction["id"],
            "loop_id": loop["id"],
            "kind": run["kind"],
            "goal": interaction["goal"],
            "constraints": json.loads(interaction["constraints_json"]),
            "budget_limit": run["budget_limit"],
            "fresh_probe": fresh_probe,
            "local_summary": "" if fresh_probe else loop["local_summary"],
            "start_result": self._result_dict(start_result) if start_result else None,
            "new_results": [] if fresh_probe else [self._result_dict(row) for row in deliveries],
            "materials": start_context.get("materials", []),
            "workpaper": workpaper,
            "judgment_key": loop["judgment_key"],
            "review_id": run["review_id"],
            "spent": interaction["spent"],
            "total_budget": interaction["total_budget"],
        }

    def settle(
        self,
        run_id: str,
        result: LoopResult,
        usage: Usage,
        *,
        session_id: str | None = None,
        can_birth: bool = True,
        final_accepted: bool = True,
        final_feedback: str = "",
    ) -> dict[str, Any]:
        cost = usage.cost_units(self.config)
        with self._transaction() as conn:
            run = conn.execute("SELECT * FROM runs WHERE id=? AND status='running'", (run_id,)).fetchone()
            if run is None:
                raise ValueError("run is absent or its submission was already settled")
            loop = conn.execute("SELECT * FROM loops WHERE id=?", (run["loop_id"],)).fetchone()
            interaction = conn.execute("SELECT * FROM interactions WHERE id=?", (run["interaction_id"],)).fetchone()
            now = time.time()
            conn.execute(
                "UPDATE runs SET status='settled', cost=?, usage_json=?, session_id=?, ended_at=? WHERE id=?",
                (cost, _json({
                    "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                    "reasoning_tokens": usage.reasoning_tokens, "cache_read_tokens": usage.cache_read_tokens,
                    "cache_write_tokens": usage.cache_write_tokens, "extra_cost_units": usage.extra_cost_units,
                }), session_id, now, run_id),
            )
            conn.execute("UPDATE interactions SET spent=spent+? WHERE id=?", (cost, run["interaction_id"]))
            conn.execute(
                "UPDATE loops SET spent=spent+?, session_id=?, local_summary=?, judgment_key=? WHERE id=?",
                (cost, session_id, result.summary, result.judgment_key, run["loop_id"]),
            )
            submission_seq = self._event(
                conn, run["interaction_id"], "submission", result.to_dict(),
                loop_id=run["loop_id"], run_id=run_id, cost=cost,
            )
            if run["review_id"]:
                conn.execute(
                    "UPDATE review_opportunities SET status='processed', processed_at=? WHERE id=? AND status='allocated'",
                    (now, run["review_id"]),
                )

            new_result_id: str | None = None
            result_ids: list[str] = []
            adopted = False
            duplicate_of = None if result.status == "waiting" else self._duplicate(conn, run["interaction_id"], result)
            if result.status not in {"stopped", "waiting"} and (result.status == "final" or duplicate_of is None):
                new_result_id = self._save_result(conn, run, result, duplicate_of, now)
                result_ids.append(new_result_id)
                adopted = self._record_adoptions(conn, run, new_result_id, result.references, now)
                if result.status == "final" and not final_accepted:
                    conn.execute(
                        "UPDATE results SET status='rejected', validity='pending_review', invalidation_reason=? WHERE id=?",
                        (final_feedback or "final answer rejected by validator", new_result_id),
                    )
            for related in result.related_results:
                if self._duplicate(conn, run["interaction_id"], related) is None:
                    related_id = self._save_result(conn, run, related, None, now)
                    result_ids.append(related_id)
                    if self._record_adoptions(conn, run, related_id, related.references, now):
                        adopted = True
            if final_feedback and result.status == "final" and not final_accepted:
                feedback = LoopResult(status="partial", content=final_feedback, judgment_key=result.judgment_key)
                feedback_id = self._save_result(
                    conn, {"interaction_id": run["interaction_id"], "loop_id": None, "id": None}, feedback, None, now
                )
                self._event(conn, run["interaction_id"], "final_rejected", {"result_id": new_result_id, "feedback_id": feedback_id})

            reaction = submission_reaction(
                status=result.status, run_kind=run["kind"], duplicate=duplicate_of is not None,
                resume_pending=False, final_accepted=final_accepted,
            )
            reaction = Reaction(reaction.action, run["loop_id"], reaction.rule, reaction.payload)
            if reaction.action == "complete":
                conn.execute(
                    "UPDATE interactions SET status='completed', final_result_id=?, ended_at=?, end_reason='final answer validated' WHERE id=?",
                    (new_result_id, now, run["interaction_id"]),
                )
                self._event(conn, run["interaction_id"], "interaction_completed", {"result_id": new_result_id}, loop_id=run["loop_id"], run_id=run_id)
            end_reason = None
            if result.status == "stopped":
                end_reason = "no concrete result"
            elif duplicate_of is not None:
                end_reason = f"duplicate of {duplicate_of}"
            elif reaction.action == "pause":
                end_reason = "workpaper retained; awaiting relevant evidence"
            apply_loop_reaction(
                conn, run["interaction_id"], submission_seq, reaction,
                wait_spec=result.wait, end_reason=end_reason,
            )
            if reaction.action == "complete":
                return {"result_id": new_result_id, "result_ids": result_ids, "adopted": adopted, "born_loop_id": None, "status": "completed"}

            if adopted:
                conn.execute("UPDATE loops SET solo_cost=0 WHERE id=?", (loop["id"],))
            elif run["kind"] == "normal":
                conn.execute(
                    "UPDATE loops SET solo_cost=min(?, solo_cost+?) WHERE id=?",
                    (self.config.birth_threshold_units, cost, loop["id"]),
                )

            spent = interaction["spent"] + cost
            if spent >= interaction["total_budget"]:
                self._finish(conn, run["interaction_id"], "budget_exhausted", "total cost budget exhausted")
                return {"result_id": new_result_id, "result_ids": result_ids, "adopted": adopted, "born_loop_id": None, "status": "budget_exhausted"}

            born_loop_id = None
            if not adopted and run["kind"] == "normal":
                born_loop_id = self._maybe_birth(conn, interaction, loop, now, can_birth=can_birth)
            self._finish_if_quiescent(conn, run["interaction_id"])
            current = conn.execute("SELECT status FROM interactions WHERE id=?", (run["interaction_id"],)).fetchone()
            return {"result_id": new_result_id, "result_ids": result_ids, "adopted": adopted, "born_loop_id": born_loop_id, "status": current["status"]}

    def fail(self, run_id: str, error: str, usage: Usage | None = None, *, session_id: str | None = None) -> None:
        usage = usage or Usage()
        cost = usage.cost_units(self.config)
        with self._transaction() as conn:
            run = conn.execute("SELECT * FROM runs WHERE id=? AND status='running'", (run_id,)).fetchone()
            if run is None:
                return
            interaction = conn.execute("SELECT * FROM interactions WHERE id=?", (run["interaction_id"],)).fetchone()
            now = time.time()
            conn.execute(
                "UPDATE runs SET status='failed', cost=?, session_id=?, ended_at=?, error=? WHERE id=?",
                (cost, session_id, now, error[:2000], run_id),
            )
            conn.execute("UPDATE interactions SET spent=spent+? WHERE id=?", (cost, run["interaction_id"]))
            conn.execute(
                "UPDATE loops SET status='ready', spent=spent+?, solo_cost=min(?, solo_cost+?), "
                "error_count=error_count+1, session_id=?, review_id=? WHERE id=?",
                (cost, self.config.birth_threshold_units, cost if run["kind"] == "normal" else 0,
                 session_id, run["review_id"], run["loop_id"]),
            )
            self._event(conn, run["interaction_id"], "run_failed", {"error": error[:1000]}, loop_id=run["loop_id"], run_id=run_id, cost=cost)
            if interaction["spent"] + cost >= interaction["total_budget"]:
                self._finish(conn, run["interaction_id"], "budget_exhausted", "total cost budget exhausted")
            else:
                self._finish_if_quiescent(conn, run["interaction_id"])

    def _duplicate(self, conn: sqlite3.Connection, interaction_id: str, result: LoopResult) -> str | None:
        if result.status == "stopped":
            return None
        digest = self._result_hash(result.content, result.conditions)
        row = conn.execute(
            "SELECT id FROM results WHERE interaction_id=? AND dedupe_hash=? ORDER BY created_at LIMIT 1",
            (interaction_id, digest),
        ).fetchone()
        return row["id"] if row else None

    @staticmethod
    def _result_hash(content: str, conditions: list[str]) -> str:
        normalized = " ".join(content.casefold().split())
        return hashlib.sha256(_json([normalized, sorted(conditions)]).encode()).hexdigest()

    def _save_result(
        self,
        conn: sqlite3.Connection,
        run: sqlite3.Row,
        result: LoopResult,
        duplicate_of: str | None,
        now: float,
    ) -> str:
        for reference in result.references:
            cited = conn.execute(
                "SELECT id FROM results WHERE id=? AND interaction_id=?",
                (reference, run["interaction_id"]),
            ).fetchone()
            if cited is None:
                raise ValueError(f"unknown or cross-interaction result reference: {reference}")
        result_id = _id("result")
        version = conn.execute(
            "SELECT COUNT(*) AS n FROM results WHERE interaction_id=? AND loop_id=?",
            (run["interaction_id"], run["loop_id"]),
        ).fetchone()["n"] + 1
        parents = conn.execute(
            f"SELECT * FROM results WHERE id IN ({','.join('?' * len(result.references))})",
            tuple(result.references),
        ).fetchall() if result.references else []
        depth = max((row["depth"] for row in parents), default=0) + 1
        line_id = parents[0]["line_id"] if len(parents) == 1 else result_id
        conn.execute(
            "INSERT INTO results(id, interaction_id, loop_id, run_id, version, line_id, depth, content, summary, "
            "evidence_json, conditions_json, references_json, dedupe_hash, status, judgment_key, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                result_id, run["interaction_id"], run["loop_id"], run["id"], version, line_id, depth,
                result.content, result.summary, _json(result.evidence), _json(result.conditions),
                _json(result.references), self._result_hash(result.content, result.conditions),
                "duplicate" if duplicate_of else result.status, result.judgment_key, now,
            ),
        )
        for dependency in result.depends_on:
            material_id = str(dependency.get("material_id", "")).strip()
            version_id = str(dependency.get("version", "")).strip()
            if not material_id or not version_id:
                raise ValueError("depends_on entries require material_id and version")
            conn.execute(
                "INSERT INTO result_dependencies(result_id, material_id, version) VALUES(?,?,?)",
                (result_id, material_id, version_id),
            )
        for reference in result.references:
            conn.execute("INSERT INTO result_references(result_id, cited_result_id) VALUES(?,?)", (result_id, reference))
        if result.workpaper:
            paper = result.workpaper
            total = _nonnegative_int(paper.get("total_units", 0))
            conn.execute(
                "INSERT INTO workpapers(id, interaction_id, loop_id, judgment_key, content_json, depends_json, "
                "total_units, remaining_units, review_units, valid_units, shared, separable, status, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'valid', ?)",
                (
                    str(paper.get("id") or _id("workpaper")), run["interaction_id"], run["loop_id"], result.judgment_key,
                    _json(paper.get("content", paper.get("notes", ""))), _json(paper.get("depends_on", result.depends_on)),
                    total, _nonnegative_int(paper.get("remaining_units", 0)), _nonnegative_int(paper.get("review_units", 0)),
                    _nonnegative_int(paper.get("valid_units", total)), int(bool(paper.get("shared", False))),
                    int(bool(paper.get("separable", False))), now,
                ),
            )
        for gap in result.missing:
            description = str(gap.get("description", "")).strip()
            if not description:
                continue
            gap_key = str(gap.get("gap_id") or gap.get("id") or hashlib.sha256(
                (result.judgment_key + "\n" + description).encode()
            ).hexdigest()[:16])
            conn.execute(
                "INSERT OR IGNORE INTO evidence_gaps(id, interaction_id, loop_id, judgment_key, gap_key, description, status, created_at) "
                "VALUES(?,?,?,?,?,?, 'open', ?)",
                (_id("gap"), run["interaction_id"], run["loop_id"], result.judgment_key, gap_key, description, now),
            )
        self._event(conn, run["interaction_id"], "result_saved", {
            "result_id": result_id, "references": result.references, "duplicate_of": duplicate_of,
            "judgment_key": result.judgment_key, "depends_on": result.depends_on,
        }, loop_id=run["loop_id"], run_id=run["id"])
        return result_id

    def _record_adoptions(
        self,
        conn: sqlite3.Connection,
        run: sqlite3.Row,
        new_result_id: str,
        references: list[str],
        now: float,
    ) -> bool:
        adopted = False
        for reference in references:
            source = conn.execute(
                "SELECT * FROM results WHERE id=? AND (loop_id IS NULL OR loop_id<>?)",
                (reference, run["loop_id"]),
            ).fetchone()
            if source is None:
                continue
            cursor = conn.execute(
                "INSERT OR IGNORE INTO adoptions(id, interaction_id, adopter_loop_id, source_loop_id, source_result_id, new_result_id, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (_id("adoption"), run["interaction_id"], run["loop_id"], source["loop_id"], reference, new_result_id, now),
            )
            if cursor.rowcount != 1:
                continue
            adopted = True
            self._event(conn, run["interaction_id"], "result_adopted", {"source_result_id": reference, "new_result_id": new_result_id}, loop_id=run["loop_id"], run_id=run["id"])
        return adopted

    def _maybe_birth(
        self,
        conn: sqlite3.Connection,
        interaction: sqlite3.Row,
        trigger: sqlite3.Row,
        now: float,
        *,
        can_birth: bool,
    ) -> str | None:
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM loops WHERE interaction_id=? AND status IN ('ready','running')",
            (interaction["id"],),
        ).fetchone()["n"]
        remaining = interaction["total_budget"] - conn.execute(
            "SELECT spent FROM interactions WHERE id=?", (interaction["id"],)
        ).fetchone()["spent"]
        current = conn.execute("SELECT solo_cost FROM loops WHERE id=?", (trigger["id"],)).fetchone()["solo_cost"]
        if (
            not can_birth
            or current < self.config.birth_threshold_units
            or active >= self.config.max_concurrency
            or interaction["births"] >= self.config.max_births
            or remaining < 2 * self.config.q_cost_units
        ):
            return None
        ordinal = conn.execute(
            "SELECT COUNT(*) AS n FROM loops WHERE interaction_id=?", (interaction["id"],)
        ).fetchone()["n"] + 1
        new_loop_id = self._insert_loop(conn, interaction["id"], ordinal, "probe", "original", None, now)
        conn.execute("UPDATE interactions SET births=births+1 WHERE id=?", (interaction["id"],))
        conn.execute("UPDATE loops SET solo_cost=0 WHERE id=?", (trigger["id"],))
        self._event(
            conn, interaction["id"], "loop_born",
            {"loop_id": new_loop_id, "trigger_loop_id": trigger["id"], "start_kind": "original", "start_result_id": None, "probe_budget": self.config.q_cost_units},
            loop_id=trigger["id"],
        )
        return new_loop_id

    def _continuation_start(self, conn: sqlite3.Connection, trigger: sqlite3.Row) -> str | None:
        rows = conn.execute(
            "SELECT r.*, l.stopped_at FROM deliveries d JOIN results r ON r.id=d.result_id "
            "JOIN loops l ON l.id=r.loop_id WHERE d.loop_id=? AND r.loop_id IS NOT NULL "
            "AND r.depth>=3 AND l.status IN ('paused','stopped') "
            "AND NOT EXISTS(SELECT 1 FROM loops prior WHERE prior.start_result_id=r.id) "
            "ORDER BY l.stopped_at, r.created_at",
            (trigger["id"],),
        ).fetchall()
        for index, candidate in enumerate(rows):
            for other in rows[index + 1 :]:
                if candidate["line_id"] != other["line_id"] and not self._lines_overlap(conn, candidate["id"], other["id"]):
                    return candidate["id"]
        return None

    def _lines_overlap(self, conn: sqlite3.Connection, left: str, right: str) -> bool:
        left_ancestors = self._ancestors(conn, left)
        right_ancestors = self._ancestors(conn, right)
        return bool(left_ancestors & right_ancestors)

    def _ancestors(self, conn: sqlite3.Connection, result_id: str) -> set[str]:
        seen: set[str] = set()
        pending = [result_id]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            rows = conn.execute("SELECT cited_result_id FROM result_references WHERE result_id=?", (current,)).fetchall()
            pending.extend(row["cited_result_id"] for row in rows)
        return seen

    def _finish_if_quiescent(self, conn: sqlite3.Connection, interaction_id: str) -> None:
        interaction = conn.execute("SELECT * FROM interactions WHERE id=?", (interaction_id,)).fetchone()
        if interaction["status"] != "running":
            return
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM loops WHERE interaction_id=? AND status IN ('ready','running','waiting','paused')",
            (interaction_id,),
        ).fetchone()["n"]
        if active == 0:
            self._finish(conn, interaction_id, "stopped", "all loops stopped before a final answer")

    def _finish(self, conn: sqlite3.Connection, interaction_id: str, status: str, reason: str) -> None:
        now = time.time()
        conn.execute(
            "UPDATE interactions SET status=?, ended_at=?, end_reason=? WHERE id=? AND status='running'",
            (status, now, reason, interaction_id),
        )
        conn.execute(
            "UPDATE loops SET status='stopped', stopped_at=?, end_reason=? WHERE interaction_id=? AND status<>'stopped'",
            (now, reason, interaction_id),
        )
        self._event(conn, interaction_id, "interaction_ended", {"status": status, "reason": reason})

    def stop(self, interaction_id: str, reason: str = "stopped externally") -> None:
        with self._transaction() as conn:
            self._finish(conn, interaction_id, "stopped", reason)

    def add_external_result(
        self,
        interaction_id: str,
        content: str,
        *,
        summary: str = "",
        evidence: list[dict[str, Any]] | None = None,
        conditions: list[str] | None = None,
        event_kind: str = "external.result",
        source: str = "external",
    ) -> str:
        result = LoopResult(status="partial", content=content, summary=summary, evidence=evidence or [], conditions=conditions or [])
        now = time.time()
        with self._transaction() as conn:
            existing = self._duplicate(conn, interaction_id, result)
            if existing:
                return existing
            fake_run = {"interaction_id": interaction_id, "loop_id": None, "id": None}
            result_id = self._save_result(conn, fake_run, result, None, now)
            event_seq = self._event(conn, interaction_id, "external_result", {
                "result_id": result_id, "event_kind": event_kind, "source": source,
            })
            for waiter in matching_waiters(conn, interaction_id, event_kind, source):
                conn.execute("UPDATE loops SET status='ready', wait_json=NULL WHERE id=?", (waiter["id"],))
                apply_loop_reaction(conn, interaction_id, event_seq, Reaction(
                    "note", waiter["id"], "external_event.wake", {"event_kind": event_kind, "source": source},
                ))
            return result_id

    def publish_material(self, interaction_id: str, **change: Any) -> list[dict[str, Any]]:
        from .materials import MaterialService
        return MaterialService(self).publish(interaction_id, **change)

    def review_opportunities(self, interaction_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM review_opportunities WHERE interaction_id=? ORDER BY created_at, id", (interaction_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def workpapers(self, interaction_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM workpapers WHERE interaction_id=? ORDER BY created_at, id", (interaction_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def final_evidence_problem(self, interaction_id: str, result: LoopResult) -> str | None:
        with self._lock:
            for dependency in result.depends_on:
                material_id = str(dependency.get("material_id", ""))
                version = str(dependency.get("version", ""))
                latest = self._conn.execute(
                    "SELECT * FROM material_changes WHERE interaction_id=? AND material_id=? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (interaction_id, material_id),
                ).fetchone()
                if latest is None:
                    continue
                if latest["change_kind"] == "conflict" and latest["version"] == version:
                    return f"最终答案依赖仍未解决冲突的材料 {material_id}@{version}"
                if latest["change_kind"] in {"correction", "retraction"} and latest["version"] != version:
                    return f"最终答案依赖已失效材料 {material_id}@{version}，最新版本为 {latest['version']}"
        return None

    @staticmethod
    def _result_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        for source, target in (("evidence_json", "evidence"), ("conditions_json", "conditions"), ("references_json", "references")):
            result[target] = json.loads(result.pop(source))
        return result

    def results(self, interaction_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM results WHERE interaction_id=? ORDER BY created_at, id", (interaction_id,)).fetchall()
        return [self._result_dict(row) for row in rows]

    def loops(self, interaction_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM loops WHERE interaction_id=? ORDER BY ordinal", (interaction_id,)).fetchall()
        return [dict(row) for row in rows]

    def events(self, interaction_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE interaction_id=? AND seq>? ORDER BY seq", (interaction_id, after_seq)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def export_snapshot(self, interaction_id: str) -> dict[str, Any]:
        with self._lock:
            runs = [dict(row) for row in self._conn.execute("SELECT * FROM runs WHERE interaction_id=? ORDER BY started_at", (interaction_id,))]
            adoptions = [dict(row) for row in self._conn.execute("SELECT * FROM adoptions WHERE interaction_id=? ORDER BY created_at", (interaction_id,))]
            materials = [dict(row) for row in self._conn.execute("SELECT * FROM material_changes WHERE interaction_id=? ORDER BY created_at", (interaction_id,))]
            reactions = [dict(row) for row in self._conn.execute("SELECT * FROM reactions WHERE interaction_id=? ORDER BY created_at", (interaction_id,))]
            gaps = [dict(row) for row in self._conn.execute("SELECT * FROM evidence_gaps WHERE interaction_id=? ORDER BY created_at", (interaction_id,))]
        return {
            "interaction": self.interaction(interaction_id),
            "loops": self.loops(interaction_id),
            "runs": runs,
            "results": self.results(interaction_id),
            "adoptions": adoptions,
            "material_changes": materials,
            "review_opportunities": self.review_opportunities(interaction_id),
            "workpapers": self.workpapers(interaction_id),
            "gaps": gaps,
            "reactions": reactions,
        }

    def memories(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM memories"
        if not include_inactive:
            query += " WHERE status='active'"
        query += " ORDER BY created_at, id"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["conditions"] = json.loads(item.pop("conditions_json"))
            result.append(item)
        return result

    def consolidate_memory(self, interaction_id: str, actions: list[dict[str, Any]]) -> int:
        with self._transaction() as conn:
            interaction = conn.execute("SELECT * FROM interactions WHERE id=?", (interaction_id,)).fetchone()
            if interaction is None:
                raise KeyError(interaction_id)
            if interaction["status"] == "running":
                raise ValueError("memory consolidation starts only after an interaction boundary")
            cursor = interaction["memory_cursor"]
            latest = conn.execute(
                "SELECT COALESCE(MAX(seq),?) AS seq FROM events WHERE interaction_id=? AND seq>?",
                (cursor, interaction_id, cursor),
            ).fetchone()["seq"]
            if latest == cursor:
                return cursor
            start = cursor + 1
            for action in actions:
                kind = action.get("action")
                target_id = action.get("target_memory_id")
                if kind in {"correct", "retire", "reinforce"}:
                    target = conn.execute("SELECT * FROM memories WHERE id=?", (target_id,)).fetchone()
                    if target is None:
                        raise ValueError(f"unknown memory target: {target_id}")
                if kind == "reinforce":
                    conn.execute("UPDATE memories SET source_end_seq=? WHERE id=?", (latest, target_id))
                    continue
                if kind == "retire":
                    conn.execute("UPDATE memories SET status='retired' WHERE id=?", (target_id,))
                    continue
                if kind not in {"add", "correct"}:
                    raise ValueError(f"unknown memory action: {kind}")
                statement = str(action.get("statement", "")).strip()
                if not statement:
                    raise ValueError("memory statement must not be empty")
                conditions = action.get("conditions", [])
                if not isinstance(conditions, list) or not all(isinstance(item, str) for item in conditions):
                    raise ValueError("memory conditions must be an array of strings")
                scope = str(action.get("scope", "global")).strip() or "global"
                digest = hashlib.sha256(_json([statement, sorted(conditions)]).encode()).hexdigest()
                memory_id = _id("memory")
                cursor_row = conn.execute(
                    "INSERT OR IGNORE INTO memories(id, scope, statement, conditions_json, source_start_seq, source_end_seq, "
                    "status, supersedes_id, content_hash, created_at) VALUES(?,?,?,?,?,?,'active',?,?,?)",
                    (memory_id, scope, statement, _json(conditions), start, latest, target_id if kind == "correct" else None, digest, time.time()),
                )
                if cursor_row.rowcount == 1 and kind == "correct":
                    conn.execute("UPDATE memories SET status='corrected' WHERE id=?", (target_id,))
            event_seq = self._event(conn, interaction_id, "memory_consolidated", {"from_seq": start, "through_seq": latest, "actions": len(actions)})
            conn.execute("UPDATE interactions SET memory_cursor=? WHERE id=?", (event_seq, interaction_id))
            return event_seq
