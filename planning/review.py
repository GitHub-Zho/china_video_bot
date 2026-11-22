"""Typed review operations over an immutable AI edit-plan baseline."""

from __future__ import annotations

from collections.abc import Iterable

from .models import (
    EDITABLE_SCENE_FIELDS,
    EditPlanScene,
    EditPlanV1,
    PlanReviewOverlay,
    normalize_scene_field,
)


class EditPlanDraft:
    """Review a plan in memory and validate the complete result on conversion."""

    def __init__(self, base: EditPlanV1) -> None:
        if not isinstance(base, EditPlanV1):
            raise ValueError("base must be an EditPlanV1")
        self._baseline = base.ai_baseline
        self._baseline_scenes = {scene.scene_id: scene for scene in self._baseline.scenes}
        review = base.human_review
        self._removed_scene_ids = list(review.removed_scene_ids)
        self._added_scenes = {scene.scene_id: scene for scene in review.added_scenes}
        self._used_scene_ids = set(self._baseline_scenes) | set(self._added_scenes)
        self._overrides = {
            scene_id: dict(edits) for scene_id, edits in review.scene_overrides.items()
        }
        self._locks = {
            scene_id: dict(edits) for scene_id, edits in review.scene_locks.items()
        }
        self._scene_order = review.scene_order

    @classmethod
    def from_payload(cls, payload: EditPlanV1) -> EditPlanDraft:
        return cls(payload)

    def to_payload(self) -> EditPlanV1:
        return EditPlanV1(
            self._baseline,
            PlanReviewOverlay(
                removed_scene_ids=tuple(self._removed_scene_ids),
                added_scenes=tuple(self._added_scenes.values()),
                scene_overrides=self._overrides,
                scene_locks=self._locks,
                scene_order=self._scene_order,
            ),
        )

    def _require_visible_scene(self, scene_id: str) -> EditPlanScene:
        if isinstance(scene_id, str) and scene_id not in self._removed_scene_ids:
            scene = self._baseline_scenes.get(scene_id) or self._added_scenes.get(scene_id)
            if scene is not None:
                return scene
        raise ValueError(f"operation requires an effective scene: {scene_id}")

    def _visible_ids(self) -> tuple[str, ...]:
        if self._scene_order is not None:
            return self._scene_order
        removed = set(self._removed_scene_ids)
        return tuple(scene_id for scene_id in self._baseline_scenes if scene_id not in removed) + tuple(
            self._added_scenes
        )

    @staticmethod
    def _require_editable(field_name: str) -> None:
        if field_name not in EDITABLE_SCENE_FIELDS:
            raise ValueError(f"field is not reviewable: {field_name}")

    def set_scene_fields(self, scene_id: str, /, **changes: object) -> EditPlanDraft:
        self._require_visible_scene(scene_id)
        for name in changes:
            self._require_editable(name)
        normalized = {name: normalize_scene_field(name, value) for name, value in changes.items()}
        if normalized:
            self._overrides.setdefault(scene_id, {}).update(normalized)
            locked = self._locks.get(scene_id, {})
            for name in locked.keys() & normalized.keys():
                locked[name] = normalized[name]
        return self

    def set_scene_field(self, scene_id: str, field_name: str, value: object) -> EditPlanDraft:
        return self.set_scene_fields(scene_id, **{field_name: value})

    def clear_override(self, scene_id: str, field_name: str) -> EditPlanDraft:
        self._require_visible_scene(scene_id)
        self._require_editable(field_name)
        self._clear_field(self._overrides, scene_id, field_name)
        return self

    @staticmethod
    def _clear_field(
        review_map: dict[str, dict[str, object]], scene_id: str, field_name: str
    ) -> None:
        edits = review_map.get(scene_id)
        if edits is not None:
            edits.pop(field_name, None)
            if not edits:
                del review_map[scene_id]

    def lock_field(self, scene_id: str, field_name: str) -> EditPlanDraft:
        scene = self._require_visible_scene(scene_id)
        self._require_editable(field_name)
        locks = self._locks.setdefault(scene_id, {})
        if field_name not in locks:
            overrides = self._overrides.get(scene_id, {})
            locks[field_name] = overrides.get(field_name, getattr(scene, field_name))
        return self

    def unlock_field(self, scene_id: str, field_name: str) -> EditPlanDraft:
        self._require_visible_scene(scene_id)
        self._require_editable(field_name)
        self._clear_field(self._locks, scene_id, field_name)
        return self

    def _require_new_scenes(self, scenes: tuple[EditPlanScene, ...]) -> tuple[str, ...]:
        if any(not isinstance(scene, EditPlanScene) for scene in scenes):
            raise ValueError("addition and replacement require complete EditPlanScene values")
        ids = tuple(scene.scene_id for scene in scenes)
        if len(set(ids)) != len(ids) or self._used_scene_ids.intersection(ids):
            raise ValueError("addition and replacement require distinct new scene IDs")
        return ids

    def add_scene(self, scene: EditPlanScene) -> EditPlanDraft:
        self._require_new_scenes((scene,))
        self._added_scenes[scene.scene_id] = scene
        self._used_scene_ids.add(scene.scene_id)
        if self._scene_order is not None:
            self._scene_order += (scene.scene_id,)
        return self

    def _remove_visible_scene(self, scene_id: str) -> None:
        if scene_id in self._baseline_scenes:
            self._removed_scene_ids.append(scene_id)
        else:
            del self._added_scenes[scene_id]
            self._overrides.pop(scene_id, None)
            self._locks.pop(scene_id, None)

    def remove_scene(self, scene_id: str) -> EditPlanDraft:
        self._require_visible_scene(scene_id)
        self._remove_visible_scene(scene_id)
        if self._scene_order is not None:
            self._scene_order = tuple(item for item in self._scene_order if item != scene_id)
        return self

    def restore_scene(self, scene_id: str) -> EditPlanDraft:
        if scene_id not in self._baseline_scenes:
            raise ValueError("only baseline scenes can be restored")
        if scene_id in self._removed_scene_ids:
            self._removed_scene_ids.remove(scene_id)
            if self._scene_order is not None:
                self._scene_order += (scene_id,)
        return self

    def reorder_scenes(self, scene_ids: Iterable[str]) -> EditPlanDraft:
        order = tuple(scene_ids)
        current = self._visible_ids()
        if (
            len(order) != len(current)
            or any(not isinstance(scene_id, str) for scene_id in order)
            or set(order) != set(current)
        ):
            raise ValueError("scene order must be a complete permutation of effective scene IDs")
        self._scene_order = order
        return self

    def split_scene(
        self, scene_id: str, left: EditPlanScene, right: EditPlanScene
    ) -> EditPlanDraft:
        return self._replace_scenes((scene_id,), (left, right))

    def merge_scenes(
        self, scene_ids: Iterable[str], replacement: EditPlanScene
    ) -> EditPlanDraft:
        requested = tuple(scene_ids)
        if len(requested) < 2:
            raise ValueError("merge requires two or more distinct scenes")
        return self._replace_scenes(requested, (replacement,))

    def _replace_scenes(
        self, selected_ids: tuple[str, ...], scenes: tuple[EditPlanScene, ...]
    ) -> EditPlanDraft:
        for scene_id in selected_ids:
            self._require_visible_scene(scene_id)
        current = self._visible_ids()
        index = {scene_id: position for position, scene_id in enumerate(current)}
        positions = sorted(index[scene_id] for scene_id in selected_ids)
        start = positions[0]
        end = start + len(positions)
        if positions != list(range(start, end)):
            raise ValueError("merge requires distinct, consecutive effective scenes")
        replacement_ids = self._require_new_scenes(scenes)

        for scene_id in current[start:end]:
            self._remove_visible_scene(scene_id)
        self._added_scenes.update(zip(replacement_ids, scenes))
        self._used_scene_ids.update(replacement_ids)
        self._scene_order = current[:start] + replacement_ids + current[end:]
        return self
