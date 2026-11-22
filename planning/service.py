"""Run and review exact-context Edit Plan revisions within one editor Project."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from artifacts import (
    ArtifactOwner,
    ArtifactProducer,
    ArtifactRepository,
    ArtifactRevision,
    ProducerKind,
    StorageMode,
)
from runtime import (
    ProjectLifecycleStatus,
    ProjectRuntimeV1,
    StageFreshness,
    StageNotRunnableError,
    StageRunV1,
    TaskAttemptV1,
    TaskOperation,
    TaskStatus,
    WorkflowRuntime,
)
from understanding import PRIMARY_VIDEO_ROLE

from .capabilities import Planner
from .control import is_supported_editor_pin
from .executors import (
    PlanInputs,
    current_plan_inputs,
    generate_plan,
    load_plan_inputs,
    plan_output_adapter,
    planner_metadata,
    register_planning_executor,
)
from .models import EDIT_PLAN_TYPE, EditPlanV1
from .review import EditPlanDraft
from .workflow import PLAN_EXECUTOR_ID, PLAN_STAGE_ID


def load_edit_plan_revision(
    artifacts: ArtifactRepository, project: ProjectRuntimeV1, artifact_id: str
) -> tuple[ArtifactRevision, EditPlanV1, PlanInputs]:
    """Validate a saved Plan and load its recorded context without configuring a planner."""
    revision = artifacts.get_revision(artifact_id)
    family = artifacts.get_family(revision.family_id)
    if family.owner != ArtifactOwner.project(project.project_id):
        raise ValueError("Edit Plan must belong to this Project")
    if (
        revision.deleted_at is not None
        or revision.purged_at is not None
        or family.artifact_type != EDIT_PLAN_TYPE
        or revision.artifact_type != EDIT_PLAN_TYPE
        or revision.payload_schema_version != EditPlanV1.SCHEMA_VERSION
    ):
        raise ValueError("revision must be a live edit_plan.v1 Artifact")
    inputs = load_plan_inputs(artifacts, project.project_id, revision.input_refs)
    source_ref = next(ref for ref in inputs.refs if ref.slot == PRIMARY_VIDEO_ROLE)
    if source_ref.id != project.source_bindings.get(PRIMARY_VIDEO_ROLE):
        raise ValueError("plan context must match this Project's primary source")
    if family.variant_key != inputs.control.format_preset:
        raise ValueError("Edit Plan Family variant must match its Director Control format")
    payload = EditPlanV1.from_json_bytes(artifacts.resolve_content(artifact_id).read_bytes())
    payload.validate_context(inputs.understanding, inputs.control)
    return revision, payload, inputs


class PlanningService:
    """Compose one planner and the public Artifact and Runtime APIs."""

    def __init__(
        self,
        runtime: WorkflowRuntime,
        *,
        planner: Planner | None = None,
        planner_profile: str | None = None,
    ) -> None:
        if not isinstance(runtime, WorkflowRuntime):
            raise ValueError("runtime must be WorkflowRuntime")
        self.runtime = runtime
        self.projects = runtime.projects
        self.artifacts = runtime.artifacts
        self._executor = register_planning_executor(
            runtime, planner=planner, planner_profile=planner_profile
        )

    def run_fresh_plan(
        self, project_id: str, *, base_artifact_id: str | None = None
    ) -> TaskAttemptV1:
        project = self._require_runnable(project_id)
        adapter = plan_output_adapter
        if base_artifact_id is not None:
            base, _, saved_inputs = self._load_plan(project, base_artifact_id)
            inputs = current_plan_inputs(self.runtime, project_id)
            if inputs.control.format_preset != saved_inputs.control.format_preset:
                raise ValueError("a Fresh Plan lineage parent must be in the same Family")

            def with_parent(result, context):
                outputs = plan_output_adapter(result, context)
                spec = outputs["plan"]
                if spec.variant_key != saved_inputs.control.format_preset:
                    raise ValueError("a Fresh Plan lineage parent must be in the same Family")
                return {"plan": replace(
                    spec,
                    base_artifact_id=base.artifact_id,
                    metadata={**spec.metadata, "base_artifact_id": base.artifact_id},
                )}

            adapter = with_parent
        return self.runtime.execute_stage(project_id, PLAN_STAGE_ID, output_adapter=adapter)

    def load_payload(self, project_id: str, artifact_id: str) -> EditPlanV1:
        project = self._editor_project(project_id, require_active=False)
        _, payload, _ = self._load_plan(project, artifact_id)
        return payload

    def draft_from(self, project_id: str, artifact_id: str) -> EditPlanDraft:
        return EditPlanDraft.from_payload(self.load_payload(project_id, artifact_id))

    def save_review_version(
        self, project_id: str, base_artifact_id: str, draft: EditPlanDraft
    ) -> ArtifactRevision:
        project = self._editor_project(project_id)
        if not isinstance(draft, EditPlanDraft):
            raise ValueError("draft must be EditPlanDraft")
        base, original, inputs = self._load_plan(project, base_artifact_id)
        payload = draft.to_payload()
        if original.ai_baseline != payload.ai_baseline:
            raise ValueError("review drafts must preserve the base AI plan")
        payload.validate_context(inputs.understanding, inputs.control)
        return self._save_child(
            base,
            payload,
            ArtifactProducer(ProducerKind.HUMAN, project_id=project_id),
            {**base.metadata, "change_kind": "human_edit"},
        )

    def set_active_plan(self, project_id: str, artifact_id: str) -> ProjectRuntimeV1:
        project = self._editor_project(project_id)
        self._load_plan(project, artifact_id)
        return self.projects.set_active(project_id, PLAN_STAGE_ID, "plan", artifact_id)

    def approve_plan(self, project_id: str, artifact_id: str) -> StageRunV1:
        approved = None

        def approve(project: ProjectRuntimeV1) -> ProjectRuntimeV1:
            nonlocal approved
            self._validate_editor_project(project, require_active=True)
            active = project.artifact_bindings.stage_outputs.get(PLAN_STAGE_ID, {}).get("plan")
            if active != artifact_id:
                raise ValueError("only the exact Active plan can be approved")
            view = self.runtime.states.get_view(project_id, PLAN_STAGE_ID)
            if view.freshness is not StageFreshness.FRESH:
                raise ValueError("approval requires a fresh Active plan")
            _, _, saved_inputs = self._load_plan(project, artifact_id)
            current = current_plan_inputs(self.runtime, project_id)
            self._require_same_inputs(saved_inputs, current)
            approved = self.projects.approve_stage(project_id, PLAN_STAGE_ID)
            return project

        # Protect the checked Active selection from concurrent Project updates.
        self.runtime.repository.update_project(project_id, approve)
        assert approved is not None
        return approved

    def reuse_plan(self, project_id: str, artifact_id: str) -> TaskAttemptV1:
        project = self._require_runnable(project_id)
        revision, _, saved_inputs = self._load_plan(project, artifact_id)
        current = current_plan_inputs(self.runtime, project_id)
        self._require_same_inputs(saved_inputs, current)
        if revision.metadata.get("planner_profile") != self._executor.planner_profile:
            raise ValueError("plan planner profile is incompatible with this Project run")
        return self.runtime.reuse_stage_outputs(project_id, PLAN_STAGE_ID, {"plan": artifact_id})

    def regenerate_plan(self, project_id: str, base_artifact_id: str) -> TaskAttemptV1:
        return self._regenerate(project_id, base_artifact_id, scene_ids=None)

    def regenerate_scenes(
        self, project_id: str, base_artifact_id: str, scene_ids: Sequence[str]
    ) -> TaskAttemptV1:
        if isinstance(scene_ids, (str, bytes)) or not isinstance(scene_ids, Sequence):
            raise ValueError("partial regeneration needs a sequence of scene IDs")
        return self._regenerate(project_id, base_artifact_id, scene_ids=tuple(scene_ids))

    def _regenerate(
        self, project_id: str, base_artifact_id: str, *, scene_ids: tuple[str, ...] | None
    ) -> TaskAttemptV1:
        project = self._require_runnable(project_id)
        base, payload, saved_inputs = self._load_plan(project, base_artifact_id)
        inputs = current_plan_inputs(self.runtime, project_id)
        self._require_same_inputs(saved_inputs, inputs)
        visible_ids = tuple(
            scene.scene_id for scene in payload.ai_baseline.scenes
            if scene.scene_id not in payload.human_review.removed_scene_ids
        )
        selected = visible_ids if scene_ids is None else scene_ids
        if (
            not selected
            or any(not isinstance(scene_id, str) for scene_id in selected)
            or len(set(selected)) != len(selected)
            or not set(selected).issubset(visible_ids)
        ):
            raise ValueError("regeneration needs unique IDs of visible baseline scenes")
        mode = "normal" if scene_ids is None else "partial"

        bindings = self.runtime.states.bindings
        workflow = self.projects.workflow_for(project)
        if set(bindings.expected_input_refs(project, workflow, PLAN_STAGE_ID)) != set(inputs.refs):
            raise ValueError("plan input context changed before regeneration")
        stage_run_id = project.stage_runs[PLAN_STAGE_ID]
        task = self.runtime.tasks.queue(
            stage_run_id,
            operation=TaskOperation.EXECUTE,
            executor_id=PLAN_EXECUTOR_ID,
            input_bindings=bindings.resolve_stage_inputs(project, workflow, PLAN_STAGE_ID),
        )
        task = self.runtime.tasks.start(task.task_id)
        if task.status is TaskStatus.CANCELLED:
            return task

        try:
            self._require_same_inputs(inputs, current_plan_inputs(self.runtime, project_id))
            regenerated, result = generate_plan(
                self._executor.planner, inputs, base=payload, scene_ids=selected
            )
            metadata = {
                **planner_metadata(result, planner_profile=self._executor.planner_profile),
                "change_kind": f"{mode}_regeneration",
                "regeneration_mode": mode,
                "base_artifact_id": base.artifact_id,
                "selected_scene_ids": selected,
            }
            completed = None

            def save(project_snapshot: ProjectRuntimeV1) -> ProjectRuntimeV1:
                nonlocal completed
                current_task = self.runtime.repository.get_task_attempt(task.task_id)
                if current_task.status is not TaskStatus.RUNNING:
                    completed = current_task
                    return project_snapshot
                if current_task.cancel_requested_at is not None:
                    completed = self.runtime.tasks.cancel(task.task_id)
                    return project_snapshot
                self._require_same_inputs(inputs, current_plan_inputs(self.runtime, project_id))
                revision = self._save_child(
                    base,
                    regenerated,
                    ArtifactProducer(
                        ProducerKind.EXECUTOR,
                        executor_id=PLAN_EXECUTOR_ID,
                        project_id=project_id,
                        stage_run_id=stage_run_id,
                    ),
                    metadata,
                )
                completed = self.runtime.tasks.succeed(task.task_id, {"plan": revision.artifact_id})
                return project_snapshot

            self.runtime.repository.update_project(project_id, save)
            assert completed is not None
            return completed
        except Exception:
            current_task = self.runtime.repository.get_task_attempt(task.task_id)
            if current_task.status is not TaskStatus.RUNNING:
                return current_task
            if current_task.cancel_requested_at is not None:
                return self.runtime.tasks.cancel(task.task_id)
            return self.runtime.tasks.fail(
                task.task_id,
                code="plan_regeneration_failed",
                message="Plan regeneration failed or its inputs changed",
            )

    def _load_plan(
        self, project: ProjectRuntimeV1, artifact_id: str
    ) -> tuple[ArtifactRevision, EditPlanV1, PlanInputs]:
        return load_edit_plan_revision(self.artifacts, project, artifact_id)

    def _save_child(
        self, base: ArtifactRevision, payload: EditPlanV1, producer: ArtifactProducer, metadata: dict
    ) -> ArtifactRevision:
        draft = self.artifacts.create_draft(base.family_id, base_artifact_id=base.artifact_id)
        draft.payload_schema_version = EditPlanV1.SCHEMA_VERSION
        draft.producer = producer
        draft.input_refs = base.input_refs
        draft.metadata = metadata
        draft.replace_content(payload.to_json_bytes(), media_type="application/json", storage=StorageMode.BLOB)
        return self.artifacts.save_revision(draft)

    @staticmethod
    def _require_same_inputs(saved: PlanInputs, current: PlanInputs) -> None:
        if set(saved.refs) != set(current.refs):
            raise ValueError("plan input context differs from the current inputs")

    def _require_runnable(self, project_id: str) -> ProjectRuntimeV1:
        project = self._editor_project(project_id)
        if "understanding" in project.artifact_bindings.project_inputs:
            raise ValueError("understanding must come from the upstream Stage output")
        view = self.runtime.states.get_view(project_id, PLAN_STAGE_ID)
        if not view.runnable:
            blockers = ", ".join(view.blocked_by)
            raise StageNotRunnableError(f"Stage {PLAN_STAGE_ID} is blocked by {blockers}")
        return project

    def _editor_project(self, project_id: str, *, require_active: bool = True) -> ProjectRuntimeV1:
        project = self.projects.get_project(project_id)
        self._validate_editor_project(project, require_active=require_active)
        return project

    @staticmethod
    def _validate_editor_project(project: ProjectRuntimeV1, *, require_active: bool) -> None:
        if not is_supported_editor_pin(project.workflow):
            raise ValueError("Planning requires video_grounded.editor@1.0, @1.1, or @1.2")
        if project.deleted_at is not None or (
            require_active and project.lifecycle_status is not ProjectLifecycleStatus.ACTIVE
        ):
            raise ValueError("Planning changes require an active Project")
