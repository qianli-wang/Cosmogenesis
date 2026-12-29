from __future__ import annotations

from pathlib import Path

from emergent.config import EmergentConfig
from emergent.models import LoopResult, Usage
from emergent.runtime import EmergentRuntime
from emergent.store import EmergentStore
from emergent.validation import FinalDecision

from test_runtime import FakeDriver, FakeRun


def test_rejected_final_does_not_complete_and_still_allows_4q_birth(tmp_path):
    store = EmergentStore(tmp_path / "state.db", EmergentConfig(q_cost_units=100))
    interaction = store.create_interaction("goal")
    run = store.claim_next(interaction)
    outcome = store.settle(
        run["run_id"], LoopResult(status="final", content="wrong final"),
        Usage(extra_cost_units=400), final_accepted=False,
        final_feedback="外部验证拒绝该答案",
    )
    assert outcome["status"] == "running"
    assert outcome["born_loop_id"].endswith(":L2")
    assert store.interaction(interaction)["final_result_id"] is None
    rejected = next(row for row in store.results(interaction) if row["content"] == "wrong final")
    assert rejected["status"] == "rejected"
    assert any(row["content"] == "外部验证拒绝该答案" for row in store.results(interaction))


def test_retry_then_accept_never_marks_temporary_failure_as_complete(tmp_path):
    class FinalDriver(FakeDriver):
        def run(self, activation, context, *, memories=None):
            self.calls.append({"context": context})
            return FakeRun(LoopResult(status="final", content="answer"), Usage(extra_cost_units=10), "session", Path("o"), Path("e"))

    decisions = iter([FinalDecision.retry("gateway unavailable"), FinalDecision.accept()])
    store = EmergentStore(tmp_path / "state.db", EmergentConfig(q_cost_units=100))
    interaction = store.create_interaction("goal")
    snapshot = EmergentRuntime(store, interaction, FinalDriver(), final_validator=lambda *_: next(decisions)).run()
    assert snapshot["interaction"]["status"] == "completed"
    assert len(snapshot["runs"]) == 2
    assert snapshot["runs"][0]["status"] == "failed"
    assert snapshot["runs"][1]["status"] == "settled"
    assert snapshot["interaction"]["spent"] == 20


def test_evidence_guard_rejects_stale_or_conflicted_final(tmp_path):
    store = EmergentStore(tmp_path / "state.db", EmergentConfig(q_cost_units=100))
    interaction = store.create_interaction("goal")
    store.publish_material(
        interaction, material_id="table", version="v2", content="更正 v1 数据",
        change_kind="correction", affects=["root"], invalidates=["table"],
    )
    stale = LoopResult(status="final", content="old", depends_on=[{"material_id": "table", "version": "v1"}])
    current = LoopResult(status="final", content="new", depends_on=[{"material_id": "table", "version": "v2"}])
    assert "已失效" in store.final_evidence_problem(interaction, stale)
    assert store.final_evidence_problem(interaction, current) is None
