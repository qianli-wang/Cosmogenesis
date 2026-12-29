from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class OfflineMaterialPackage:
    def __init__(self, manifest: Path):
        self.manifest = manifest
        self.root = manifest.resolve().parent
        self._seen: dict[str, str] = {}

    def poll(self) -> list[dict[str, Any]]:
        if not self.manifest.exists():
            return []
        payload = json.loads(self.manifest.read_text(encoding="utf-8"))
        entries = payload.get("materials") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            raise ValueError("material manifest must be an array or contain materials[]")
        changes = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("each material entry must be an object")
            content = entry.get("content")
            if entry.get("path"):
                content = (self.root / str(entry["path"])).read_text(encoding="utf-8")
            if not isinstance(content, str):
                raise ValueError("material requires content or a UTF-8 path")
            change = {
                "material_id": str(entry.get("id", entry.get("material_id", ""))).strip(),
                "version": str(entry.get("version", "v1")),
                "content": content,
                "change_kind": str(entry.get("change_kind", "original")),
                "affects": list(entry.get("affects", ["root"])),
                "fills_gaps": list(entry.get("fills_gaps", [])),
                "invalidates": list(entry.get("invalidates", [])),
                "source": str(entry.get("source", str(entry.get("path", "offline-package")))),
                "requires_independent": bool(entry.get("requires_independent", False)),
            }
            signature = json.dumps(change, ensure_ascii=False, sort_keys=True)
            if self._seen.get(change["material_id"]) == signature:
                continue
            self._seen[change["material_id"]] = signature
            changes.append(change)
        return changes
