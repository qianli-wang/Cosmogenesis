from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _int_env(name: str, default: int) -> int:
    value = os.environ.get(name)
    return int(value) if value not in (None, "") else default


def _float_env(name: str, default: float) -> float:
    value = os.environ.get(name)
    return float(value) if value not in (None, "") else default


@dataclass(frozen=True, slots=True)
class EmergentConfig:
    q_cost_units: int = 4_000
    total_budget_units: int | None = None
    max_births: int = 3
    max_concurrency: int = 3
    activation_timeout_seconds: float = 600.0
    max_normal_activations: int = 100
    max_context_chars: int = 48_000
    max_result_chars: int = 32_000
    max_event_chars: int = 8_000
    input_weight: float = 1.0
    output_weight: float = 4.0
    reasoning_weight: float = 4.0
    cache_read_weight: float = 0.1
    cache_write_weight: float = 1.25
    poll_seconds: float = 0.05
    idle_timeout_seconds: float = 300.0

    def __post_init__(self) -> None:
        if self.q_cost_units <= 0:
            raise ValueError("q_cost_units must be positive")
        if self.total_budget_units is not None and self.total_budget_units <= 0:
            raise ValueError("total_budget_units must be positive")
        if self.max_births < 0 or self.max_concurrency <= 0:
            raise ValueError("max_births must be >= 0 and max_concurrency must be positive")
        if self.max_normal_activations <= 0:
            raise ValueError("max_normal_activations must be positive")

    @property
    def budget_units(self) -> int:
        return self.total_budget_units or 16 * self.q_cost_units

    @property
    def birth_threshold_units(self) -> int:
        return 4 * self.q_cost_units

    @property
    def probe_budget_units(self) -> int:
        return self.q_cost_units

    @classmethod
    def from_env(cls) -> "EmergentConfig":
        q = _int_env("EMERGENT_Q_COST_UNITS", 4_000)
        total = _int_env("EMERGENT_TOTAL_BUDGET_UNITS", 16 * q)
        return cls(
            q_cost_units=q,
            total_budget_units=total,
            max_births=_int_env("EMERGENT_MAX_BIRTHS", 3),
            max_concurrency=_int_env("EMERGENT_MAX_CONCURRENCY", 3),
            activation_timeout_seconds=_float_env("EMERGENT_ACTIVATION_TIMEOUT", 600.0),
            max_normal_activations=_int_env("EMERGENT_MAX_ACTIVATIONS", 100),
            max_context_chars=_int_env("EMERGENT_MAX_CONTEXT_CHARS", 48_000),
            max_result_chars=_int_env("EMERGENT_MAX_RESULT_CHARS", 32_000),
            max_event_chars=_int_env("EMERGENT_MAX_EVENT_CHARS", 8_000),
            input_weight=_float_env("EMERGENT_INPUT_WEIGHT", 1.0),
            output_weight=_float_env("EMERGENT_OUTPUT_WEIGHT", 4.0),
            reasoning_weight=_float_env("EMERGENT_REASONING_WEIGHT", 4.0),
            cache_read_weight=_float_env("EMERGENT_CACHE_READ_WEIGHT", 0.1),
            cache_write_weight=_float_env("EMERGENT_CACHE_WRITE_WEIGHT", 1.25),
            poll_seconds=_float_env("EMERGENT_POLL_SECONDS", 0.05),
            idle_timeout_seconds=_float_env("EMERGENT_IDLE_TIMEOUT", 300.0),
        )


@dataclass(frozen=True, slots=True)
class PiConfig:
    binary: str = "pi"
    launcher: tuple[str, ...] = ()
    provider: str = "emergent"
    model: str = "deepseek-flash"
    base_url: str = ""
    provider_api: str = "openai-completions"
    thinking: str = "high"
    context_window: int = 128_000
    compaction_reserve_tokens: int = 16_384
    compaction_keep_recent_tokens: int = 20_000
    workspace: Path = Path(".")
    sessions_root: Path = Path("/tmp/emergent-pi")

    @classmethod
    def from_env(cls, workspace: Path, records_root: Path) -> "PiConfig":
        base = os.environ.get("EMERGENT_BASE_URL", "").rstrip("/")
        if not base:
            raise RuntimeError("model endpoint must be supplied externally")
        if base.endswith("/anthropic"):
            base = base[: -len("/anthropic")] + "/v1"
        elif not base.endswith("/v1"):
            base += "/v1"
        return cls(
            binary=os.environ.get("EMERGENT_PI_BINARY", "pi"),
            provider=os.environ.get("EMERGENT_PROVIDER", "emergent"),
            model=os.environ.get("EMERGENT_MODEL", "deepseek-flash"),
            base_url=base,
            provider_api=os.environ.get("EMERGENT_PROVIDER_API", "openai-completions"),
            thinking=os.environ.get("EMERGENT_THINKING", "high"),
            context_window=_int_env("EMERGENT_MODEL_CONTEXT_WINDOW", 128_000),
            compaction_reserve_tokens=_int_env("EMERGENT_COMPACTION_RESERVE_TOKENS", 16_384),
            compaction_keep_recent_tokens=_int_env("EMERGENT_COMPACTION_KEEP_RECENT_TOKENS", 20_000),
            workspace=workspace,
            sessions_root=Path(os.environ.get("EMERGENT_PI_SESSIONS", str(records_root / ".pi"))),
        )
