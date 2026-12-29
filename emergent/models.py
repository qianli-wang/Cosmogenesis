from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    extra_cost_units: int = 0

    def cost_units(self, config: Any) -> int:
        value = (
            self.input_tokens * config.input_weight
            + self.output_tokens * config.output_weight
            + self.reasoning_tokens * config.reasoning_weight
            + self.cache_read_tokens * config.cache_read_weight
            + self.cache_write_tokens * config.cache_write_weight
        )
        return max(0, math.ceil(value)) + max(0, self.extra_cost_units)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Usage":
        data = data or {}
        return cls(
            input_tokens=_nonnegative_int(data.get("input", data.get("input_tokens", 0))),
            output_tokens=_nonnegative_int(data.get("output", data.get("output_tokens", 0))),
            reasoning_tokens=_nonnegative_int(data.get("reasoning", data.get("reasoning_tokens", 0))),
            cache_read_tokens=_nonnegative_int(data.get("cacheRead", data.get("cache_read_tokens", 0))),
            cache_write_tokens=_nonnegative_int(data.get("cacheWrite", data.get("cache_write_tokens", 0))),
            extra_cost_units=_nonnegative_int(data.get("extra_cost_units", 0)),
        )


@dataclass(slots=True)
class LoopResult:
    status: str
    content: str = ""
    summary: str = ""
    evidence: list[dict[str, Any]] = field(default_factory=list)
    conditions: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    judgment_key: str = "root"
    depends_on: list[dict[str, Any]] = field(default_factory=list)
    missing: list[dict[str, Any]] = field(default_factory=list)
    workpaper: dict[str, Any] | None = None
    wait: dict[str, Any] | None = None
    related_results: list["LoopResult"] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, max_chars: int = 32_000) -> "LoopResult":
        if not isinstance(data, dict):
            raise ValueError("loop result must be a JSON object")
        status = data.get("status")
        if status not in {"partial", "final", "stopped", "waiting"}:
            raise ValueError("status must be partial, final, stopped or waiting")
        content = _string(data.get("content", data.get("answer", "")), "content")
        summary = _string(data.get("summary", ""), "summary")
        gaps = _string_list(data.get("gaps", []), "gaps")
        conditions = _string_list(data.get("conditions", []), "conditions")
        references = list(dict.fromkeys(_string_list(data.get("references", []), "references")))
        evidence = _dict_list(data.get("evidence", []), "evidence")
        depends_on = _dict_list(data.get("depends_on", []), "depends_on")
        missing = _dict_list(data.get("missing", []), "missing")
        workpaper = data.get("workpaper")
        if workpaper is not None and not isinstance(workpaper, dict):
            raise ValueError("workpaper must be an object")
        wait = data.get("wait")
        if wait is not None and not isinstance(wait, dict):
            raise ValueError("wait must be an object")
        if status in {"partial", "final"} and not content.strip():
            raise ValueError("partial/final results require content")
        if status == "waiting":
            kinds = (wait or {}).get("event_kinds", [])
            if not isinstance(kinds, list) or not kinds or not all(isinstance(item, str) for item in kinds):
                raise ValueError("waiting requires wait.event_kinds")
        judgment_key = _string(data.get("judgment_key", "root"), "judgment_key").strip() or "root"
        result = cls(
            status=status,
            content=content.strip(),
            summary=(summary.strip() or content.strip()[:500]),
            evidence=evidence,
            conditions=[item.strip() for item in conditions if item.strip()],
            references=references,
            gaps=[item.strip() for item in gaps if item.strip()],
            judgment_key=judgment_key,
            depends_on=depends_on,
            missing=missing,
            workpaper=workpaper,
            wait=wait,
        )
        if len(result.content) > max_chars or len(result.summary) > min(max_chars, 4_000):
            raise ValueError("loop result exceeds the configured size limit")
        related = data.get("related_results", [])
        if not isinstance(related, list) or not all(isinstance(item, dict) for item in related):
            raise ValueError("related_results must be an array of objects")
        for item in related:
            if item.get("status", "partial") != "partial" or item.get("related_results"):
                raise ValueError("related results must be flat partial results")
            result.related_results.append(cls.from_dict(item, max_chars=max_chars))
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "content": self.content,
            "summary": self.summary,
            "evidence": self.evidence,
            "conditions": self.conditions,
            "references": self.references,
            "gaps": self.gaps,
            "judgment_key": self.judgment_key,
            "depends_on": self.depends_on,
            "missing": self.missing,
            "workpaper": self.workpaper,
            "wait": self.wait,
            "related_results": [item.to_dict() for item in self.related_results],
        }


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be an array of strings")
    return value


def _dict_list(value: Any, name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{name} must be an array of objects")
    return value


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0
