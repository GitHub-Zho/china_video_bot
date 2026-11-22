"""Build and review source-cut timelines using the existing Runtime."""

from __future__ import annotations

from dataclasses import dataclass

from artifacts import ArtifactInputRef, ArtifactOwner, InputRefKind, ProducerKind
from planning.control import is_supported_timeline_pin
from planning.service import load_edit_plan_revision
from planning.workflow import PLAN_STAGE_ID
from runtime import (
    ArtifactOutputSpec,
    ProjectLifecycleStatus,
    ProjectRuntimeV1,
    RuntimeExecutionContext,
    RuntimeRef,
    StageFreshness,
    StageNotRunnableError,
    StageReview,
    StageRunV1,
    TaskAttemptV1,
    WorkflowRuntime,
)
from understanding import PRIMARY_VIDEO_ROLE
from workflow import ExecutorNotFoundError

from .compiler import compile_timeline
from .models import TimelineV1
from .prepared import load_prepared_video
from .workflow import (
    SOURCE_VIDEO_SLOT,
    TIMELINE_EXECUTOR_ID,
    TIMELINE_OUTPUT_SLOT,
    TIMELINE_STAGE_ID,
    TIMELINE_TYPE,
)


_PLAN_SLOT = "plan"
_UNDERSTANDING_SLOT = "understanding"
_UPSTREAM_STAGES = ("analyze_source", PLAN_STAGE_ID)
_INPUT_KINDS = {
    PRIMARY_VIDEO_ROLE: InputRefKind.ASSET,
    _UNDERSTANDING_SLOT: InputRefKind.ARTIFACT,
    _PLAN_SLOT: InputRefKind.ARTIFACT,
    SOURCE_VIDEO_SLOT: InputRefKind.ARTIFACT,
}


def _validate_project(project: ProjectRuntimeV1, *, mutable: bool = True) -> str:
    if not is_supported_timeline_pin(project.workflow):
        raise ValueError("Timeline requires video_grounded.editor@1.1 or @1.2")
    if project.deleted_at is not None or (
        mutable and project.lifecycle_status is not ProjectLifecycleStatus.ACTIVE
    ):
        raise ValueError("Timeline changes require an active Project")
    source_id = project.source_bindings.get(PRIMARY_VIDEO_ROLE)
    if project.source_bindings.keys() != {PRIMARY_VIDEO_ROLE} or not isinstance(source_id, str):
        raise ValueError("Timeline requires exactly one primary_video source Asset")
    return source_id


def _reject_shadowed_inputs(project: ProjectRuntimeV1) -> None:
    for slot in (_UNDERSTANDING_SLOT, _PLAN_SLOT):
        if slot in project.artifact_bindings.project_inputs:
            raise ValueError(f"{slot} must come from its upstream Stage output")


def _current_refs(runtime: WorkflowRuntime, project_id: str) -> tuple[ArtifactInputRef, ...]:
    project = runtime.projects.get_project(project_id)
    _validate_project(project)
    _reject_shadowed_inputs(project)
    for stage_id in _UPSTREAM_STAGES:
        view = runtime.states.get_view(project_id, stage_id)
        approval = runtime.repository.get_stage_run(project.stage_runs[stage_id]).approval
        if (
            view.freshness is not StageFreshness.FRESH
            or view.review is not StageReview.APPROVED
            or approval is None
            or approval.approved_outputs != project.artifact_bindings.stage_outputs.get(stage_id)
        ):
            raise StageNotRunnableError(f"Timeline requires a fresh and exactly approved {stage_id}")
    workflow = runtime.projects.workflow_for(project)
    return runtime.states.bindings.expected_input_refs(project, workflow, TIMELINE_STAGE_ID)


def _compile_context(
    runtime: WorkflowRuntime, project: ProjectRuntimeV1, refs: tuple[ArtifactInputRef, ...]
) -> tuple[TimelineV1, str]:
    by_slot = {ref.slot: ref for ref in refs}
    if (
        len(refs) != len(_INPUT_KINDS)
        or by_slot.keys() != _INPUT_KINDS.keys()
        or any(by_slot[slot].kind is not kind for slot, kind in _INPUT_KINDS.items())
    ):
        raise ValueError("Timeline requires its four exact typed input references")
    source_id = _validate_project(project, mutable=False)
    if by_slot[PRIMARY_VIDEO_ROLE].id != source_id:
        raise ValueError("Timeline primary_video differs from the Project source Asset")

    _, plan, inputs = load_edit_plan_revision(runtime.artifacts, project, by_slot[_PLAN_SLOT].id)
    if by_slot[_UNDERSTANDING_SLOT] not in inputs.refs:
        raise ValueError("Timeline Understanding must be the exact revision recorded by its Plan")
    media = load_prepared_video(runtime.artifacts, source_id, by_slot[SOURCE_VIDEO_SLOT].id)
    timeline = compile_timeline(
        plan,
        inputs.understanding,
        duration_us=media.duration_us,
        container_duration_us=media.container_duration_us,
    )
    return timeline, inputs.control.format_preset


@dataclass(frozen=True)
class _TimelineExecutor:
    runtime: WorkflowRuntime

    def __call__(self, context: RuntimeExecutionContext) -> ArtifactOutputSpec:
        if context.stage_id != TIMELINE_STAGE_ID:
            raise ValueError("Timeline executor requires the build_timeline Stage")
        _validate_project(context.project)
        if any(not isinstance(ref, RuntimeRef) for ref in context.input_bindings.values()):
            raise ValueError("Timeline requires one exact reference per input")
        captured = tuple(
            ArtifactInputRef(slot, InputRefKind(ref.kind.value), ref.id)
            for slot, ref in context.input_bindings.items()
        )
        project_id = context.project.project_id
        if set(captured) != set(_current_refs(self.runtime, project_id)):
            raise StageNotRunnableError("Timeline inputs changed before compilation")
        payload, variant = _compile_context(self.runtime, context.project, captured)
        if set(captured) != set(_current_refs(self.runtime, project_id)):
            raise StageNotRunnableError("Timeline inputs changed during compilation")
        return ArtifactOutputSpec(
            owner=ArtifactOwner.project(project_id),
            variant_key=variant,
            content=payload.to_json_bytes(),
            media_type="application/json",
            payload_schema_version=TimelineV1.SCHEMA_VERSION,
        )


def _timeline_output(result: object, _context: RuntimeExecutionContext) -> dict[str, ArtifactOutputSpec]:
    if not isinstance(result, ArtifactOutputSpec):
        raise ValueError("Timeline executor must return an ArtifactOutputSpec")
    return {TIMELINE_OUTPUT_SLOT: result}


class TimelineService:
    """Application boundary for compiler output and Timeline review."""

    def __init__(self, runtime: WorkflowRuntime) -> None:
        self.runtime = runtime
        try:
            executor = runtime.executors.resolve(TIMELINE_EXECUTOR_ID)
        except ExecutorNotFoundError:
            runtime.executors.register(TIMELINE_EXECUTOR_ID, _TimelineExecutor(runtime))
        else:
            if not isinstance(executor, _TimelineExecutor) or executor.runtime is not runtime:
                raise ValueError("Runtime already has an incompatible Timeline executor")

    def build_timeline(self, project_id: str) -> TaskAttemptV1:
        project = self.runtime.projects.get_project(project_id)
        _validate_project(project)
        _reject_shadowed_inputs(project)
        return self.runtime.execute_stage(project_id, TIMELINE_STAGE_ID, output_adapter=_timeline_output)

    def load_payload(self, project_id: str, artifact_id: str) -> TimelineV1:
        project = self.runtime.projects.get_project(project_id)
        payload, _ = self._load_saved(project, artifact_id)
        return payload

    def set_active(self, project_id: str, artifact_id: str) -> ProjectRuntimeV1:
        project = self.runtime.projects.get_project(project_id)
        _validate_project(project)
        self._load_saved(project, artifact_id)
        return self.runtime.projects.set_active(
            project_id, TIMELINE_STAGE_ID, TIMELINE_OUTPUT_SLOT, artifact_id
        )

    def approve(self, project_id: str, artifact_id: str) -> StageRunV1:
        approved = None

        def check_and_approve(project: ProjectRuntimeV1) -> ProjectRuntimeV1:
            nonlocal approved
            _validate_project(project)
            active = project.artifact_bindings.stage_outputs.get(TIMELINE_STAGE_ID, {})
            if active.get(TIMELINE_OUTPUT_SLOT) != artifact_id:
                raise ValueError("only the exact Active Timeline can be approved")
            view = self.runtime.states.get_view(project_id, TIMELINE_STAGE_ID)
            if view.freshness is not StageFreshness.FRESH:
                raise ValueError("approval requires a fresh Active Timeline")
            _, saved_refs = self._load_saved(project, artifact_id)
            if set(saved_refs) != set(_current_refs(self.runtime, project_id)):
                raise ValueError("approval requires a fresh Active Timeline")
            approved = self.runtime.projects.approve_stage(project_id, TIMELINE_STAGE_ID)
            return project

        # Serialize the checked Active selection with approval, as in Plan Review.
        self.runtime.repository.update_project(project_id, check_and_approve)
        assert approved is not None
        return approved

    def _load_saved(
        self, project: ProjectRuntimeV1, artifact_id: str
    ) -> tuple[TimelineV1, tuple[ArtifactInputRef, ...]]:
        _validate_project(project, mutable=False)
        artifacts = self.runtime.artifacts
        revision = artifacts.get_revision(artifact_id)
        family = artifacts.get_family(revision.family_id)
        if (
            family.owner != ArtifactOwner.project(project.project_id)
            or family.artifact_type != TIMELINE_TYPE
            or revision.artifact_type != TIMELINE_TYPE
            or revision.payload_schema_version != TimelineV1.SCHEMA_VERSION
            or revision.content_ref.media_type != "application/json"
        ):
            raise ValueError("Timeline must be a timeline.v1 revision owned by this Project")
        producer = revision.producer
        if (
            producer.kind is not ProducerKind.EXECUTOR
            or producer.executor_id != TIMELINE_EXECUTOR_ID
            or producer.project_id != project.project_id
            or producer.stage_run_id != project.stage_runs[TIMELINE_STAGE_ID]
        ):
            raise ValueError("Timeline must come from this Project's compiler Stage")
        payload = TimelineV1.from_json_bytes(artifacts.resolve_content(artifact_id).read_bytes())
        expected, variant = _compile_context(self.runtime, project, revision.input_refs)
        if family.variant_key != variant or payload != expected:
            raise ValueError("saved Timeline differs from its canonical compile context")
        return payload, revision.input_refs
