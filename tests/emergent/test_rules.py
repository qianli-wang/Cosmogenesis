from __future__ import annotations

import threading

import pytest

from emergent.config import EmergentConfig
from emergent.models import LoopResult, Usage
from emergent.store import EmergentStore


def make_store(tmp_path, **overrides):
    options = {"q_cost_units": 100, "total_budget_units": 1600, **overrides}
    config = EmergentConfig(**options)
    return EmergentStore(tmp_path / "emergent.db", config)


def submit(store, interaction, loop="L1", *, cost=100, content="A", status="partial", refs=None, conditions=None):
    run = store.claim_next(interaction, loop)
    assert run is not None, f"{loop} is not runnable: {store.interaction(interaction)} {store.loops(interaction)}"
    result = LoopResult(
        status=status,
        content=content,
        summary=content[:100],
        references=refs or [],
        conditions=conditions or [],
        evidence=[{"source": "test", "locator": content}],
    )
    outcome = store.settle(run["run_id"], result, Usage(extra_cost_units=cost), session_id=f"session-{loop}")
    return run, outcome


def result_id(store, interaction, content):
    return next(row["id"] for row in store.results(interaction) if row["content"] == content)


def test_only_a_still_births_l2_at_4q(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    for index in range(3):
        _, outcome = submit(store, interaction, cost=100, content=f"A{index}")
        assert outcome["born_loop_id"] is None
    _, outcome = submit(store, interaction, cost=100, content="A4")
    assert outcome["born_loop_id"].endswith(":L2")
    assert store.loops(interaction)[0]["solo_cost"] == 0
    assert store.interaction(interaction)["births"] == 1


def test_timely_final_never_forks_even_at_threshold(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    _, outcome = submit(store, interaction, cost=400, content="complete", status="final")
    assert outcome["status"] == "completed"
    assert outcome["born_loop_id"] is None
    assert store.interaction(interaction)["births"] == 0


def test_seeing_a_summary_without_adoption_does_not_reset(tmp_path):
    store = make_store(tmp_path, max_births=1)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="A")
    submit(store, interaction, "L2", cost=100, content="B")
    run = store.claim_next(interaction, "L1")
    assert [item["content"] for item in run["deliveries"]] == ["B"]
    store.settle(run["run_id"], LoopResult(status="partial", content="A extended without B"), Usage(extra_cost_units=400))
    assert store.loops(interaction)[0]["solo_cost"] == 400
    assert store.export_snapshot(interaction)["adoptions"] == []


def test_actual_adoption_resets_and_prevents_birth(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="A")
    submit(store, interaction, "L2", cost=100, content="B")
    b = result_id(store, interaction, "B")
    _, outcome = submit(store, interaction, cost=100, content="A+B new version", refs=[b])
    assert outcome["adopted"] is True
    assert outcome["born_loop_id"] is None
    assert store.loops(interaction)[0]["solo_cost"] == 0


def test_adoption_records_contribution_without_resuming_author(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="A")
    submit(store, interaction, "L2", cost=100, content="B")
    b = result_id(store, interaction, "B")
    assert store.loops(interaction)[1]["status"] == "paused"
    submit(store, interaction, cost=100, content="use B once", refs=[b])
    assert store.loops(interaction)[1]["status"] == "paused"
    submit(store, interaction, cost=100, content="use B in another version", refs=[b])
    snapshot = store.export_snapshot(interaction)
    assert len(snapshot["adoptions"]) == 1
    assert [row for row in snapshot["results"] if row["id"] == b][0]["resume_consumed"] == 0


def test_probe_cost_does_not_earn_its_own_birth_credit(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="A")
    submit(store, interaction, "L2", cost=100, content="B")
    loop = store.loops(interaction)[1]
    assert loop["spent"] == 100
    assert loop["solo_cost"] == 0
    assert loop["status"] == "paused"


def test_duplicate_probe_releases_context(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="same result")
    _, outcome = submit(store, interaction, "L2", cost=100, content="  SAME\n RESULT ")
    assert outcome["result_id"] is None
    assert store.loops(interaction)[1]["status"] == "stopped"
    assert "duplicate" in store.loops(interaction)[1]["end_reason"]


def test_different_conditions_are_not_duplicates(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("compare")
    submit(store, interaction, cost=100, content="90%", conditions=["dataset=test-1"])
    _, outcome = submit(store, interaction, cost=100, content="90%", conditions=["dataset=test-2"])
    assert outcome["result_id"] is not None


def test_no_concurrency_preserves_one_opportunity_without_stacking(tmp_path):
    store = make_store(tmp_path, max_concurrency=1)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="A")
    submit(store, interaction, cost=0, content="A next")
    loop = store.loops(interaction)[0]
    assert loop["solo_cost"] == 400
    assert store.interaction(interaction)["births"] == 0


def test_birth_requires_two_q_remaining(tmp_path):
    store = make_store(tmp_path, total_budget_units=500)
    interaction = store.create_interaction("solve")
    _, outcome = submit(store, interaction, cost=400, content="A")
    assert outcome["born_loop_id"] is None
    assert store.interaction(interaction)["remaining_budget"] == 100


def test_birth_quota_is_not_returned_on_exit(tmp_path):
    store = make_store(tmp_path, max_births=1)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="A")
    submit(store, interaction, "L2", cost=100, content="A", status="partial")
    assert store.loops(interaction)[1]["status"] == "stopped"
    _, outcome = submit(store, interaction, cost=400, content="A newer")
    assert outcome["born_loop_id"] is None
    assert store.interaction(interaction)["births"] == 1


def test_l2_can_trigger_l3_after_evidence_based_resume(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="A")
    run = store.claim_next(interaction, "L2")
    b_result = LoopResult(
        status="partial", content="B", missing=[{"gap_id": "g", "description": "missing evidence"}],
        workpaper={"total_units": 2, "remaining_units": 0, "review_units": 1},
    )
    store.settle(run["run_id"], b_result, Usage(extra_cost_units=100))
    b = result_id(store, interaction, "B")
    submit(store, interaction, cost=100, content="A+B", refs=[b])
    assert store.loops(interaction)[1]["status"] == "paused"
    store.publish_material(
        interaction, material_id="new", version="v1", content="gap evidence",
        change_kind="gap_filled", affects=["root"], fills_gaps=["g"],
    )
    assert store.loops(interaction)[1]["status"] == "ready"
    for index in range(4):
        _, outcome = submit(store, interaction, "L2", cost=100, content=f"B extension {index}")
    assert outcome["born_loop_id"].endswith(":L3")
    assert store.loops(interaction)[2]["start_kind"] == "original"


def test_total_budget_exhaustion_stops_all_loops(tmp_path):
    store = make_store(tmp_path, total_budget_units=500)
    interaction = store.create_interaction("solve")
    _, outcome = submit(store, interaction, cost=500, content="last partial")
    assert outcome["status"] == "budget_exhausted"
    assert store.interaction(interaction)["remaining_budget"] == 0
    assert all(loop["status"] == "stopped" for loop in store.loops(interaction))


def test_external_new_result_can_reset_counter(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=300, content="A")
    external = store.add_external_result(interaction, "new external evidence")
    _, outcome = submit(store, interaction, cost=100, content="A corrected", refs=[external])
    assert outcome["adopted"] is True
    assert store.loops(interaction)[0]["solo_cost"] == 0


def test_fresh_probe_retry_remains_isolated_from_other_routes(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("original X", constraints=["must keep X"])
    submit(store, interaction, cost=400, content="private A draft")
    run = store.claim_next(interaction, "L2")
    store.fail(run["run_id"], "synthetic retry")
    retry = store.claim_next(interaction, "L2")
    context = store.context(retry["run_id"])
    assert context["fresh_probe"] is True
    assert context["new_results"] == []
    assert context["local_summary"] == ""
    assert context["goal"] == "original X"
    assert context["constraints"] == ["must keep X"]


def test_submission_event_can_only_settle_once(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    run = store.claim_next(interaction)
    errors = []

    def settle_once():
        try:
            store.settle(run["run_id"], LoopResult(status="partial", content="A"), Usage(extra_cost_units=100))
        except ValueError as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=settle_once) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(errors) == 1
    assert store.interaction(interaction)["spent"] == 100
    assert len([e for e in store.events(interaction) if e["kind"] == "submission"]) == 1


def test_interrupted_run_recovers_without_double_settlement(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    run = store.claim_next(interaction)
    assert store.recover_interrupted() == 1
    with pytest.raises(ValueError):
        store.settle(run["run_id"], LoopResult(status="final", content="too late"), Usage(extra_cost_units=100))
    retry = store.claim_next(interaction, "L1")
    assert retry is not None
    assert retry["run_id"] != run["run_id"]


def test_unadopted_results_survive_without_consuming_a_run_slot(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=400, content="A")
    submit(store, interaction, "L2", cost=100, content="unused B")
    submit(store, interaction, cost=0, content="A final", status="final")
    snapshot = store.export_snapshot(interaction)
    assert any(row["content"] == "unused B" for row in snapshot["results"])
    assert store.loops(interaction)[1]["status"] == "stopped"


def test_multiple_interactions_share_db_without_loop_id_collisions(tmp_path):
    store = make_store(tmp_path)
    first = store.create_interaction("first")
    second = store.create_interaction("second")
    first_loop = store.loops(first)[0]["id"]
    second_loop = store.loops(second)[0]["id"]
    assert first_loop != second_loop
    submit(store, first, content="first done", status="final", cost=0)
    assert store.interaction(first)["status"] == "completed"
    assert store.interaction(second)["status"] == "running"
    assert store.claim_next(second, "L1")["loop"]["id"] == second_loop


def test_activation_limit_stops_instead_of_idle_spinning(tmp_path):
    store = make_store(tmp_path, max_normal_activations=1, max_births=0)
    interaction = store.create_interaction("solve")
    submit(store, interaction, cost=100, content="only activation")
    assert store.claim_next(interaction) is None
    assert store.interaction(interaction)["status"] == "stopped"
    assert store.loops(interaction)[0]["status"] == "stopped"


def test_global_capacity_defers_one_birth_until_next_submission(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("solve")
    run = store.claim_next(interaction)
    outcome = store.settle(
        run["run_id"], LoopResult(status="partial", content="A"),
        Usage(extra_cost_units=400), can_birth=False,
    )
    assert outcome["born_loop_id"] is None
    assert store.loops(interaction)[0]["solo_cost"] == 400
    _, outcome = submit(store, interaction, cost=0, content="A after capacity release")
    assert outcome["born_loop_id"].endswith(":L2")


def test_4q_still_births_without_any_material_change(tmp_path):
    store = make_store(tmp_path)
    interaction = store.create_interaction("single-view reasoning")
    for index in range(4):
        _, outcome = submit(store, interaction, cost=100, content=f"single view {index}")
    assert outcome["born_loop_id"].endswith(":L2")
    loop = store.loops(interaction)[1]
    assert loop["start_kind"] == "original"
    assert loop["start_result_id"] is None
    run = store.claim_next(interaction, "L2")
    context = store.context(run["run_id"])
    assert context["fresh_probe"] is True
    assert context["new_results"] == []
    assert context["materials"] == []
