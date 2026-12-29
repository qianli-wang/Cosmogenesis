from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from emergent.config import EmergentConfig
from emergent.context import ContextManager
from emergent.memory import MemoryConsolidator
from emergent.models import LoopResult, Usage
from emergent.runtime import EmergentRuntime
from emergent.store import EmergentStore


@dataclass
class FakeRun:
    result: LoopResult
    usage: Usage
    session_id: str
    stdout_path: Path
    stderr_path: Path


class FakeDriver:
    def __init__(self):
        self.calls = []
        self.released = []
        self.memory_calls = 0

    def run(self, activation, context, *, memories=None):
        loop = activation["loop"]["id"].rsplit(":", 1)[-1]
        self.calls.append({"loop": loop, "context": context, "memories": memories})
        count = sum(1 for call in self.calls if call["loop"] == loop)
        if loop == "L1" and count == 1:
            result = LoopResult(status="partial", content="A")
            cost = 400
        elif loop == "L2" and count == 1:
            result = LoopResult(status="partial", content="B")
            cost = 100
        elif loop == "L1":
            refs = [item["id"] for item in context["new_results"] if item["content"] == "B"]
            if refs:
                result = LoopResult(status="final", content="A+B final", references=refs)
            elif count == 2:
                result = LoopResult(status="partial", content="A continued before B arrived")
            else:
                result = LoopResult(status="stopped")
            cost = 100
        elif loop == "L2" and count == 2:
            result = LoopResult(status="final", content="B continued to completion")
            cost = 100
        else:
            result = LoopResult(status="stopped")
            cost = 100
        return FakeRun(result, Usage(extra_cost_units=cost), f"session-{loop}", Path("out"), Path("err"))

    def release_loop(self, interaction, loop):
        self.released.append((interaction, loop))

    def release_interaction(self, interaction):
        pass

    def complete_json(self, prompt, *, label="memory"):
        self.memory_calls += 1
        return {"actions": [{"action": "add", "statement": "verify metric conditions", "conditions": ["comparing experiments"], "scope": "global"}]}


def test_dynamic_birth_and_adoption_do_not_resume_author(tmp_path):
    store = EmergentStore(tmp_path / "state.db", EmergentConfig(q_cost_units=100, total_budget_units=1600))
    interaction = store.create_interaction("write an explanation")
    driver = FakeDriver()
    snapshot = EmergentRuntime(store, interaction, driver).run()
    assert snapshot["interaction"]["status"] == "completed"
    assert snapshot["interaction"]["births"] == 1
    assert snapshot["interaction"]["final_result_id"]
    assert [call["loop"] for call in driver.calls[:2]] == ["L1", "L2"]
    first_probe = driver.calls[1]
    assert first_probe["context"]["fresh_probe"] is True
    assert first_probe["context"]["new_results"] == []
    assert first_probe["context"]["local_summary"] == ""
    assert first_probe["memories"] == []
    assert len(snapshot["adoptions"]) == 1
    assert snapshot["loops"][1]["activation_count"] == 1


def test_independent_loop_can_deliver_without_l1_approval(tmp_path):
    class IndependentFinalDriver(FakeDriver):
        def run(self, activation, context, *, memories=None):
            loop = activation["loop"]["id"].rsplit(":", 1)[-1]
            self.calls.append({"loop": loop, "context": context})
            if loop == "L1":
                first = sum(1 for call in self.calls if call["loop"] == "L1") == 1
                result = LoopResult(status="partial", content="A") if first else LoopResult(status="stopped")
                return FakeRun(result, Usage(extra_cost_units=400 if first else 0), "a", Path("o"), Path("e"))
            return FakeRun(LoopResult(status="final", content="B complete"), Usage(extra_cost_units=100), "b", Path("o"), Path("e"))

    store = EmergentStore(tmp_path / "independent.db", EmergentConfig(q_cost_units=100))
    interaction = store.create_interaction("goal")
    snapshot = EmergentRuntime(store, interaction, IndependentFinalDriver()).run()
    assert snapshot["interaction"]["status"] == "completed"
    assert snapshot["interaction"]["births"] == 1
    final = next(row for row in snapshot["results"] if row["id"] == snapshot["interaction"]["final_result_id"])
    assert final["content"] == "B complete"


def test_budget_exhaustion_returns_partial_snapshot(tmp_path):
    class RepeatingDriver(FakeDriver):
        def run(self, activation, context, *, memories=None):
            self.calls.append({"loop": activation["loop"]["id"], "context": context})
            count = len(self.calls)
            return FakeRun(LoopResult(status="partial", content=f"partial {count}"), Usage(extra_cost_units=100), "s", Path("o"), Path("e"))

    store = EmergentStore(tmp_path / "state.db", EmergentConfig(q_cost_units=100, total_budget_units=500, max_births=0))
    interaction = store.create_interaction("never finishes")
    snapshot = EmergentRuntime(store, interaction, RepeatingDriver()).run()
    assert snapshot["interaction"]["status"] == "budget_exhausted"
    assert len(snapshot["results"]) == 5
    assert snapshot["interaction"]["spent"] == 500


def test_fresh_prompt_contains_only_original_material(tmp_path):
    manager = ContextManager(EmergentConfig())
    prompt = manager.build({
        "goal": "original X", "constraints": ["keep X"], "budget_limit": 100,
        "spent": 0, "total_budget": 1600, "fresh_probe": True,
        "local_summary": "must not leak", "new_results": [{"content": "must not leak"}],
        "start_result": None,
    }, result_path=str(tmp_path / "result.json"), memories=[{"statement": "must not leak"}])
    assert "original X" in prompt and "keep X" in prompt
    assert "must not leak" not in prompt
    assert "独立" in prompt


def test_incremental_memory_runs_once_and_supports_correction(tmp_path):
    store = EmergentStore(tmp_path / "state.db", EmergentConfig(q_cost_units=100))
    interaction = store.create_interaction("goal")
    run = store.claim_next(interaction)
    store.settle(run["run_id"], LoopResult(status="final", content="done"), Usage(extra_cost_units=10))
    driver = FakeDriver()
    consolidator = MemoryConsolidator(store, driver)
    first_cursor = consolidator.consolidate(interaction)
    assert driver.memory_calls == 1
    assert store.interaction(interaction)["memory_cursor"] == first_cursor
    assert consolidator.consolidate(interaction) == first_cursor
    assert driver.memory_calls == 1
    memory = store.memories()[0]
    store.add_external_result(interaction, "new evidence after the first consolidation")
    second = consolidator.consolidate(interaction)
    assert second > first_cursor
    store.add_external_result(interaction, "evidence that changes the earlier method")
    store.consolidate_memory(interaction, [{
        "action": "correct", "target_memory_id": memory["id"],
        "statement": "verify metric, dataset and test conditions", "conditions": ["comparing experiments"],
    }])
    memories = store.memories()
    assert next(row for row in memories if row["id"] == memory["id"])["status"] == "corrected"
    assert any(row["supersedes_id"] == memory["id"] and row["status"] == "active" for row in memories)
