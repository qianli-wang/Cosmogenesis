from __future__ import annotations

import hashlib
import json
from typing import Any

VALUABLE_CHANGES = {"correction", "retraction", "conflict", "gap_filled", "new_interpretation", "derivation"}


def material_fingerprint(
    *,
    material_id: str,
    version: str,
    content: str,
    change_kind: str,
    affects: list[str],
    fills_gaps: list[str],
) -> str:
    normalized_content = " ".join(content.casefold().split())
    payload = {
        "material_id": material_id,
        "version": version,
        "content": normalized_content,
        "change_kind": change_kind,
        "affects": sorted(set(affects)),
        "fills_gaps": sorted(set(fills_gaps)),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def valuable_change(change_kind: str, fills_gaps: list[str]) -> bool:
    return change_kind in VALUABLE_CHANGES or (change_kind == "supplement" and bool(fills_gaps))


def workpaper_savings(workpaper: dict[str, Any] | None, invalidated_materials: set[str]) -> int:
    if not workpaper or workpaper.get("shared", False):
        return 0
    dependencies = {
        str(item.get("material_id", ""))
        for item in workpaper.get("depends_on", [])
        if isinstance(item, dict)
    }
    affected = bool(dependencies & invalidated_materials)
    if affected and not workpaper.get("separable", False):
        return 0
    total = _nonnegative(workpaper.get("valid_units" if affected else "total_units", 0))
    remaining = _nonnegative(workpaper.get("remaining_units", 0))
    review = _nonnegative(workpaper.get("review_units", 0))
    return max(0, total - remaining - review)


def select_context(candidates: list[dict[str, Any]], *, invalidated_materials: set[str], independent: bool) -> dict[str, Any] | None:
    usable = []
    for candidate in candidates:
        dependencies = {
            str(item.get("material_id", ""))
            for item in candidate.get("depends_on", [])
            if isinstance(item, dict)
        }
        if independent and dependencies & invalidated_materials:
            continue
        workpaper = candidate.get("workpaper")
        if workpaper:
            workpaper_dependencies = {
                str(item.get("material_id", ""))
                for item in workpaper.get("depends_on", [])
                if isinstance(item, dict)
            }
            if (
                workpaper_dependencies & invalidated_materials
                and not workpaper.get("separable", False)
            ):
                continue
        savings = workpaper_savings(workpaper, invalidated_materials)
        active = candidate.get("status") in {"running", "ready"}
        if active or savings > 0:
            usable.append((savings, 1 if candidate.get("status") == "running" else 0, candidate))
    if not usable:
        return None
    usable.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = usable[0][2]
    return {**selected, "savings": usable[0][0]}


def _nonnegative(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0
