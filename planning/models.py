"""Immutable Edit Plan payloads and validation against their bound inputs."""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping, Set
from dataclasses import dataclass, field, fields, replace
from types import MappingProxyType
from typing import ClassVar

from understanding import VideoUnderstandingV1, effective_segments

from .control import DirectorControlV1


EDIT_PLAN_TYPE = "edit_plan"
_SCENE_CHOICES = {
    "role": ("hook", "body", "close", "cta"),
    "media_strategy": ("source", "stock", "generated"),
    "pacing": (None, "slow", "steady", "fast"),
}


def _strict_object(
    value: object, expected: Set[str], path: str
) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{path} must be an object")
    missing = expected - value.keys()
    if missing:
        raise ValueError(f"{path} missing required fields: {', '.join(sorted(missing))}")
    unknown = value.keys() - expected
    if unknown:
        names = ", ".join(sorted(map(str, unknown)))
        raise ValueError(f"{path} has unknown fields: {names}")
    return value


def _json_array(value: object, path: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{path} must be a JSON array")
    return value


def _identifier(value: object, prefix: str, path: str) -> str:
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError(f"{path} must contain {prefix}<UUIDv4> IDs")
    suffix = value[len(prefix):]
    try:
        parsed = uuid.UUID(suffix)
    except ValueError as exc:
        raise ValueError(f"{path} must contain {prefix}<UUIDv4> IDs") from exc
    if parsed.version != 4 or str(parsed) != suffix:
        raise ValueError(f"{path} must contain canonical {prefix}<UUIDv4> IDs")
    return value


def _unique_ids(value: object, prefix: str, path: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{path} must be an array of IDs")
    result = tuple(_identifier(item, prefix, path) for item in value)
    if len(set(result)) != len(result):
        raise ValueError(f"{path} must contain unique IDs")
    return result


def _positive_duration(value: object) -> float:
    message = "target_duration_sec must be a positive finite number"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(message)
    try:
        duration = float(value)
    except OverflowError as exc:
        raise ValueError(message) from exc
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(message)
    return duration


def normalize_scene_field(field_name: str, value: object) -> object:
    """Validate a field in isolation so review can stage related edits."""
    if field_name not in SCENE_FIELDS:
        raise ValueError(f"unknown scene field: {field_name}")
    if field_name == "scene_id":
        return _identifier(value, "scene_", field_name)
    if field_name == "source_segment_ids":
        return _unique_ids(value, "seg_", field_name)
    if field_name == "target_duration_sec":
        return _positive_duration(value)
    if field_name in _SCENE_CHOICES:
        choices = _SCENE_CHOICES[field_name]
        if value not in choices:
            raise ValueError(f"{field_name} must be one of {choices}")
        return value
    if value is None and field_name != "visual_intent":
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be nonempty text")
    normalized = value.strip()
    try:
        normalized.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} must be UTF-8 text") from exc
    return normalized


def _scene_field_to_dict(name: str, value: object) -> object:
    if name == "source_segment_ids":
        return list(value)
    return value


@dataclass(frozen=True)
class EditPlanScene:
    scene_id: str
    role: str
    narration: str | None
    target_duration_sec: float
    source_segment_ids: tuple[str, ...]
    visual_intent: str
    media_strategy: str
    emotion: str | None
    pacing: str | None
    overlay_text: str | None
    stock_query: str | None
    generation_prompt: str | None

    def __post_init__(self) -> None:
        for name in SCENE_FIELDS:
            object.__setattr__(self, name, normalize_scene_field(name, getattr(self, name)))
        if self.media_strategy == "source" and not self.source_segment_ids:
            raise ValueError("source scenes require source_segment_ids")
        if (self.stock_query is not None) != (self.media_strategy == "stock"):
            raise ValueError("stock_query is required for stock scenes and null otherwise")
        if (self.generation_prompt is not None) != (self.media_strategy == "generated"):
            raise ValueError(
                "generation_prompt is required for generated scenes and null otherwise"
            )

    def to_dict(self) -> dict[str, object]:
        return {name: _scene_field_to_dict(name, getattr(self, name)) for name in SCENE_FIELDS}

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> EditPlanScene:
        data = _strict_object(value, SCENE_FIELDS, "scene")
        _json_array(data["source_segment_ids"], "source_segment_ids")
        return cls(**data)


SCENE_FIELDS = frozenset(item.name for item in fields(EditPlanScene))
EDITABLE_SCENE_FIELDS = SCENE_FIELDS - {"scene_id"}


def _scene_tuple(value: object, path: str) -> tuple[EditPlanScene, ...]:
    if not isinstance(value, (tuple, list)) or any(
        not isinstance(item, EditPlanScene) for item in value
    ):
        raise ValueError(f"{path} must contain EditPlanScene values")
    scenes = tuple(value)
    if len({item.scene_id for item in scenes}) != len(scenes):
        raise ValueError(f"{path} must contain unique scene IDs")
    return scenes


def _require_source(scenes: tuple[EditPlanScene, ...], path: str) -> None:
    if not any(scene.media_strategy == "source" for scene in scenes):
        raise ValueError(f"{path} must include at least one scene with source footage")


@dataclass(frozen=True)
class EditPlanBaseline:
    scenes: tuple[EditPlanScene, ...]

    def __post_init__(self) -> None:
        scenes = _scene_tuple(self.scenes, "ai_baseline.scenes")
        _require_source(scenes, "ai_baseline")
        object.__setattr__(self, "scenes", scenes)

    def to_dict(self) -> dict[str, object]:
        return {"scenes": [scene.to_dict() for scene in self.scenes]}

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> EditPlanBaseline:
        data = _strict_object(value, {"scenes"}, "ai_baseline")
        scenes = _json_array(data["scenes"], "ai_baseline.scenes")
        return cls(tuple(EditPlanScene.from_dict(scene) for scene in scenes))


def _scene_review_mapping(
    value: object, path: str, *, wire: bool = False
) -> Mapping[str, Mapping[str, object]]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{path} must be an object")
    result = {}
    for key, edits in value.items():
        scene_id = _identifier(key, "scene_", f"{path} key")
        if not isinstance(edits, Mapping):
            raise ValueError(f"{path}.{scene_id} must be an object")
        normalized = {}
        for name, item in edits.items():
            if name not in EDITABLE_SCENE_FIELDS:
                raise ValueError(f"{path}.{scene_id} contains non-reviewable field {name}")
            if wire and name == "source_segment_ids":
                _json_array(item, f"{path}.{scene_id}.{name}")
            normalized[name] = normalize_scene_field(name, item)
        result[scene_id] = MappingProxyType(normalized)
    return MappingProxyType(result)


def _review_mapping_to_dict(
    value: Mapping[str, Mapping[str, object]],
) -> dict[str, dict[str, object]]:
    return {
        scene_id: {name: _scene_field_to_dict(name, item) for name, item in edits.items()}
        for scene_id, edits in value.items()
    }


@dataclass(frozen=True)
class PlanReviewOverlay:
    removed_scene_ids: tuple[str, ...] = ()
    added_scenes: tuple[EditPlanScene, ...] = ()
    scene_overrides: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    scene_locks: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    scene_order: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "removed_scene_ids", _unique_ids(self.removed_scene_ids, "scene_", "removed_scene_ids")
        )
        object.__setattr__(self, "added_scenes", _scene_tuple(self.added_scenes, "added_scenes"))
        if self.scene_order is not None:
            order = _unique_ids(self.scene_order, "scene_", "scene_order")
            object.__setattr__(self, "scene_order", order)

        overrides = _scene_review_mapping(self.scene_overrides, "scene_overrides")
        locks = _scene_review_mapping(self.scene_locks, "scene_locks")
        for scene_id in overrides.keys() & locks.keys():
            for name in overrides[scene_id].keys() & locks[scene_id].keys():
                if overrides[scene_id][name] != locks[scene_id][name]:
                    raise ValueError(f"override and lock values must agree for {scene_id}.{name}")
        object.__setattr__(self, "scene_overrides", overrides)
        object.__setattr__(self, "scene_locks", locks)

    def to_dict(self) -> dict[str, object]:
        return {
            "removed_scene_ids": list(self.removed_scene_ids),
            "added_scenes": [scene.to_dict() for scene in self.added_scenes],
            "scene_overrides": _review_mapping_to_dict(self.scene_overrides),
            "scene_locks": _review_mapping_to_dict(self.scene_locks),
            "scene_order": None if self.scene_order is None else list(self.scene_order),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> PlanReviewOverlay:
        data = _strict_object(value, {item.name for item in fields(cls)}, "human_review")
        removed = _json_array(data["removed_scene_ids"], "removed_scene_ids")
        added = _json_array(data["added_scenes"], "added_scenes")
        order = data["scene_order"]
        if order is not None:
            _json_array(order, "scene_order")
        return cls(
            removed_scene_ids=removed,
            added_scenes=tuple(EditPlanScene.from_dict(scene) for scene in added),
            scene_overrides=_scene_review_mapping(data["scene_overrides"], "scene_overrides", wire=True),
            scene_locks=_scene_review_mapping(data["scene_locks"], "scene_locks", wire=True),
            scene_order=order,
        )


def validate_scene_context(
    scene: EditPlanScene,
    effective_segment_ids: Set[str],
    media_policy: str,
) -> None:
    """Check one scene against the effective source evidence and allowed media."""
    missing = set(scene.source_segment_ids) - effective_segment_ids
    if missing:
        raise ValueError(
            f"scene {scene.scene_id} source_segment_ids must refer to effective segments: "
            f"{', '.join(sorted(missing))}"
        )
    if scene.media_strategy != "source" and media_policy != "source_with_supplement":
        raise ValueError(f"scene {scene.scene_id} exceeds Director Control media_policy")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"duplicate JSON object field: {name}")
        result[name] = value
    return result


@dataclass(frozen=True)
class EditPlanV1:
    SCHEMA_VERSION: ClassVar[str] = "edit_plan.v1"

    ai_baseline: EditPlanBaseline
    human_review: PlanReviewOverlay = field(default_factory=PlanReviewOverlay)

    def __post_init__(self) -> None:
        if not isinstance(self.ai_baseline, EditPlanBaseline):
            raise ValueError("ai_baseline must be an EditPlanBaseline")
        if not isinstance(self.human_review, PlanReviewOverlay):
            raise ValueError("human_review must be a PlanReviewOverlay")

        review = self.human_review
        baseline_ids = {scene.scene_id for scene in self.ai_baseline.scenes}
        added_ids = {scene.scene_id for scene in review.added_scenes}
        if baseline_ids & added_ids:
            raise ValueError("baseline and added scene IDs must be disjoint")
        removed_ids = set(review.removed_scene_ids)
        if removed_ids - baseline_ids:
            raise ValueError("removed_scene_ids must refer to baseline scenes")
        reviewed_ids = review.scene_overrides.keys() | review.scene_locks.keys()
        if reviewed_ids - (baseline_ids | added_ids):
            raise ValueError("review maps must refer to baseline or added scenes")
        effective_ids = (baseline_ids - removed_ids) | added_ids
        if review.scene_order is not None and set(review.scene_order) != effective_ids:
            raise ValueError("scene_order must be a complete permutation of effective scene IDs")
        _require_source(self.effective_scenes(), "effective plan")

    def effective_scenes(self) -> tuple[EditPlanScene, ...]:
        review = self.human_review
        removed = set(review.removed_scene_ids)
        stored = (*self.ai_baseline.scenes, *review.added_scenes)
        effective = {}
        for scene in stored:
            scene_id = scene.scene_id
            if scene_id in removed:
                continue
            edits = {
                **review.scene_overrides.get(scene_id, {}),
                **review.scene_locks.get(scene_id, {}),
            }
            effective[scene_id] = replace(scene, **edits) if edits else scene
        if review.scene_order is not None:
            return tuple(effective[scene_id] for scene_id in review.scene_order)
        return tuple(effective.values())

    @property
    def total_duration_sec(self) -> float:
        return sum(scene.target_duration_sec for scene in self.effective_scenes())

    def validate_context(self, understanding: VideoUnderstandingV1, control: DirectorControlV1) -> None:
        if not isinstance(control, DirectorControlV1):
            raise ValueError("control must be a DirectorControlV1")
        segment_ids = {segment.segment_id for segment in effective_segments(understanding)}
        for scenes in (self.ai_baseline.scenes, self.effective_scenes()):
            for scene in scenes:
                validate_scene_context(scene, segment_ids, control.media_policy)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.SCHEMA_VERSION,
            "ai_baseline": self.ai_baseline.to_dict(),
            "human_review": self.human_review.to_dict(),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> EditPlanV1:
        data = _strict_object(value, {"schema_version", "ai_baseline", "human_review"}, cls.SCHEMA_VERSION)
        if data["schema_version"] != cls.SCHEMA_VERSION:
            raise ValueError(f"schema_version must be {cls.SCHEMA_VERSION}")
        return cls(
            ai_baseline=EditPlanBaseline.from_dict(data["ai_baseline"]),
            human_review=PlanReviewOverlay.from_dict(data["human_review"]),
        )

    def to_json_bytes(self) -> bytes:
        data = json.dumps(
            self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        return (data + "\n").encode("utf-8")

    @classmethod
    def from_json_bytes(cls, value: bytes) -> EditPlanV1:
        if not isinstance(value, bytes):
            raise ValueError("Edit Plan must be UTF-8 JSON bytes")
        try:
            data = json.loads(value.decode("utf-8"), object_pairs_hook=_unique_json_object)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Edit Plan must be a UTF-8 JSON object") from exc
        return cls.from_dict(data)
