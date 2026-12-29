from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .store import EmergentStore


def export_interaction(store: EmergentStore, interaction_id: str, root: Path) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    snapshot = store.export_snapshot(interaction_id)
    events = store.events(interaction_id)
    memories = store.memories()
    _write(root / "state.json", snapshot)
    _write(root / "events.json", events)
    _write(root / "memory.json", memories)
    interaction = snapshot["interaction"]
    final = next((r for r in snapshot["results"] if r["id"] == interaction["final_result_id"]), None)
    partial = [{"id": r["id"], "summary": r["summary"], "conditions": r["conditions"]} for r in snapshot["results"]]
    result = {
        "status": interaction["status"],
        "answer": final["content"] if final else None,
        "partial_results": partial,
        "gaps": [] if final else ["No final answer was produced; inspect partial results and loop end reasons."],
        "spent": interaction["spent"],
        "total_budget": interaction["total_budget"],
        "births": interaction["births"],
        "end_reason": interaction["end_reason"],
    }
    _write(root / "result.json", result)
    lines = ["# Emergent Memory", ""]
    for memory in memories:
        lines.extend([
            f"## {memory['id']} ({memory['status']})",
            memory["statement"],
            "",
            "Conditions: " + "; ".join(memory["conditions"]),
            f"Source events: {memory['source_start_seq']}..{memory['source_end_seq']}",
            "",
        ])
    (root / "MEMORY.md").write_text("\n".join(lines), encoding="utf-8")
    return result


def _write(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
