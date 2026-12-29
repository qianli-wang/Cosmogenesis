from __future__ import annotations

from emergent.config import EmergentConfig
from emergent.evidence import select_context, workpaper_savings
from emergent.models import LoopResult, Usage
from emergent.store import EmergentStore


def store_for(tmp_path, **overrides):
    return EmergentStore(tmp_path / "v5.db", EmergentConfig(q_cost_units=100, total_budget_units=1600, **overrides))


def submit(store, interaction, loop="L1", result=None, cost=100):
    run = store.claim_next(interaction, loop)
    assert run is not None, store.loops(interaction)
    outcome = store.settle(run["run_id"], result or LoopResult(status="partial", content="new"), Usage(extra_cost_units=cost))
    return run, outcome


def conflict_birth(store, interaction):
    return store.publish_material(
        interaction, material_id="home", version="v1-footnote",
        content="首页 100单/5件与300/9件；附注：300是进店人次", change_kind="conflict",
        affects=["root"], source="appendix",
    )


def test_same_1q_repeat_has_zero_reaction_but_conflict_births_l2(tmp_path):
    store = store_for(tmp_path)
    interaction = store.create_interaction("判断投诉率并写说明")
    submit(store, interaction, result=LoopResult(
        status="partial", content="每百单从5降至3", judgment_key="root",
        depends_on=[{"material_id": "home", "version": "v1"}],
    ), cost=100)
    duplicate = store.publish_material(
        interaction, material_id="home", version="v1", content="100 单 5 件；300 单 9 件",
        change_kind="supplement", affects=["root"],
    )
    assert duplicate[0]["action"] == "none"
    assert store.interaction(interaction)["births"] == 0
    reactions = conflict_birth(store, interaction)
    assert reactions[0]["action"] == "birth"
    assert reactions[0]["loop_id"].endswith(":L2")
    assert store.interaction(interaction)["births"] == 1
    assert store.results(interaction)[0]["validity"] == "pending_review"
    run = store.claim_next(interaction, "L2")
    context = store.context(run["run_id"])
    assert context["fresh_probe"] is True
    assert context["new_results"] == []
    assert context["materials"][0]["material_id"] == "home"


def test_adoption_records_contribution_but_does_not_resume_author(tmp_path):
    store = store_for(tmp_path)
    interaction = store.create_interaction("食堂周报")
    submit(store, interaction, result=LoopResult(status="partial", content="下降", depends_on=[{"material_id": "home", "version": "v1"}]))
    conflict_birth(store, interaction)
    run = store.claim_next(interaction, "L2")
    a = LoopResult(status="partial", content="投诉总数增加4件", judgment_key="complaint-total")
    b = LoopResult(status="partial", content="第二周缺周日订单", judgment_key="week2-orders")
    outcome = store.settle(run["run_id"], LoopResult(status="partial", content="阅读成果", related_results=[a, b]), Usage(extra_cost_units=100))
    assert len(outcome["result_ids"]) == 3
    a_id = next(row["id"] for row in store.results(interaction) if row["content"] == "投诉总数增加4件")
    submit(store, interaction, result=LoopResult(status="partial", content="说明采用投诉总数", references=[a_id]))
    assert store.loops(interaction)[1]["status"] == "paused"
    assert len(store.export_snapshot(interaction)["adoptions"]) == 1


def test_unadopted_gap_and_workpaper_resume_l2_on_material_change(tmp_path):
    store = store_for(tmp_path)
    interaction = store.create_interaction("食堂周报")
    submit(store, interaction, result=LoopResult(status="partial", content="下降", depends_on=[{"material_id": "home", "version": "v1"}]))
    conflict_birth(store, interaction)
    run = store.claim_next(interaction, "L2")
    result = LoopResult(
        status="partial", content="A与B", judgment_key="week2-orders",
        missing=[{"gap_id": "sunday-orders", "description": "第二周日订单数"}],
        depends_on=[{"material_id": "daily-six-days", "version": "v1"}],
        workpaper={
            "id": "daily-worksheet", "content": "逐日核对底稿", "total_units": 7,
            "remaining_units": 1, "review_units": 1, "valid_units": 7,
            "depends_on": [{"material_id": "daily-six-days", "version": "v1"}],
            "shared": False, "separable": True,
        },
    )
    store.settle(run["run_id"], result, Usage(extra_cost_units=100))
    assert store.loops(interaction)[1]["status"] == "paused"
    reactions = store.publish_material(
        interaction, material_id="sunday", version="v1", content="周日30单；前六天仍有效",
        change_kind="gap_filled", affects=["week2-orders"], fills_gaps=["sunday-orders"],
    )
    assert reactions[0]["action"] == "reuse"
    assert reactions[0]["loop_id"].endswith(":L2")
    assert reactions[0]["savings"] == 5
    resumed = store.claim_next(interaction, "L2")
    context = store.context(resumed["run_id"])
    assert context["workpaper"]["id"] == "daily-worksheet"
    assert context["workpaper"]["remaining_units"] == 1
    assert store.interaction(interaction)["births"] == 1
    assert store.review_opportunities(interaction)[-1]["status"] == "allocated"


def test_invalidated_workpaper_creates_l3_instead_of_reusing_author(tmp_path):
    store = store_for(tmp_path)
    interaction = store.create_interaction("食堂周报")
    submit(store, interaction, result=LoopResult(status="partial", content="下降", depends_on=[{"material_id": "home", "version": "v1"}]))
    conflict_birth(store, interaction)
    run = store.claim_next(interaction, "L2")
    result = LoopResult(
        status="partial", content="缺订单", judgment_key="week2-orders",
        depends_on=[{"material_id": "daily-six-days", "version": "v1"}],
        workpaper={"total_units": 7, "remaining_units": 1, "review_units": 1,
                   "depends_on": [{"material_id": "daily-six-days", "version": "v1"}], "separable": False},
    )
    store.settle(run["run_id"], result, Usage(extra_cost_units=100))
    reactions = store.publish_material(
        interaction, material_id="daily-seven-days", version="v2", content="撤销旧底稿并给出全新七天明细",
        change_kind="correction", affects=["week2-orders"],
        invalidates=["daily-six-days", "home"], requires_independent=True,
    )
    assert reactions[0]["action"] == "birth"
    assert reactions[0]["loop_id"].endswith(":L3")
    assert store.loops(interaction)[1]["status"] == "paused"


def test_no_budget_defers_unreviewed_change_without_marking_processed(tmp_path):
    store = store_for(tmp_path, max_births=0)
    interaction = store.create_interaction("材料阅读")
    submit(store, interaction, result=LoopResult(status="partial", content="A", depends_on=[{"material_id": "home", "version": "v1"}]))
    reaction = conflict_birth(store, interaction)[0]
    assert reaction["action"] == "deferred"
    review = store.review_opportunities(interaction)[0]
    assert review["status"] == "deferred"
    assert review["processed_at"] is None


def test_external_event_can_wake_zero_one_or_many_without_birth(tmp_path):
    store = store_for(tmp_path)
    interaction = store.create_interaction("等待材料")
    run = store.claim_next(interaction)
    store.settle(run["run_id"], LoopResult(status="waiting", wait={"event_kinds": ["material.corrected"], "source": "editor"}), Usage())
    assert store.interaction(interaction)["status"] == "running"
    store.add_external_result(interaction, "无关事件", event_kind="material.other", source="editor")
    assert store.loops(interaction)[0]["status"] == "waiting"
    store.add_external_result(interaction, "勘误已到", event_kind="material.corrected", source="editor")
    assert store.loops(interaction)[0]["status"] == "ready"
    assert store.interaction(interaction)["births"] == 0


def test_workpaper_value_is_numeric_and_author_neutral():
    paper = {"total_units": 7, "remaining_units": 1, "review_units": 1, "depends_on": [{"material_id": "old"}]}
    assert workpaper_savings(paper, set()) == 5
    assert workpaper_savings(paper, {"old"}) == 0
    candidates = [
        {"id": "Z-author", "status": "paused", "depends_on": [], "workpaper": paper},
        {"id": "A-author", "status": "paused", "depends_on": [], "workpaper": paper},
    ]
    first = select_context(candidates, invalidated_materials=set(), independent=False)
    swapped = select_context(list(reversed(candidates)), invalidated_materials=set(), independent=False)
    assert first["savings"] == swapped["savings"] == 5


def test_offline_manifest_initial_material_is_quiet_and_change_is_processed_once(tmp_path):
    import json
    from emergent.offline import OfflineMaterialPackage

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"materials": [{"id": "home", "version": "v1", "content": "首页"}]}), encoding="utf-8")
    source = OfflineMaterialPackage(manifest)
    store = store_for(tmp_path)
    interaction = store.create_interaction("阅读")
    for change in source.poll():
        store.publish_material(interaction, **change)
    assert store.interaction(interaction)["births"] == 0
    assert source.poll() == []
    submit(store, interaction, result=LoopResult(
        status="partial", content="依赖首页", depends_on=[{"material_id": "home", "version": "v1"}],
    ), cost=0)
    manifest.write_text(json.dumps({"materials": [{"id": "home", "version": "v2", "content": "附页冲突", "change_kind": "conflict"}]}), encoding="utf-8")
    changes = source.poll()
    assert len(changes) == 1 and changes[0]["change_kind"] == "conflict"
    reaction = store.publish_material(interaction, **changes[0])[0]
    assert reaction["action"] == "birth"
    assert source.poll() == []


def test_paused_only_interaction_stays_alive_for_future_material(tmp_path):
    store = store_for(tmp_path)
    interaction = store.create_interaction("等待后续证据")
    submit(store, interaction, result=LoopResult(status="partial", content="A"), cost=400)
    submit(store, interaction, "L2", result=LoopResult(status="partial", content="B"), cost=100)
    submit(store, interaction, result=LoopResult(status="stopped"), cost=0)
    assert [loop["status"] for loop in store.loops(interaction)] == ["stopped", "paused"]
    assert store.interaction(interaction)["status"] == "running"
    reaction = store.publish_material(
        interaction, material_id="new-evidence", version="v1", content="补充证据",
        change_kind="gap_filled", affects=["root"],
    )[0]
    assert reaction["action"] in {"reuse", "birth"}
    assert store.interaction(interaction)["status"] == "running"
