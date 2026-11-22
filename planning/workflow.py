"""Pinned workflow and Project creation for the grounded editor."""

from __future__ import annotations

from runtime import ProjectRuntimeV1, ProjectService, WorkflowCatalog
from understanding import PRIMARY_VIDEO_ROLE, build_understanding_workflow
from workflow import ArtifactSlotDefinition, Cardinality, StageDefinition, WorkflowDefinition

from .control import DIRECTOR_CONTROL_TYPE, EDITOR_WORKFLOW_PIN


PLAN_STAGE_ID = "plan_source"
PLAN_EXECUTOR_ID = "video_grounded.editor.plan_source"


def build_editor_workflow() -> WorkflowDefinition:
    understanding = build_understanding_workflow()
    return WorkflowDefinition(
        workflow_id=EDITOR_WORKFLOW_PIN.workflow_id,
        workflow_version=EDITOR_WORKFLOW_PIN.workflow_version,
        mode=understanding.mode,
        stages=(
            *understanding.stages[:2],
            StageDefinition(
                stage_id=PLAN_STAGE_ID,
                phase="plan",
                executor=PLAN_EXECUTOR_ID,
                inputs={
                    "understanding": ArtifactSlotDefinition(
                        "video_understanding", Cardinality.ONE
                    ),
                    DIRECTOR_CONTROL_TYPE: ArtifactSlotDefinition(
                        DIRECTOR_CONTROL_TYPE, Cardinality.ONE
                    ),
                },
                outputs={"plan": ArtifactSlotDefinition("edit_plan", Cardinality.ONE)},
                depends_on=("analyze_source",),
                approval_required=True,
                ui_component="edit_plan_editor",
            ),
        ),
    )


def register_editor_workflow(catalog: WorkflowCatalog) -> WorkflowDefinition:
    workflow = build_editor_workflow()
    catalog.register(workflow)
    return workflow


def create_editor_project(
    projects: ProjectService,
    display_name: str,
    source_asset_id: str,
    *,
    project_id: str | None = None,
) -> ProjectRuntimeV1:
    if not isinstance(source_asset_id, str) or not source_asset_id.strip():
        raise ValueError("source_asset_id must be a non-empty string")
    return projects.create_project(
        display_name,
        workflow_id=EDITOR_WORKFLOW_PIN.workflow_id,
        workflow_version=EDITOR_WORKFLOW_PIN.workflow_version,
        source_bindings={PRIMARY_VIDEO_ROLE: source_asset_id},
        project_id=project_id,
    )
