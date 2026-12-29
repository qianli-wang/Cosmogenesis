from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class FinalAction(str, Enum):
    ACCEPT = "accept"
    REJECT = "reject"
    RETRY = "retry"


@dataclass(frozen=True, slots=True)
class FinalDecision:
    action: FinalAction
    feedback: str = ""
    error: str = ""

    @classmethod
    def accept(cls) -> "FinalDecision":
        return cls(FinalAction.ACCEPT)

    @classmethod
    def reject(cls, feedback: str) -> "FinalDecision":
        return cls(FinalAction.REJECT, feedback=feedback)

    @classmethod
    def retry(cls, error: str) -> "FinalDecision":
        return cls(FinalAction.RETRY, error=error)
