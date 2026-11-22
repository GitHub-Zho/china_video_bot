from dataclasses import replace

import pytest

from planning.models import EditPlanBaseline, EditPlanScene, EditPlanV1
from planning.review import EditPlanDraft


SCENES = tuple(f"scene_{index:08d}-954d-4841-bc7b-aea72d429cd3" for index in range(1, 8))
A, B, C, LEFT, RIGHT, MERGED, ADDED = SCENES
SEGMENT = "seg_2d6ce0d4-2d18-4fb1-bc81-a826df031572"


def scene(scene_id):
    return EditPlanScene(
        scene_id=scene_id,
        role="body",
        narration="Baseline narration.",
        target_duration_sec=4,
        source_segment_ids=(SEGMENT,),
        visual_intent="Show the grip.",
        media_strategy="source",
        emotion=None,
        pacing=None,
        overlay_text=None,
        stock_query=None,
        generation_prompt=None,
    )


def plan(*ids):
    return EditPlanV1(EditPlanBaseline(tuple(scene(scene_id) for scene_id in ids)))


def effective_ids(payload):
    return tuple(item.scene_id for item in payload.effective_scenes())


def test_locked_edit_updates_snapshot_and_clear_override_preserves_lock():
    original = plan(A)
    draft = EditPlanDraft.from_payload(original)

    draft.lock_field(A, "narration").set_scene_field(A, "narration", "  New narration.  ")

    reviewed = draft.to_payload()
    assert reviewed.human_review.scene_overrides[A] == {"narration": "New narration."}
    assert reviewed.human_review.scene_locks[A] == {"narration": "New narration."}
    assert reviewed.ai_baseline is original.ai_baseline
    assert not original.human_review.scene_locks

    draft.clear_override(A, "narration")
    assert draft.to_payload().effective_scenes()[0].narration == "New narration."

    draft.unlock_field(A, "narration")
    assert draft.to_payload().effective_scenes()[0].narration == "Baseline narration."


def test_field_edits_can_hold_incomplete_scene_until_save():
    draft = EditPlanDraft.from_payload(plan(A, B))

    draft.set_scene_field(B, "media_strategy", "stock").lock_field(B, "media_strategy")
    with pytest.raises(ValueError, match="stock_query"):
        draft.to_payload()
    draft.set_scene_fields(B, stock_query="  Grip close-up. ", source_segment_ids=[])

    reviewed = draft.to_payload()
    assert reviewed.effective_scenes()[1].stock_query == "Grip close-up."
    assert reviewed.effective_scenes()[1].source_segment_ids == ()
    assert reviewed.human_review.scene_locks[B]["media_strategy"] == "stock"


def test_combined_field_edit_rejects_invalid_field_without_applying_any_changes():
    original = plan(A)
    draft = EditPlanDraft.from_payload(original)

    with pytest.raises(ValueError, match="target_duration_sec"):
        draft.set_scene_fields(A, narration="Changed.", target_duration_sec=True)

    assert draft.to_payload() == original


def test_split_and_merge_preserve_review_history_and_replacement_positions():
    original = plan(A, B, C)
    draft = EditPlanDraft.from_payload(original)
    draft.set_scene_field(B, "narration", "Keep this for restoration.")
    draft.lock_field(B, "narration")
    draft.reorder_scenes((C, B, A))

    left = replace(scene(LEFT), role="hook")
    right = replace(scene(RIGHT), role="cta", narration=None)
    draft.split_scene(B, left, right)
    split = draft.to_payload()

    assert effective_ids(split) == (C, LEFT, RIGHT, A)
    assert split.human_review.removed_scene_ids == (B,)
    assert split.human_review.added_scenes == (left, right)
    assert split.ai_baseline is original.ai_baseline

    draft.set_scene_field(LEFT, "narration", "Temporary addition.")
    draft.lock_field(LEFT, "narration")
    merged = replace(scene(MERGED), target_duration_sec=3)
    draft.merge_scenes((C, LEFT, RIGHT), merged)
    edited = draft.to_payload()

    assert effective_ids(edited) == (MERGED, A)
    assert edited.human_review.removed_scene_ids == (B, C)
    assert edited.human_review.added_scenes == (merged,)
    assert edited.human_review.scene_overrides == {B: {"narration": "Keep this for restoration."}}
    assert edited.human_review.scene_locks == {B: {"narration": "Keep this for restoration."}}

    draft.restore_scene(B)
    restored = draft.to_payload()
    assert effective_ids(restored) == (MERGED, A, B)
    assert restored.effective_scenes()[-1].narration == "Keep this for restoration."
    assert restored.ai_baseline is original.ai_baseline


def test_structural_edits_maintain_custom_order_and_remove_added_edits():
    draft = EditPlanDraft.from_payload(plan(A, B))
    draft.reorder_scenes((B, A)).add_scene(scene(ADDED))
    draft.set_scene_field(ADDED, "narration", "Temporary.").lock_field(ADDED, "narration")
    assert effective_ids(draft.to_payload()) == (B, A, ADDED)

    draft.remove_scene(ADDED).remove_scene(B).restore_scene(B)

    reviewed = draft.to_payload()
    assert reviewed.human_review.scene_order == (A, B)
    assert not reviewed.human_review.scene_overrides
    assert not reviewed.human_review.scene_locks
    assert not reviewed.human_review.added_scenes


def test_failed_structure_operations_preserve_the_working_draft():
    original = plan(A, B, C)
    draft = EditPlanDraft.from_payload(original)

    with pytest.raises(ValueError, match="permutation"):
        draft.reorder_scenes((A, A, C))
    with pytest.raises(ValueError, match="consecutive"):
        draft.merge_scenes((A, C), scene(MERGED))
    with pytest.raises(ValueError, match="new"):
        draft.split_scene(B, scene(B), scene(RIGHT))
    with pytest.raises(ValueError, match="new"):
        draft.split_scene(B, scene(LEFT), scene(LEFT))

    assert draft.to_payload() == original


def test_adopted_replacement_ids_cannot_reuse_an_identity_removed_in_this_draft():
    draft = EditPlanDraft.from_payload(plan(A, B))
    draft.add_scene(scene(ADDED)).remove_scene(ADDED)
    draft.remove_scene(B)

    with pytest.raises(ValueError, match="new"):
        draft.split_scene(A, scene(ADDED), scene(LEFT))
    with pytest.raises(ValueError, match="new"):
        draft.split_scene(A, scene(B), scene(LEFT))

    draft.split_scene(A, scene(LEFT), scene(RIGHT))
    assert effective_ids(draft.to_payload()) == (LEFT, RIGHT)


def test_draft_can_temporarily_have_no_source_scene():
    draft = EditPlanDraft.from_payload(plan(A)).remove_scene(A)
    with pytest.raises(ValueError, match="source footage"):
        draft.to_payload()

    draft.add_scene(scene(ADDED))

    assert effective_ids(draft.to_payload()) == (ADDED,)
