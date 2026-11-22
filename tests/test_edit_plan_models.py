import json
from dataclasses import replace

import pytest

from planning.control import DirectorControlV1
from planning.models import EditPlanBaseline, EditPlanScene, EditPlanV1, PlanReviewOverlay
from understanding import AIBaseline, HumanReviewOverlay, SemanticSegment, VideoUnderstandingV1


HOOK = "scene_0b404087-954d-4841-bc7b-aea72d429cd3"
BODY = "scene_d747c585-57d2-4660-bdf3-2c50abe87b0c"
CLOSE = "scene_53465907-4e6c-43c7-bc2a-5f06bd85126d"
FIRST = "seg_2d6ce0d4-2d18-4fb1-bc81-a826df031572"
SECOND = "seg_9cc18bba-42d8-4fe1-a7db-bfe640f04b65"
UNKNOWN = "seg_e89826f9-6fc9-4817-b460-a78424f349b9"


def scene(scene_id=HOOK, **changes):
    values = {
        "scene_id": scene_id,
        "role": "hook",
        "narration": "  看这个动作。 ",
        "target_duration_sec": 4,
        "source_segment_ids": (FIRST,),
        "visual_intent": "Show the grip.",
        "media_strategy": "source",
        "emotion": None,
        "pacing": None,
        "overlay_text": None,
        "stock_query": None,
        "generation_prompt": None,
    }
    return EditPlanScene(**(values | changes))


def understanding(*, removed=(), added=()):
    return VideoUnderstandingV1(
        source_duration_sec=10,
        ai_baseline=AIBaseline(
            global_summary="The demonstration shows two ways to grip the handle.",
            segments=(
                SemanticSegment(FIRST, 0, 4, "First grip.", "Hand from above.", None, None),
                SemanticSegment(SECOND, 4, 8, "Second grip.", "Hand from below.", None, None),
            ),
        ),
        human_review=HumanReviewOverlay(removed_segment_ids=removed, added_segments=added),
    )


def control(media_policy="source_only"):
    return DirectorControlV1(
        creative_goal="Teach a grip.",
        format_preset="info",
        target_duration_sec=10,
        narration_language="zh-CN",
        media_policy=media_policy,
    )


def test_canonical_utf8_round_trip_preserves_review_without_persisting_projection():
    plan = EditPlanV1(
        ai_baseline=EditPlanBaseline((scene(), scene(BODY, role="body"))),
        human_review=PlanReviewOverlay(
            added_scenes=(scene(CLOSE, role="close"),),
            scene_overrides={BODY: {"source_segment_ids": [SECOND, FIRST]}},
            scene_locks={HOOK: {"target_duration_sec": 2}},
            scene_order=(BODY, CLOSE, HOOK),
        ),
    )

    encoded = plan.to_json_bytes()
    decoded = json.loads(encoded)

    assert "看这个动作。".encode("utf-8") in encoded
    assert encoded == (
        json.dumps(decoded, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    assert set(decoded) == {"schema_version", "ai_baseline", "human_review"}
    assert decoded["ai_baseline"]["scenes"][0]["narration"] == "看这个动作。"
    assert decoded["human_review"]["scene_overrides"][BODY]["source_segment_ids"] == [SECOND, FIRST]
    assert EditPlanV1.from_json_bytes(encoded) == plan
    assert EditPlanV1.from_json_bytes(encoded).to_json_bytes() == encoded


@pytest.mark.parametrize(
    "changes",
    [
        {"scene_id": "scene_0b404087-954d-1841-bc7b-aea72d429cd3"},
        {"role": "intro"},
        {"pacing": "  slow"},
        {"visual_intent": "  "},
        {"narration": False},
        {"target_duration_sec": True},
        {"target_duration_sec": float("inf")},
        {"target_duration_sec": float("nan")},
        {"target_duration_sec": 10**500},
        {"target_duration_sec": 0},
        {"source_segment_ids": FIRST},
        {"source_segment_ids": ["seg_invalid"]},
        {"source_segment_ids": [FIRST, FIRST]},
        {"source_segment_ids": []},
        {"media_strategy": "stock"},
        {"media_strategy": "generated", "stock_query": "Hands", "generation_prompt": "Grip"},
        {"stock_query": "Hands"},
    ],
)
def test_scene_rejects_invalid_fields_or_media_combinations(changes):
    with pytest.raises(ValueError):
        scene(**changes)


def test_wire_requires_exact_keys_and_json_arrays():
    valid = EditPlanV1(EditPlanBaseline((scene(),))).to_dict()
    with pytest.raises(ValueError, match="unknown fields"):
        EditPlanV1.from_dict(valid | {"effective_scenes": []})
    with pytest.raises(ValueError, match="schema_version"):
        EditPlanV1.from_dict(valid | {"schema_version": "edit_plan.v2"})
    with pytest.raises(ValueError, match="missing.*scene_order"):
        del valid["human_review"]["scene_order"]
        EditPlanV1.from_dict(valid)
    with pytest.raises(ValueError, match="missing.*stock_query"):
        values = scene().to_dict()
        del values["stock_query"]
        EditPlanScene.from_dict(values)
    with pytest.raises(ValueError, match="source_segment_ids"):
        EditPlanScene.from_dict(scene().to_dict() | {"source_segment_ids": (FIRST,)})


def test_json_rejects_duplicate_object_keys():
    payload = EditPlanV1(EditPlanBaseline((scene(),))).to_json_bytes()
    invalid = payload.replace(b'"pacing":null', b'"pacing":"slow","pacing":null')
    with pytest.raises(ValueError, match="duplicate.*pacing"):
        EditPlanV1.from_json_bytes(invalid)


def test_overlay_field_updates_are_normalized_independently_and_copied():
    references = [SECOND]
    edits = {HOOK: {"media_strategy": "stock", "source_segment_ids": references}}
    review = PlanReviewOverlay(scene_overrides=edits)
    references.append(FIRST)
    edits[HOOK]["media_strategy"] = "generated"

    assert review.scene_overrides[HOOK] == {
        "media_strategy": "stock",
        "source_segment_ids": (SECOND,),
    }
    with pytest.raises(TypeError):
        review.scene_overrides[HOOK]["stock_query"] = "Grip"
    with pytest.raises(TypeError):
        review.scene_overrides[BODY] = {}


def test_projection_keeps_removed_history_and_uses_locks_and_editorial_order():
    plan = EditPlanV1(
        ai_baseline=EditPlanBaseline((scene(), scene(BODY, role="body"))),
        human_review=PlanReviewOverlay(
            removed_scene_ids=(HOOK,),
            added_scenes=(scene(CLOSE, role="close", source_segment_ids=(SECOND,)),),
            scene_overrides={HOOK: {"narration": None}, BODY: {"visual_intent": "  Framing. "}},
            scene_locks={BODY: {"visual_intent": "Framing.", "narration": None}},
            scene_order=(CLOSE, BODY),
        ),
    )

    assert tuple(item.scene_id for item in plan.effective_scenes()) == (CLOSE, BODY)
    assert plan.effective_scenes()[1].narration is None
    assert plan.effective_scenes()[1].visual_intent == "Framing."
    assert plan.human_review.scene_overrides[HOOK]["narration"] is None
    assert plan.ai_baseline.scenes[0].narration == "看这个动作。"
    assert plan.total_duration_sec == 8


@pytest.mark.parametrize(
    "review_fields",
    [
        {"removed_scene_ids": (CLOSE,)},
        {"removed_scene_ids": (HOOK, HOOK)},
        {"added_scenes": ("not a scene",)},
        {"scene_overrides": {CLOSE: {"narration": None}}},
        {"scene_overrides": {HOOK: {"scene_id": CLOSE}}},
        {"scene_locks": {HOOK: {"overlay_text": False}}},
        {"scene_overrides": {HOOK: {"narration": "Yes"}}, "scene_locks": {HOOK: {"narration": "No"}}},
        {"scene_order": (HOOK, CLOSE)},
        {"scene_order": (HOOK, HOOK)},
        {"scene_order": (HOOK,)},
        {"scene_overrides": {HOOK: {"media_strategy": "stock"}}},
        {"removed_scene_ids": (HOOK, BODY)},
    ],
)
def test_plan_rejects_invalid_overlay_and_projection(review_fields):
    with pytest.raises(ValueError):
        EditPlanV1(EditPlanBaseline((scene(), scene(BODY))), PlanReviewOverlay(**review_fields))


def test_plan_rejects_duplicate_scene_ids_across_baseline_and_additions():
    with pytest.raises(ValueError, match="scene IDs"):
        EditPlanV1(EditPlanBaseline((scene(),)), PlanReviewOverlay(added_scenes=(scene(),)))


def test_baseline_and_projection_each_require_source_footage():
    stock = scene(BODY, media_strategy="stock", source_segment_ids=(), stock_query="Grip")
    with pytest.raises(ValueError, match="source footage"):
        EditPlanV1(EditPlanBaseline((stock,)), PlanReviewOverlay(added_scenes=(scene(),)))
    with pytest.raises(ValueError, match="source footage"):
        EditPlanV1(
            EditPlanBaseline((scene(), stock)), PlanReviewOverlay(removed_scene_ids=(HOOK,))
        )


def test_joint_overrides_can_change_media_strategy():
    plan = EditPlanV1(
        EditPlanBaseline((scene(), scene(BODY))),
        PlanReviewOverlay(scene_overrides={BODY: {"media_strategy": "stock", "stock_query": "Grip"}}),
    )
    assert plan.effective_scenes()[1].media_strategy == "stock"
    assert plan.effective_scenes()[1].stock_query == "Grip"
    plan.validate_context(understanding(), control("source_with_supplement"))


@pytest.mark.parametrize("segment_id", [SECOND, UNKNOWN])
@pytest.mark.parametrize("reference_in", ["baseline", "effective"])
def test_context_rejects_removed_and_unknown_segment_references(segment_id, reference_in):
    baseline = EditPlanBaseline((scene(), scene(BODY)))
    if reference_in == "baseline":
        baseline = EditPlanBaseline((baseline.scenes[0], replace(
            baseline.scenes[1], source_segment_ids=(segment_id,)
        )))
        review = PlanReviewOverlay(removed_scene_ids=(BODY,))
    else:
        review = PlanReviewOverlay(scene_overrides={BODY: {"source_segment_ids": [segment_id]}})
    plan = EditPlanV1(baseline, review)

    with pytest.raises(ValueError, match="source_segment_ids"):
        plan.validate_context(understanding(removed=(SECOND,)), control())


@pytest.mark.parametrize("supplement_in", ["baseline", "effective"])
def test_context_checks_media_policy_for_both_plan_versions(supplement_in):
    generated = scene(BODY, media_strategy="generated", generation_prompt="Show a grip.")
    if supplement_in == "baseline":
        baseline = EditPlanBaseline((scene(), generated))
        review = PlanReviewOverlay(removed_scene_ids=(BODY,))
    else:
        baseline = EditPlanBaseline((scene(),))
        review = PlanReviewOverlay(added_scenes=(generated,))
    plan = EditPlanV1(baseline, review)

    with pytest.raises(ValueError, match="media_policy"):
        plan.validate_context(understanding(), control())
    plan.validate_context(understanding(), control("source_with_supplement"))


def test_context_accepts_added_understanding_segments_and_editorial_duration():
    added = SemanticSegment(UNKNOWN, 4, 8, "Reviewed grip.", "Hand from side.", None, None)
    plan = EditPlanV1(EditPlanBaseline((scene(source_segment_ids=(UNKNOWN, FIRST)),)))

    plan.validate_context(understanding(removed=(SECOND,), added=(added,)), control())
