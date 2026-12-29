from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Reaction:
    action: str
    loop_id: str
    rule: str
    payload: dict[str, Any] = field(default_factory=dict)


def submission_reaction(
    *,
    status: str,
    run_kind: str,
    duplicate: bool,
    resume_pending: bool,
    final_accepted: bool,
) -> Reaction:
    if status == "final" and final_accepted:
        return Reaction("complete", "", "submission.final.accepted")
    if status == "stopped":
        return Reaction("stop", "", "submission.no_result")
    if duplicate and status != "final":
        return Reaction("stop", "", "submission.duplicate")
    if status == "waiting":
        return Reaction("wait", "", "submission.waiting")
    if run_kind == "probe":
        if resume_pending:
            return Reaction("resume", "", "submission.probe.adopted_while_running")
        return Reaction("pause", "", "submission.probe.awaiting_adoption")
    if status == "final":
        return Reaction("activate", "", "submission.final.rejected")
    return Reaction("activate", "", "submission.partial")


def apply_loop_reaction(
    conn: sqlite3.Connection,
    interaction_id: str,
    event_seq: int,
    reaction: Reaction,
    *,
    wait_spec: dict[str, Any] | None = None,
    end_reason: str | None = None,
) -> None:
    now = time.time()
    loop_id = reaction.loop_id
    if reaction.action == "complete":
        conn.execute(
            "UPDATE loops SET status='stopped', stopped_at=?, end_reason='interaction completed' "
            "WHERE interaction_id=? AND status<>'stopped'",
            (now, interaction_id),
        )
    elif reaction.action not in {"note", "birth"}:
        status_by_action = {
            "stop": "stopped", "wait": "waiting", "pause": "paused",
            "resume": "ready", "activate": "ready",
        }
        status = status_by_action[reaction.action]
        mode = "normal" if reaction.action == "resume" else None
        conn.execute(
            "UPDATE loops SET status=?, mode=COALESCE(?, mode), wait_json=?, "
            "stopped_at=CASE WHEN ?='stopped' THEN ? ELSE stopped_at END, end_reason=? WHERE id=?",
            (status, mode, json.dumps(wait_spec, ensure_ascii=False) if wait_spec else None,
             status, now, end_reason, loop_id),
        )
    conn.execute(
        "INSERT OR IGNORE INTO reactions(id, event_seq, interaction_id, rule, target_loop_id, action, payload_json, created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            f"reaction_{uuid.uuid4().hex[:16]}", event_seq, interaction_id, reaction.rule,
            loop_id or None, reaction.action, json.dumps(reaction.payload, ensure_ascii=False, sort_keys=True), now,
        ),
    )


def matching_waiters(conn: sqlite3.Connection, interaction_id: str, event_kind: str, source: str) -> list[sqlite3.Row]:
    rows = conn.execute(
        "SELECT * FROM loops WHERE interaction_id=? AND status='waiting'", (interaction_id,)
    ).fetchall()
    matched = []
    for row in rows:
        try:
            spec = json.loads(row["wait_json"] or "{}")
        except json.JSONDecodeError:
            continue
        kinds = spec.get("event_kinds", [])
        expected_source = spec.get("source")
        if ("*" in kinds or event_kind in kinds) and (not expected_source or expected_source == source):
            matched.append(row)
    return matched
