"""Director Control payload and Project-scoped revision operations."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import ClassVar

from artifacts import (
    ArtifactOwner,
    ArtifactProducer,
    ArtifactRevision,
    ProducerKind,
    StorageMode,
)
from runtime import ProjectLifecycleStatus, ProjectRuntimeV1, ProjectService, WorkflowPin


EDITOR_WORKFLOW_PIN = WorkflowPin("video_grounded.editor", "1.0")
TIMELINE_EDITOR_WORKFLOW_PIN = WorkflowPin("video_grounded.editor", "1.1")
PREVIEW_EDITOR_WORKFLOW_PIN = WorkflowPin("video_grounded.editor", "1.2")
DIRECTOR_CONTROL_TYPE = "director_control"
_LANGUAGE_PATTERN = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
_TEXT_ARRAY_FIELDS = ("tone_keywords", "must_include", "prefer_include", "avoid")
_OPTIONAL_TEXT_FIELDS = (
    "topic_focus", "audience", "hook_direction", "key_message", "cta_direction", "notes",
)


def is_supported_editor_pin(pin: WorkflowPin) -> bool:
    return pin == EDITOR_WORKFLOW_PIN or is_supported_timeline_pin(pin)


def is_supported_timeline_pin(pin: WorkflowPin) -> bool:
    return pin in (TIMELINE_EDITOR_WORKFLOW_PIN, PREVIEW_EDITOR_WORKFLOW_PIN)


def _required_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value.strip()


@dataclass(frozen=True)
class DirectorControlV1:
    """Human-authored intent for one editor Project."""

    SCHEMA_VERSION: ClassVar[str] = "director_control.v1"

    creative_goal: str
    format_preset: str
    target_duration_sec: float
    narration_language: str
    topic_focus: str | None = None
    audience: str | None = None
    tone_keywords: tuple[str, ...] = ()
    pacing: str | None = None
    hook_direction: str | None = None
    key_message: str | None = None
    cta_direction: str | None = None
    must_include: tuple[str, ...] = ()
    prefer_include: tuple[str, ...] = ()
    avoid: tuple[str, ...] = ()
    media_policy: str = "source_only"
    notes: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "creative_goal", _required_text(self.creative_goal, "creative_goal"))
        for name in _OPTIONAL_TEXT_FIELDS:
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _required_text(value, name))

        if self.format_preset not in ("growth", "info"):
            raise ValueError("format_preset must be growth or info")
        if self.pacing not in (None, "slow", "steady", "fast"):
            raise ValueError("pacing must be slow, steady, fast, or null")
        if self.media_policy not in ("source_only", "source_with_supplement"):
            raise ValueError("media_policy must be source_only or source_with_supplement")

        duration = self.target_duration_sec
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise ValueError("target_duration_sec must be a positive finite number")
        try:
            duration = float(duration)
        except OverflowError as exc:
            raise ValueError("target_duration_sec must be a positive finite number") from exc
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("target_duration_sec must be a positive finite number")
        object.__setattr__(self, "target_duration_sec", duration)

        language = _required_text(self.narration_language, "narration_language")
        if _LANGUAGE_PATTERN.fullmatch(language) is None:
            raise ValueError("narration_language must be a BCP-47-style tag")
        object.__setattr__(self, "narration_language", language)

        for name in _TEXT_ARRAY_FIELDS:
            value = getattr(self, name)
            if not isinstance(value, (list, tuple)):
                raise ValueError(f"{name} must be an array of strings")
            normalized = tuple(_required_text(item, name) for item in value)
            if len(normalized) != len(set(normalized)):
                raise ValueError(f"{name} must contain unique items")
            object.__setattr__(self, name, normalized)
        if set(self.must_include).intersection(self.avoid):
            raise ValueError("must_include and avoid must not contain the same item")

    def to_dict(self) -> dict[str, object]:
        data = {field.name: getattr(self, field.name) for field in fields(self)}
        data["schema_version"] = self.SCHEMA_VERSION
        for name in _TEXT_ARRAY_FIELDS:
            data[name] = list(data[name])
        return data

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> DirectorControlV1:
        if not isinstance(value, Mapping):
            raise ValueError("Director Control must be a JSON object")
        field_names = {field.name for field in fields(cls)}
        expected = field_names | {"schema_version"}
        missing = expected - value.keys()
        unknown = value.keys() - expected
        if missing:
            raise ValueError(f"Director Control is missing fields: {', '.join(sorted(missing))}")
        if unknown:
            raise ValueError(f"Director Control has unknown fields: {', '.join(sorted(map(str, unknown)))}")
        if value["schema_version"] != cls.SCHEMA_VERSION:
            raise ValueError(f"schema_version must be {cls.SCHEMA_VERSION}")
        for name in _TEXT_ARRAY_FIELDS:
            if not isinstance(value[name], list):
                raise ValueError(f"{name} must be a JSON array")
        return cls(**{name: value[name] for name in field_names})

    def to_json_bytes(self) -> bytes:
        data = json.dumps(
            self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        return (data + "\n").encode("utf-8")

    @classmethod
    def from_json_bytes(cls, value: bytes) -> DirectorControlV1:
        try:
            data = json.loads(value.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Director Control must be a UTF-8 JSON object") from exc
        return cls.from_dict(data)


class DirectorControlService:
    def __init__(self, projects: ProjectService) -> None:
        self.projects = projects
        self.artifacts = projects.artifacts

    def save_version(
        self,
        project_id: str,
        control: DirectorControlV1,
        *,
        base_artifact_id: str | None = None,
    ) -> ArtifactRevision:
        self._require_active_editor(project_id)
        if not isinstance(control, DirectorControlV1):
            raise ValueError("control must be a DirectorControlV1")
        content = control.to_json_bytes()
        if base_artifact_id is None:
            family = self.artifacts.get_or_create_family(
                ArtifactOwner.project(project_id), DIRECTOR_CONTROL_TYPE
            )
            family_id = family.family_id
        else:
            family_id = self._control_revision(project_id, base_artifact_id).family_id

        draft = self.artifacts.create_draft(family_id, base_artifact_id)
        draft.payload_schema_version = DirectorControlV1.SCHEMA_VERSION
        draft.producer = ArtifactProducer(ProducerKind.HUMAN, project_id=project_id)
        draft.input_refs = ()
        draft.metadata = {}
        draft.replace_content(content, media_type="application/json", storage=StorageMode.BLOB)
        return self.artifacts.save_revision(draft)

    def select(self, project_id: str, artifact_id: str | None) -> ProjectRuntimeV1:
        self._require_active_editor(project_id)
        if artifact_id is not None:
            self._control_revision(project_id, artifact_id)
        return self.projects.set_project_input(project_id, DIRECTOR_CONTROL_TYPE, artifact_id)

    def _require_active_editor(self, project_id: str) -> None:
        project = self.projects.get_project(project_id)
        if not is_supported_editor_pin(project.workflow):
            raise ValueError("Director Control requires video_grounded.editor@1.0, @1.1, or @1.2")
        if project.deleted_at is not None or project.lifecycle_status is not ProjectLifecycleStatus.ACTIVE:
            raise ValueError("Director Control requires an active Project")

    def _control_revision(self, project_id: str, artifact_id: str) -> ArtifactRevision:
        revision = self.artifacts.get_revision(artifact_id)
        family = self.artifacts.get_family(revision.family_id)
        if family.owner != ArtifactOwner.project(project_id):
            raise ValueError("Director Control must belong to this Project")
        if (
            family.artifact_type != DIRECTOR_CONTROL_TYPE
            or revision.artifact_type != DIRECTOR_CONTROL_TYPE
            or family.variant_key is not None
            or revision.payload_schema_version != DirectorControlV1.SCHEMA_VERSION
            or revision.producer.kind is not ProducerKind.HUMAN
            or revision.input_refs
        ):
            raise ValueError("revision does not match the Director Control contract")
        path = self.artifacts.resolve_content(artifact_id)
        DirectorControlV1.from_json_bytes(path.read_bytes())
        return revision
