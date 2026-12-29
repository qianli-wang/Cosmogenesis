from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .evidence import material_fingerprint, select_context, valuable_change
from .reactions import Reaction, apply_loop_reaction


class MaterialService:
    def __init__(self, store: Any):
        self.store = store

    def publish(
        self,
        interaction_id: str,
        *,
        material_id: str,
        version: str,
        content: str,
        change_kind: str = "supplement",
        affects: list[str] | None = None,
        fills_gaps: list[str] | None = None,
        invalidates: list[str] | None = None,
        source: str = "offline-material",
        requires_independent: bool = False,
    ) -> list[dict[str, Any]]:
        affects = sorted(set(affects or ["root"]))
        fills_gaps = sorted(set(fills_gaps or []))
        invalidates = sorted(set(invalidates or []))
        fingerprint = material_fingerprint(
            material_id=material_id, version=version, content=content,
            change_kind=change_kind, affects=affects, fills_gaps=fills_gaps,
        )
        now = time.time()
        with self.store._transaction() as conn:
            interaction = conn.execute("SELECT * FROM interactions WHERE id=?", (interaction_id,)).fetchone()
            if interaction is None:
                raise KeyError(interaction_id)
            if interaction["status"] != "running":
                return [{"action": "none", "reason": "interaction already ended"}]
            existing = conn.execute(
                "SELECT id FROM material_changes WHERE interaction_id=? AND content_hash=?",
                (interaction_id, fingerprint),
            ).fetchone()
            if existing:
                self.store._event(conn, interaction_id, "material.duplicate", {"change_id": existing["id"]})
                return [{"action": "none", "reason": "duplicate", "change_id": existing["id"]}]
            change_id = f"change_{_safe(interaction_id)}_{fingerprint[:16]}"
            conn.execute(
                "INSERT INTO material_changes(id, interaction_id, material_id, version, change_kind, content, content_hash, "
                "affects_json, fills_gaps_json, invalidates_json, source, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (change_id, interaction_id, material_id, version, change_kind, content, fingerprint,
                 _json(affects), _json(fills_gaps), _json(invalidates), source, now),
            )
            event_seq = self.store._event(conn, interaction_id, "material.changed", {
                "change_id": change_id, "material_id": material_id, "version": version,
                "change_kind": change_kind, "affects": affects, "fills_gaps": fills_gaps,
                "invalidates": invalidates, "source": source,
            })
            reactions = []
            for judgment in affects:
                reactions.append(self._review(
                    conn, interaction_id, judgment, change_id, event_seq,
                    material_id=material_id, version=version, content=content,
                    change_kind=change_kind, fills_gaps=fills_gaps,
                    invalidates=invalidates, source=source,
                    requires_independent=requires_independent or change_kind == "conflict",
                    interaction=interaction, now=now,
                ))
            return reactions

    def _review(self, conn, interaction_id, judgment, change_id, event_seq, **change) -> dict[str, Any]:
        existing = conn.execute(
            "SELECT * FROM review_opportunities WHERE interaction_id=? AND judgment_key=? AND change_id=?",
            (interaction_id, judgment, change_id),
        ).fetchone()
        if existing:
            return {"action": "none", "reason": "already_processed", "judgment_key": judgment, "review_id": existing["id"]}
        now = change["now"]
        review_id = f"review_{change_id.removeprefix('change_')}_{_safe(judgment)}"
        if not valuable_change(change["change_kind"], change["fills_gaps"]):
            conn.execute(
                "INSERT INTO review_opportunities(id, interaction_id, judgment_key, change_id, status, reason, created_at, processed_at) "
                "VALUES(?,?,?,?, 'skipped', 'no new evidence value', ?, ?)",
                (review_id, interaction_id, judgment, change_id, now, now),
            )
            return {"action": "none", "reason": "no new evidence value", "judgment_key": judgment}

        invalidating = set(change["invalidates"])
        if change["change_kind"] in {"correction", "retraction", "conflict"}:
            invalidating.add(change["material_id"])
        validity = "pending_review" if change["change_kind"] == "conflict" else "invalidated"
        if change["change_kind"] in {"correction", "retraction", "conflict"}:
            conn.execute(
                "UPDATE results SET validity=?, invalidation_reason=? WHERE interaction_id=? AND judgment_key=? "
                "AND id IN (SELECT result_id FROM result_dependencies WHERE material_id IN "
                f"({','.join('?' * len(invalidating))}))",
                (validity, f"material {change['material_id']} {change['change_kind']}", interaction_id, judgment, *sorted(invalidating)),
            )
        if change["fills_gaps"]:
            conn.execute(
                f"UPDATE evidence_gaps SET status='filled' WHERE interaction_id=? AND gap_key IN "
                f"({','.join('?' * len(change['fills_gaps']))})",
                (interaction_id, *change["fills_gaps"]),
            )
        conn.execute(
            "INSERT INTO review_opportunities(id, interaction_id, judgment_key, change_id, status, reason, created_at) "
            "VALUES(?,?,?,?, 'pending', 'evidence value requires review', ?)",
            (review_id, interaction_id, judgment, change_id, now),
        )
        candidates = self._candidates(conn, interaction_id, judgment)
        selected = select_context(candidates, invalidated_materials=invalidating, independent=change["requires_independent"])
        if selected:
            loop_id = selected["id"]
            conn.execute(
                "UPDATE loops SET status=CASE WHEN status='running' THEN 'running' ELSE 'ready' END, "
                "mode=CASE WHEN status='paused' THEN 'normal' ELSE mode END, judgment_key=?, review_id=? WHERE id=?",
                (judgment, review_id, loop_id),
            )
            conn.execute(
                "UPDATE review_opportunities SET status='allocated', loop_id=?, reason=? WHERE id=?",
                (loop_id, f"reuse context; saved_units={selected['savings']}", review_id),
            )
            apply_loop_reaction(conn, interaction_id, event_seq, Reaction(
                "note", loop_id, "material.reuse", {"judgment_key": judgment, "savings": selected["savings"], "review_id": review_id},
            ))
            return {"action": "reuse", "loop_id": loop_id, "judgment_key": judgment, "savings": selected["savings"]}

        interaction = change["interaction"]
        remaining = interaction["total_budget"] - interaction["spent"]
        if interaction["births"] >= self.store.config.max_births or remaining < self.store.config.q_cost_units:
            conn.execute(
                "UPDATE review_opportunities SET status='deferred', reason='budget or birth quota exhausted' WHERE id=?",
                (review_id,),
            )
            self.store._event(conn, interaction_id, "material.review_deferred", {"review_id": review_id, "judgment_key": judgment})
            return {"action": "deferred", "reason": "budget or birth quota exhausted", "judgment_key": judgment}
        ordinal = conn.execute("SELECT COUNT(*) AS n FROM loops WHERE interaction_id=?", (interaction_id,)).fetchone()["n"] + 1
        loop_id = self.store._insert_loop(conn, interaction_id, ordinal, "probe", "original", None, now)
        start_context = {"materials": [{
            "material_id": change["material_id"], "version": change["version"], "content": change["content"],
            "change_kind": change["change_kind"], "source": change["source"],
        }]}
        conn.execute(
            "UPDATE loops SET judgment_key=?, review_id=?, start_context_json=? WHERE id=?",
            (judgment, review_id, _json(start_context), loop_id),
        )
        conn.execute("UPDATE interactions SET births=births+1 WHERE id=?", (interaction_id,))
        conn.execute(
            "UPDATE review_opportunities SET status='allocated', loop_id=?, reason='no reusable context; independent reading' WHERE id=?",
            (loop_id, review_id),
        )
        apply_loop_reaction(conn, interaction_id, event_seq, Reaction(
            "birth", loop_id, "material.independent_reading", {"judgment_key": judgment, "review_id": review_id},
        ))
        return {"action": "birth", "loop_id": loop_id, "judgment_key": judgment}

    def _candidates(self, conn, interaction_id: str, judgment: str) -> list[dict[str, Any]]:
        loops = conn.execute(
            "SELECT * FROM loops WHERE interaction_id=? AND status IN ('running','ready','paused','waiting')",
            (interaction_id,),
        ).fetchall()
        candidates = []
        for loop in loops:
            result = conn.execute(
                "SELECT depends_json FROM workpapers WHERE interaction_id=? AND loop_id=? AND judgment_key=? "
                "ORDER BY created_at DESC LIMIT 1",
                (interaction_id, loop["id"], judgment),
            ).fetchone()
            workpaper = None
            if result:
                row = conn.execute(
                    "SELECT * FROM workpapers WHERE interaction_id=? AND loop_id=? AND judgment_key=? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (interaction_id, loop["id"], judgment),
                ).fetchone()
                workpaper = _workpaper(row)
            latest = conn.execute(
                "SELECT id FROM results WHERE interaction_id=? AND loop_id=? ORDER BY created_at DESC, id DESC LIMIT 1",
                (interaction_id, loop["id"]),
            ).fetchone()
            depends = []
            if latest:
                depends = [dict(row) for row in conn.execute(
                    "SELECT material_id, version FROM result_dependencies WHERE result_id=?", (latest["id"],)
                )]
            candidates.append({**dict(loop), "depends_on": depends, "workpaper": workpaper})
        return candidates


def _workpaper(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"], "content": json.loads(row["content_json"]),
        "depends_on": json.loads(row["depends_json"]), "total_units": row["total_units"],
        "remaining_units": row["remaining_units"], "review_units": row["review_units"],
        "valid_units": row["valid_units"], "shared": bool(row["shared"]),
        "separable": bool(row["separable"]),
    }


def _safe(value: str) -> str:
    return "".join(char if char.isalnum() or char in "-_" else "_" for char in value)[:80]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
