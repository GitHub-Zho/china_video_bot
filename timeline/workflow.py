"""Pinned workflow and Project creation for Timeline v1."""

from __future__ import annotations

from planning.control import TIMELINE_EDITOR_WORKFLOW_PIN
from planning.models import EDIT_PLAN_TYPE
from planning.workflow import PLAN_STAGE_ID, build_editor_workflow
from runtime import ProjectRuntimeV1, ProjectService, WorkflowCatalog
from understanding import PRIMARY_VIDEO_ROLE
from workflow import ArtifactSlotDefinition, Cardinality, StageDefinition, WorkflowDefinition

from .models import TIMELINE_TYPE


TIMELINE_STAGE_ID = "build_timeline"
TIMELINE_EXECUTOR_ID = "video_grounded.editor.build_timeline"
TIMELINE_OUTPUT_SLOT = "timeline"
SOURCE_VIDEO_SLOT = "source_video"
PREPARED_VIDEO_TYPE = "prepared_source_video"


def build_timeline_workflow() -> WorkflowDefinition:
    editor = build_editor_workflow()
    return WorkflowDefinition(
        workflow_id=TIMELINE_EDITOR_WORKFLOW_PIN.workflow_id,
        workflow_version=TIMELINE_EDITOR_WORKFLOW_PIN.workflow_version,
        mode=editor.mode,
        stages=(
            *editor.stages,
            StageDefinition(
                stage_id=TIMELINE_STAGE_ID,
                phase="timeline",
                executor=TIMELINE_EXECUTOR_ID,
                inputs={
                    "understanding": ArtifactSlotDefinition("video_understanding", Cardinality.ONE),
                    "plan": ArtifactSlotDefinition(EDIT_PLAN_TYPE, Cardinality.ONE),
                    SOURCE_VIDEO_SLOT: ArtifactSlotDefinition(PREPARED_VIDEO_TYPE, Cardinality.ONE),
                },
                outputs={TIMELINE_OUTPUT_SLOT: ArtifactSlotDefinition(TIMELINE_TYPE, Cardinality.ONE)},
                depends_on=("analyze_source", PLAN_STAGE_ID),
                approval_required=True,
            ),
        ),
    )


def register_timeline_workflow(catalog: WorkflowCatalog) -> WorkflowDefinition:
    workflow = build_timeline_workflow()
    catalog.register(workflow)
    return workflow


def create_timeline_project(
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
        workflow_id=TIMELINE_EDITOR_WORKFLOW_PIN.workflow_id,
        workflow_version=TIMELINE_EDITOR_WORKFLOW_PIN.workflow_version,
        source_bindings={PRIMARY_VIDEO_ROLE: source_asset_id},
        project_id=project_id,
    )
