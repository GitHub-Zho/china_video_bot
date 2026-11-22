"""Render approved source-cut Timelines and resolve only current playback."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from artifacts import ArtifactInputRef, ArtifactOwner, InputRefKind, ProducerKind, StorageMode
from planning.control import PREVIEW_EDITOR_WORKFLOW_PIN
from planning.workflow import PLAN_STAGE_ID
from runtime import (
    ArtifactOutputSpec,
    ProjectLifecycleStatus,
    ProjectRuntimeV1,
    RuntimeExecutionContext,
    RuntimeRef,
    RuntimeRefKind,
    StageFreshness,
    StageNotRunnableError,
    StageReview,
    TaskAttemptV1,
    TaskOperation,
    TaskStatus,
    WorkflowRuntime,
)
from timeline.models import TimelineV1
from timeline.prepared import load_prepared_video
from timeline.service import TimelineService
from timeline.workflow import SOURCE_VIDEO_SLOT, TIMELINE_OUTPUT_SLOT, TIMELINE_STAGE_ID
from understanding import PRIMARY_VIDEO_ROLE
from workflow import ExecutorNotFoundError

from .renderer import (
    PREVIEW_HEIGHT,
    PREVIEW_MAX_BYTES,
    PREVIEW_MAX_CLIPS,
    PREVIEW_MAX_FRAMES,
    PREVIEW_PROFILE,
    PREVIEW_WIDTH,
    PreviewRenderError,
    render_preview,
)
from .workflow import PREVIEW_EXECUTOR_ID, PREVIEW_OUTPUT_SLOT, PREVIEW_STAGE_ID, PREVIEW_TYPE


PREVIEW_SCHEMA_VERSION = "preview_video.v1"
_MEDIA_TYPE = "video/mp4"
_UPSTREAM_STAGES = ("analyze_source", PLAN_STAGE_ID, TIMELINE_STAGE_ID)
_UPSTREAM_OUTPUTS = ("transcript", "understanding", "plan", TIMELINE_OUTPUT_SLOT)
_INPUT_KINDS = {
    PRIMARY_VIDEO_ROLE: InputRefKind.ASSET,
    TIMELINE_OUTPUT_SLOT: InputRefKind.ARTIFACT,
    SOURCE_VIDEO_SLOT: InputRefKind.ARTIFACT,
}
PreviewRenderer = Callable[[Path, int, TimelineV1], bytes]


def _validate_project(project: ProjectRuntimeV1) -> str:
    if project.workflow != PREVIEW_EDITOR_WORKFLOW_PIN:
        raise ValueError("Preview requires video_grounded.editor@1.2")
    if project.deleted_at is not None or project.lifecycle_status is not ProjectLifecycleStatus.ACTIVE:
        raise ValueError("Preview requires an active Project")
    source_id = project.source_bindings.get(PRIMARY_VIDEO_ROLE)
    if project.source_bindings.keys() != {PRIMARY_VIDEO_ROLE} or not isinstance(source_id, str):
        raise ValueError("Preview requires exactly one primary_video source Asset")
    return source_id


def _current_refs(runtime: WorkflowRuntime, project: ProjectRuntimeV1) -> tuple[ArtifactInputRef, ...]:
    _validate_project(project)
    for slot in _UPSTREAM_OUTPUTS:
        if slot in project.artifact_bindings.project_inputs:
            raise ValueError(f"{slot} must come from its upstream Stage output")
    approvals = {
        stage_id: runtime.repository.get_stage_run(project.stage_runs[stage_id]).approval
        for stage_id in _UPSTREAM_STAGES
    }
    for stage_id, approval in approvals.items():
        view = runtime.states.get_view(project.project_id, stage_id)
        if (
            view.freshness is not StageFreshness.FRESH
            or view.review is not StageReview.APPROVED
            or approval is None
            or approval.approved_outputs != project.artifact_bindings.stage_outputs.get(stage_id)
        ):
            raise StageNotRunnableError(f"Preview requires a fresh and exactly approved {stage_id}")
    workflow = runtime.projects.workflow_for(project)
    refs = runtime.states.bindings.expected_input_refs(project, workflow, PREVIEW_STAGE_ID)
    if runtime.projects.get_project(project.project_id).updated_at != project.updated_at or any(
        runtime.repository.get_stage_run(project.stage_runs[stage_id]).approval != approval
        for stage_id, approval in approvals.items()
    ):
        raise StageNotRunnableError("Preview context changed during validation")
    return refs


@dataclass(frozen=True)
class _PreviewContext:
    timeline: TimelineV1
    variant: str
    source_video_id: str
    video_stream_index: int

    def metadata(self) -> dict[str, int | str]:
        frame_count = sum(clip.frame_count for clip in self.timeline.clips)
        if len(self.timeline.clips) > PREVIEW_MAX_CLIPS or frame_count > PREVIEW_MAX_FRAMES:
            raise ValueError("Timeline exceeds the Preview render profile limits")
        return {
            "render_profile": PREVIEW_PROFILE,
            "frame_count": frame_count,
            "frames_per_second": self.timeline.frames_per_second,
            "width": PREVIEW_WIDTH,
            "height": PREVIEW_HEIGHT,
        }


def _load_context(
    runtime: WorkflowRuntime,
    project: ProjectRuntimeV1,
    refs: tuple[ArtifactInputRef, ...],
) -> _PreviewContext:
    by_slot = {ref.slot: ref for ref in refs}
    if (
        len(refs) != len(_INPUT_KINDS)
        or by_slot.keys() != _INPUT_KINDS.keys()
        or any(by_slot[slot].kind is not kind for slot, kind in _INPUT_KINDS.items())
    ):
        raise ValueError("Preview requires its three exact typed input references")
    source_id = _validate_project(project)
    if by_slot[PRIMARY_VIDEO_ROLE].id != source_id:
        raise ValueError("Preview primary_video differs from the Project source Asset")

    timeline_id = by_slot[TIMELINE_OUTPUT_SLOT].id
    timeline = TimelineService(runtime).load_payload(project.project_id, timeline_id)
    revision = runtime.artifacts.get_revision(timeline_id)
    if any(by_slot[slot] not in revision.input_refs for slot in (PRIMARY_VIDEO_ROLE, SOURCE_VIDEO_SLOT)):
        raise ValueError("Preview must use the exact prepared source recorded by its Timeline")
    variant = runtime.artifacts.get_family(revision.family_id).variant_key
    if variant not in ("growth", "info"):
        raise ValueError("Preview needs a growth or info Timeline variant")

    source_video_id = by_slot[SOURCE_VIDEO_SLOT].id
    media = load_prepared_video(runtime.artifacts, source_id, source_video_id)
    return _PreviewContext(timeline, variant, source_video_id, media.video_stream_index)


@dataclass(frozen=True)
class _PreviewExecutor:
    runtime: WorkflowRuntime
    renderer: PreviewRenderer

    def __call__(self, context: RuntimeExecutionContext) -> ArtifactOutputSpec:
        if context.stage_id != PREVIEW_STAGE_ID:
            raise ValueError("Preview executor requires the render_preview Stage")
        captured = []
        for slot, ref in context.input_bindings.items():
            if not isinstance(ref, RuntimeRef):
                raise ValueError("Preview requires one exact reference per input")
            captured.append(ArtifactInputRef(slot, InputRefKind(ref.kind.value), ref.id))
        project_id = context.project.project_id
        bound = _load_context(self.runtime, context.project, tuple(captured))
        metadata = bound.metadata()
        source_path = self.runtime.artifacts.resolve_content(bound.source_video_id)
        current = _current_refs(self.runtime, self.runtime.projects.get_project(project_id))
        if set(captured) != set(current):
            raise StageNotRunnableError("Preview inputs changed before rendering")
        try:
            content = self.renderer(source_path, bound.video_stream_index, bound.timeline)
        except Exception as exc:
            # Only the default renderer's contract promises sanitized diagnostics.
            if self.renderer is render_preview and isinstance(exc, PreviewRenderError):
                raise
            raise ValueError("Preview renderer failed") from exc
        if not isinstance(content, bytes) or not 0 < len(content) <= PREVIEW_MAX_BYTES:
            raise ValueError("Preview renderer must return nonempty MP4 bytes within the size limit")
        current = _current_refs(self.runtime, self.runtime.projects.get_project(project_id))
        if set(captured) != set(current):
            raise StageNotRunnableError("Preview inputs changed during rendering")
        return ArtifactOutputSpec(
            owner=ArtifactOwner.project(project_id),
            payload_schema_version=PREVIEW_SCHEMA_VERSION,
            content=content,
            media_type=_MEDIA_TYPE,
            storage=StorageMode.FILE,
            variant_key=bound.variant,
            metadata=metadata,
        )


def _preview_output(result: object, _context: RuntimeExecutionContext) -> dict[str, ArtifactOutputSpec]:
    if not isinstance(result, ArtifactOutputSpec):
        raise ValueError("Preview executor must return an ArtifactOutputSpec")
    return {PREVIEW_OUTPUT_SLOT: result}


def _active_preview(project: ProjectRuntimeV1) -> str:
    artifact_id = project.artifact_bindings.stage_outputs.get(PREVIEW_STAGE_ID, {}).get(PREVIEW_OUTPUT_SLOT)
    if not isinstance(artifact_id, str):
        raise StageNotRunnableError("Preview has no Active revision")
    return artifact_id


class PreviewService:
    """Render a candidate, select a saved revision, or resolve current playback."""

    def __init__(self, runtime: WorkflowRuntime, *, renderer: PreviewRenderer | None = None) -> None:
        if renderer is not None and not callable(renderer):
            raise ValueError("Preview renderer must be callable")
        self.runtime = runtime
        try:
            executor = runtime.executors.resolve(PREVIEW_EXECUTOR_ID)
        except ExecutorNotFoundError:
            runtime.executors.register(
                PREVIEW_EXECUTOR_ID, _PreviewExecutor(runtime, render_preview if renderer is None else renderer)
            )
        else:
            if (
                not isinstance(executor, _PreviewExecutor)
                or executor.runtime is not runtime
                or (renderer is not None and executor.renderer is not renderer)
            ):
                raise ValueError("Runtime already has an incompatible Preview executor")

    def render(self, project_id: str) -> TaskAttemptV1:
        project = self.runtime.projects.get_project(project_id)
        _current_refs(self.runtime, project)
        return self.runtime.execute_stage(project_id, PREVIEW_STAGE_ID, output_adapter=_preview_output)

    def set_active(self, project_id: str, artifact_id: str) -> ProjectRuntimeV1:
        project = self.runtime.projects.get_project(project_id)
        _validate_project(project)
        self._load_saved(project, artifact_id)
        return self.runtime.projects.set_active(project_id, PREVIEW_STAGE_ID, PREVIEW_OUTPUT_SLOT, artifact_id)

    def resolve_current(self, project_id: str) -> Path:
        project = self.runtime.projects.get_project(project_id)
        expected = _current_refs(self.runtime, project)
        artifact_id = _active_preview(project)
        path, refs = self._load_saved(project, artifact_id)
        if set(refs) != set(expected):
            raise StageNotRunnableError("Active Preview is stale")
        current = self.runtime.projects.get_project(project_id)
        if artifact_id != _active_preview(current) or set(refs) != set(_current_refs(self.runtime, current)):
            raise StageNotRunnableError("Preview context changed during playback resolution")
        return path

    def _load_saved(
        self, project: ProjectRuntimeV1, artifact_id: str
    ) -> tuple[Path, tuple[ArtifactInputRef, ...]]:
        artifacts = self.runtime.artifacts
        revision = artifacts.get_revision(artifact_id)
        family = artifacts.get_family(revision.family_id)
        content = revision.content_ref
        if (
            family.owner != ArtifactOwner.project(project.project_id)
            or family.artifact_type != PREVIEW_TYPE
            or revision.artifact_type != PREVIEW_TYPE
            or revision.payload_schema_version != PREVIEW_SCHEMA_VERSION
            or content.media_type != _MEDIA_TYPE
            or content.storage is not StorageMode.FILE
            or not 0 < content.size_bytes <= PREVIEW_MAX_BYTES
        ):
            raise ValueError("Preview must be a preview_video.v1 MP4 revision owned by this Project")
        producer = revision.producer
        if (
            producer.kind is not ProducerKind.EXECUTOR
            or producer.executor_id != PREVIEW_EXECUTOR_ID
            or producer.project_id != project.project_id
            or producer.stage_run_id != project.stage_runs[PREVIEW_STAGE_ID]
        ):
            raise ValueError("Preview must come from this Project's render_preview Stage")
        bound = _load_context(self.runtime, project, revision.input_refs)
        metadata = bound.metadata()
        if family.variant_key != bound.variant or revision.metadata != metadata or any(
            type(revision.metadata[key]) is not type(value) for key, value in metadata.items()
        ):
            raise ValueError("saved Preview differs from its canonical Timeline variant or render metadata")
        recorded_inputs = {
            ref.slot: RuntimeRef(RuntimeRefKind(ref.kind.value), ref.id) for ref in revision.input_refs
        }
        # Producer and metadata alone can be copied into an Artifact draft. A
        # matching execute attempt distinguishes rendered output from a draft
        # or generic reuse of an unverified revision.
        if not any(
            attempt.status is TaskStatus.SUCCEEDED
            and attempt.operation is TaskOperation.EXECUTE
            and attempt.executor_id == PREVIEW_EXECUTOR_ID
            and attempt.output_bindings == {PREVIEW_OUTPUT_SLOT: artifact_id}
            and attempt.input_bindings == recorded_inputs
            for attempt in self.runtime.repository.list_task_attempts(producer.stage_run_id)
        ):
            raise ValueError("saved Preview must be an output of a successful Preview render")
        return artifacts.resolve_content(artifact_id), revision.input_refs
