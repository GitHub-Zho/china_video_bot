"""Opt-in workflow and Project creation for Preview v1."""

from __future__ import annotations

from planning.control import PREVIEW_EDITOR_WORKFLOW_PIN
from planning.workflow import PLAN_STAGE_ID
from runtime import ProjectRuntimeV1, ProjectService, WorkflowCatalog
from timeline.workflow import (
    PREPARED_VIDEO_TYPE,
    SOURCE_VIDEO_SLOT,
    TIMELINE_OUTPUT_SLOT,
    TIMELINE_STAGE_ID,
    TIMELINE_TYPE,
    build_timeline_workflow,
)
from understanding import PRIMARY_VIDEO_ROLE
from workflow import ArtifactSlotDefinition, Cardinality, StageDefinition, WorkflowDefinition


PREVIEW_STAGE_ID = "render_preview"
PREVIEW_EXECUTOR_ID = "video_grounded.editor.render_preview"
PREVIEW_OUTPUT_SLOT = "preview"
PREVIEW_TYPE = "preview_video"


def build_preview_workflow() -> WorkflowDefinition:
    timeline = build_timeline_workflow()
    return WorkflowDefinition(
        workflow_id=PREVIEW_EDITOR_WORKFLOW_PIN.workflow_id,
        workflow_version=PREVIEW_EDITOR_WORKFLOW_PIN.workflow_version,
        mode=timeline.mode,
        stages=(
            *timeline.stages,
            StageDefinition(
                stage_id=PREVIEW_STAGE_ID,
                phase="preview",
                executor=PREVIEW_EXECUTOR_ID,
                inputs={
                    TIMELINE_OUTPUT_SLOT: ArtifactSlotDefinition(TIMELINE_TYPE, Cardinality.ONE),
                    SOURCE_VIDEO_SLOT: ArtifactSlotDefinition(PREPARED_VIDEO_TYPE, Cardinality.ONE),
                },
                outputs={PREVIEW_OUTPUT_SLOT: ArtifactSlotDefinition(PREVIEW_TYPE, Cardinality.ONE)},
                depends_on=("analyze_source", PLAN_STAGE_ID, TIMELINE_STAGE_ID),
                approval_required=False,
            ),
        ),
    )


def register_preview_workflow(catalog: WorkflowCatalog) -> WorkflowDefinition:
    workflow = build_preview_workflow()
    catalog.register(workflow)
    return workflow


def create_preview_project(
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
        workflow_id=PREVIEW_EDITOR_WORKFLOW_PIN.workflow_id,
        workflow_version=PREVIEW_EDITOR_WORKFLOW_PIN.workflow_version,
        source_bindings={PRIMARY_VIDEO_ROLE: source_asset_id},
        project_id=project_id,
    )
