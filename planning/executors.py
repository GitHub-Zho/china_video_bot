"""Bind Planning to exact Runtime inputs and validated Artifact output."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from uuid import uuid4

from artifacts import ArtifactInputRef, ArtifactOwner, ArtifactRepository, InputRefKind, ProducerKind
from runtime import (
    ArtifactOutputSpec,
    ProjectLifecycleStatus,
    RuntimeExecutionContext,
    RuntimeRef,
    StageFreshness,
    StageNotRunnableError,
    StageReview,
    WorkflowRuntime,
)
from understanding.models import TranscriptV1, VideoUnderstandingV1
from understanding.workflow import PRIMARY_VIDEO_ROLE
from workflow import ExecutorNotFoundError

from .capabilities import (
    PLANNER_PROFILE,
    PROMPT_TEMPLATE_VERSION,
    Planner,
    PlannerRequest,
    PlannerResult,
    plan_with_director,
)
from .control import DIRECTOR_CONTROL_TYPE, DirectorControlV1, is_supported_editor_pin
from .models import EditPlanBaseline, EditPlanScene, EditPlanV1
from .workflow import PLAN_EXECUTOR_ID, PLAN_STAGE_ID


_PLAN_INPUTS = {
    PRIMARY_VIDEO_ROLE: InputRefKind.ASSET,
    "understanding": InputRefKind.ARTIFACT,
    DIRECTOR_CONTROL_TYPE: InputRefKind.ARTIFACT,
}
_UNDERSTANDING_INPUTS = {
    PRIMARY_VIDEO_ROLE: InputRefKind.ASSET,
    "transcript": InputRefKind.ARTIFACT,
}


@dataclass(frozen=True)
class PlanInputs:
    refs: tuple[ArtifactInputRef, ...]
    control: DirectorControlV1
    understanding: VideoUnderstandingV1


def _exact_refs(
    refs: tuple[ArtifactInputRef, ...], slots: Mapping[str, InputRefKind], label: str
) -> dict[str, ArtifactInputRef]:
    if any(not isinstance(ref, ArtifactInputRef) for ref in refs):
        raise ValueError(f"{label} requires typed input references")
    by_slot = {ref.slot: ref for ref in refs}
    if (
        len(refs) != len(slots)
        or by_slot.keys() != slots.keys()
        or any(by_slot[slot].kind is not kind for slot, kind in slots.items())
    ):
        raise ValueError(f"{label} requires exact {', '.join(slots)} input references")
    return by_slot


def _live_revision(artifacts, ref, owner, artifact_type, schema_version):
    revision = artifacts.get_revision(ref.id)
    family = artifacts.get_family(revision.family_id)
    if (
        revision.deleted_at is not None
        or revision.purged_at is not None
        or revision.artifact_type != artifact_type
        or revision.payload_schema_version != schema_version
        or family.artifact_type != artifact_type
        or family.owner != owner
        or family.variant_key is not None
    ):
        raise ValueError(f"{artifact_type} must be a live {schema_version} revision of the expected owner and variant")
    return revision


def load_plan_inputs(
    artifacts: ArtifactRepository, project_id: str, refs: tuple[ArtifactInputRef, ...]
) -> PlanInputs:
    """Load the validated payloads for a current or historical plan context."""
    refs = tuple(refs)
    by_slot = _exact_refs(refs, _PLAN_INPUTS, "Edit Plan")
    source = by_slot[PRIMARY_VIDEO_ROLE]
    source_owner = ArtifactOwner.asset(source.id)
    control = _live_revision(
        artifacts, by_slot[DIRECTOR_CONTROL_TYPE], ArtifactOwner.project(project_id),
        DIRECTOR_CONTROL_TYPE, DirectorControlV1.SCHEMA_VERSION,
    )
    if control.producer.kind is not ProducerKind.HUMAN or control.input_refs:
        raise ValueError("Director Control must be human-authored without inputs")
    understanding = _live_revision(
        artifacts, by_slot["understanding"], source_owner,
        "video_understanding", VideoUnderstandingV1.SCHEMA_VERSION,
    )
    upstream = _exact_refs(understanding.input_refs, _UNDERSTANDING_INPUTS, "Understanding")
    if upstream[PRIMARY_VIDEO_ROLE] != source:
        raise ValueError("Understanding source dependency does not match primary_video")
    transcript = _live_revision(
        artifacts, upstream["transcript"], source_owner, "transcript", TranscriptV1.SCHEMA_VERSION
    )
    if transcript.input_refs != (source,):
        raise ValueError("Transcript source dependency does not match primary_video")
    control_payload = DirectorControlV1.from_json_bytes(
        artifacts.resolve_content(control.artifact_id).read_bytes()
    )
    understanding_payload = VideoUnderstandingV1.from_json_bytes(
        artifacts.resolve_content(understanding.artifact_id).read_bytes()
    )
    transcript_payload = TranscriptV1.from_json_bytes(
        artifacts.resolve_content(transcript.artifact_id).read_bytes()
    )
    if understanding_payload.source_duration_sec != transcript_payload.source_duration_sec:
        raise ValueError("Understanding duration must equal its exact Transcript duration")
    return PlanInputs(refs, control_payload, understanding_payload)


def current_plan_inputs(runtime: WorkflowRuntime, project_id: str) -> PlanInputs:
    """Resolve the exact selected control and fresh, approved Active Understanding."""
    project = runtime.projects.get_project(project_id)
    if not is_supported_editor_pin(project.workflow):
        raise ValueError("Planning requires video_grounded.editor@1.0, @1.1, or @1.2")
    if project.deleted_at is not None or project.lifecycle_status is not ProjectLifecycleStatus.ACTIVE:
        raise ValueError("Planning requires an active Project")
    if project.source_bindings.keys() != {PRIMARY_VIDEO_ROLE}:
        raise ValueError("Planning requires exactly the primary_video source role")
    if "understanding" in project.artifact_bindings.project_inputs:
        raise ValueError("An understanding Project input cannot shadow the upstream result")
    view = runtime.states.get_view(project_id, "analyze_source")
    analysis = runtime.repository.get_stage_run(project.stage_runs["analyze_source"])
    active = project.artifact_bindings.stage_outputs.get("analyze_source", {})
    if (
        view.freshness is not StageFreshness.FRESH
        or view.review is not StageReview.APPROVED
        or analysis.approval is None
        or analysis.approval.approved_outputs != active
    ):
        raise StageNotRunnableError("Planning requires the fresh and exactly approved Active Understanding")
    refs = runtime.states.bindings.expected_input_refs(
        project, runtime.projects.workflow_for(project), PLAN_STAGE_ID
    )
    return load_plan_inputs(runtime.artifacts, project_id, refs)


def generate_plan(
    planner: Planner,
    inputs: PlanInputs,
    *,
    base: EditPlanV1 | None = None,
    scene_ids: tuple[str, ...] = (),
) -> tuple[EditPlanV1, PlannerResult]:
    if base is None:
        if scene_ids:
            raise ValueError("Fresh Plan cannot refresh existing scenes")
        request = PlannerRequest(inputs.control, inputs.understanding)
    else:
        reviewed = base.effective_scenes()
        visible = {scene.scene_id: scene for scene in reviewed}
        eligible = visible.keys() & {scene.scene_id for scene in base.ai_baseline.scenes}
        selected = set(scene_ids)
        if not selected or len(selected) != len(scene_ids) or not selected <= eligible:
            raise ValueError("Regeneration requires unique, visible baseline scene IDs")
        base.validate_context(inputs.understanding, inputs.control)
        request = PlannerRequest(
            inputs.control,
            inputs.understanding,
            scenes_to_refresh=tuple(visible[scene_id] for scene_id in scene_ids),
            reviewed_scenes=reviewed,
        )

    try:
        result = planner(request)
    except Exception:
        raise RuntimeError("Planner request failed") from None
    try:
        if (
            not isinstance(result, PlannerResult)
            or not isinstance(result.scenes, tuple)
            or any(not isinstance(scene, EditPlanScene) for scene in result.scenes)
            or not all(isinstance(value, str) and value.strip() for value in (result.provider, result.model))
        ):
            raise ValueError("Planner result has invalid scenes or provenance")
        if base is None:
            if len({scene.scene_id for scene in result.scenes}) != len(result.scenes):
                raise ValueError("Planner returned duplicate scene IDs")
            scenes = tuple(
                replace(scene, scene_id=f"scene_{uuid4()}") for scene in result.scenes
            )
            plan = EditPlanV1(EditPlanBaseline(scenes))
        else:
            refreshed = {scene.scene_id: scene for scene in result.scenes}
            if len(refreshed) != len(result.scenes) or refreshed.keys() != set(scene_ids):
                raise ValueError("Planner must return exactly the selected scene IDs")
            baseline = EditPlanBaseline(
                tuple(refreshed.get(scene.scene_id, scene) for scene in base.ai_baseline.scenes)
            )
            plan = EditPlanV1(baseline, base.human_review)
        plan.validate_context(inputs.understanding, inputs.control)
    except ValueError:
        raise ValueError("Planner returned invalid scene output") from None
    return plan, result


def planner_metadata(result: PlannerResult, planner_profile: str = PLANNER_PROFILE) -> dict[str, str]:
    return {
        "provider": result.provider,
        "model": result.model,
        "prompt_template_version": PROMPT_TEMPLATE_VERSION,
        "planner_profile": planner_profile,
    }


def make_plan_output_spec(
    project_id: str,
    plan: EditPlanV1,
    result: PlannerResult,
    *,
    format_preset: str,
    planner_profile: str = PLANNER_PROFILE,
    base_artifact_id: str | None = None,
    metadata: Mapping[str, object] | None = None,
) -> ArtifactOutputSpec:
    return ArtifactOutputSpec(
        owner=ArtifactOwner.project(project_id),
        payload_schema_version=EditPlanV1.SCHEMA_VERSION,
        content=plan.to_json_bytes(),
        media_type="application/json",
        variant_key=format_preset,
        display_name="Edit Plan",
        base_artifact_id=base_artifact_id,
        metadata={
            "change_kind": "fresh_plan",
            **(metadata or {}),
            **planner_metadata(result, planner_profile),
        },
    )


def plan_output_adapter(
    result: object, _context: RuntimeExecutionContext
) -> dict[str, ArtifactOutputSpec]:
    if not isinstance(result, ArtifactOutputSpec):
        raise ValueError("planning executor must return ArtifactOutputSpec")
    return {"plan": result}


@dataclass(frozen=True)
class PlanningExecutor:
    """Bind one planner configuration to its owning Runtime."""

    runtime: WorkflowRuntime
    planner: Planner
    planner_profile: str

    def __post_init__(self) -> None:
        if not callable(self.planner):
            raise ValueError("planner must be callable")
        if not isinstance(self.planner_profile, str) or not self.planner_profile.strip():
            raise ValueError("planner profile must be a nonempty string")

    def __call__(self, context: RuntimeExecutionContext) -> ArtifactOutputSpec:
        if context.stage_id != PLAN_STAGE_ID or not is_supported_editor_pin(context.project.workflow):
            raise ValueError("Planning executor requires the editor plan_source Stage")
        if any(not isinstance(ref, RuntimeRef) for ref in context.input_bindings.values()):
            raise ValueError("Planning requires a single reference for every bound input")
        captured = {
            ArtifactInputRef(slot, InputRefKind(ref.kind.value), ref.id)
            for slot, ref in context.input_bindings.items()
        }
        project_id = context.project.project_id
        inputs = current_plan_inputs(self.runtime, project_id)
        if captured != set(inputs.refs):
            raise StageNotRunnableError("Planning inputs changed before the provider call")
        plan, result = generate_plan(self.planner, inputs)
        if captured != set(current_plan_inputs(self.runtime, project_id).refs):
            raise StageNotRunnableError("Planning inputs changed during the provider call")
        return make_plan_output_spec(
            project_id,
            plan,
            result,
            format_preset=inputs.control.format_preset,
            planner_profile=self.planner_profile,
        )


def build_planning_executor(
    runtime: WorkflowRuntime,
    *,
    planner: Planner = plan_with_director,
    planner_profile: str = PLANNER_PROFILE,
) -> PlanningExecutor:
    return PlanningExecutor(runtime, planner, planner_profile)


def register_planning_executor(
    runtime: WorkflowRuntime,
    *,
    planner: Planner | None = None,
    planner_profile: str | None = None,
) -> PlanningExecutor:
    """Resolve or register the Runtime's single planning configuration."""
    try:
        executor = runtime.executors.resolve(PLAN_EXECUTOR_ID)
    except ExecutorNotFoundError:
        executor = build_planning_executor(
            runtime,
            planner=plan_with_director if planner is None else planner,
            planner_profile=PLANNER_PROFILE if planner_profile is None else planner_profile,
        )
        runtime.executors.register(PLAN_EXECUTOR_ID, executor)
    if not isinstance(executor, PlanningExecutor) or executor.runtime is not runtime:
        raise ValueError("Runtime already has an incompatible planning executor")
    if planner is not None and executor.planner is not planner:
        raise ValueError("Runtime already has a different planner")
    if planner_profile is not None and executor.planner_profile != planner_profile:
        raise ValueError("Runtime already has a different planner profile")
    return executor
