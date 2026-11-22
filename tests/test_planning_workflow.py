from types import SimpleNamespace

import pytest

from artifacts import ArtifactOwner, ArtifactRepository
from planning.control import DirectorControlService, DirectorControlV1
from planning.workflow import (
    build_editor_workflow,
    create_editor_project,
    register_editor_workflow,
)
from runtime import (
    ArtifactOutputSpec,
    ProjectService,
    RuntimeRepository,
    StageFreshness,
    StageNotRunnableError,
    StageReview,
    TaskStatus,
    WorkflowCatalog,
    WorkflowPin,
    WorkflowRuntime,
)
from understanding import (
    TranscriptV1,
    analysis_output_adapter,
    build_understanding_workflow,
    create_understanding_project,
    register_understanding_executors,
    register_understanding_workflow,
    transcript_output_adapter,
)
from workflow import ArtifactSlotDefinition, Cardinality, ExecutorRegistry, StageDefinition


def test_editor_workflow_preserves_upstream_stages_and_declares_its_own_plan():
    understand = build_understanding_workflow()
    editor = build_editor_workflow()

    assert (editor.workflow_id, editor.workflow_version, editor.mode) == (
        "video_grounded.editor", "1.0", "video_grounded",
    )
    assert editor.stages[:2] == understand.stages[:2]
    assert editor.topological_stage_ids() == (
        "transcribe_source", "analyze_source", "plan_source",
    )
    assert editor.stages[2] == StageDefinition(
        stage_id="plan_source",
        phase="plan",
        executor="video_grounded.editor.plan_source",
        inputs={
            "understanding": ArtifactSlotDefinition("video_understanding", Cardinality.ONE),
            "director_control": ArtifactSlotDefinition("director_control", Cardinality.ONE),
        },
        outputs={"plan": ArtifactSlotDefinition("edit_plan", Cardinality.ONE)},
        depends_on=("analyze_source",),
        approval_required=True,
        ui_component="edit_plan_editor",
    )
    assert understand.stages[2].executor == "video_grounded.plan_source"
    assert set(understand.stages[2].inputs) == {"understanding"}


def test_editor_and_existing_understand_projects_reopen_with_their_own_pins(tmp_path):
    runtime_root = tmp_path / "runtime"
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    catalog = WorkflowCatalog((build_understanding_workflow(),))
    projects = ProjectService(RuntimeRepository(runtime_root), catalog, artifacts)
    understand = create_understanding_project(projects, "Understand", "asset_video")
    register_editor_workflow(catalog)
    editor = create_editor_project(
        projects, "Editor", "asset_video", project_id="proj_editor"
    )

    reopened_catalog = WorkflowCatalog()
    register_editor_workflow(reopened_catalog)
    register_understanding_workflow(reopened_catalog)
    reopened = ProjectService(RuntimeRepository(runtime_root), reopened_catalog, artifacts)
    reopened_understand = reopened.open_project(understand.project_id)
    reopened_editor = reopened.open_project("proj_editor")

    assert reopened_understand.workflow == WorkflowPin("video_grounded.understand", "1.0")
    assert reopened_editor.workflow == WorkflowPin("video_grounded.editor", "1.0")
    assert reopened_editor.source_bindings == {"primary_video": "asset_video"}
    assert reopened_understand.stage_runs == understand.stage_runs
    assert reopened_editor.stage_runs == editor.stage_runs


def test_editor_plan_gate_tracks_exact_control_and_fresh_approved_understanding(tmp_path):
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    repository = RuntimeRepository(tmp_path / "runtime")
    catalog = WorkflowCatalog((build_editor_workflow(),))
    projects = ProjectService(repository, catalog, artifacts)
    project = create_editor_project(projects, "Editor", "asset_video")
    project_id = project.project_id
    registry = ExecutorRegistry()
    register_understanding_executors(
        registry,
        transcriber=lambda _uri: TranscriptV1(20.0, None, "no_speech", ()),
        analyzer=lambda _uri, _topic: SimpleNamespace(
            summary="The source shows how to prepare the ingredients.",
            steps=[SimpleNamespace(start_sec=0, action="Arrange the ingredients.")],
        ),
        asset_resolver=lambda _asset_id: "https://example.com/video",
        artifacts=artifacts,
    )
    registry.register(
        "video_grounded.editor.plan_source",
        lambda _context: ArtifactOutputSpec(
            owner=ArtifactOwner.project(project_id),
            payload_schema_version="edit_plan.v1",
            content=b"{}",
            media_type="application/json",
        ),
    )
    runtime = WorkflowRuntime(repository, catalog, artifacts, registry, projects=projects)

    def execute_plan():
        return runtime.execute_stage(
            project_id, "plan_source", output_adapter=lambda spec, _context: {"plan": spec}
        )

    transcript = runtime.execute_stage(
        project_id, "transcribe_source", output_adapter=transcript_output_adapter
    )
    understanding = runtime.execute_stage(
        project_id, "analyze_source", output_adapter=analysis_output_adapter
    )
    assert transcript.status is TaskStatus.SUCCEEDED
    assert understanding.status is TaskStatus.SUCCEEDED
    assert runtime.states.blocked_by(project_id, "plan_source") == (
        "analyze_source", "input:director_control",
    )

    projects.approve_stage(project_id, "analyze_source")
    assert runtime.states.blocked_by(project_id, "plan_source") == ("input:director_control",)
    with pytest.raises(StageNotRunnableError):
        execute_plan()

    controls = DirectorControlService(projects)
    control = DirectorControlV1("Explain the process", "info", 20, "en")
    original = controls.save_version(project_id, control)
    controls.select(project_id, original.artifact_id)
    assert runtime.states.can_run_stage(project_id, "plan_source")

    plan = execute_plan()
    assert plan.status is TaskStatus.SUCCEEDED
    plan_view = runtime.states.get_view(project_id, "plan_source")
    assert plan_view.freshness is StageFreshness.FRESH
    assert plan_view.review is StageReview.NEEDS_REVIEW

    replacement = controls.save_version(project_id, control, base_artifact_id=original.artifact_id)
    controls.select(project_id, replacement.artifact_id)
    assert runtime.states.get_view(project_id, "plan_source").freshness is StageFreshness.STALE
    controls.select(project_id, original.artifact_id)
    assert runtime.states.get_view(project_id, "plan_source").freshness is StageFreshness.FRESH

    new_transcript = runtime.execute_stage(
        project_id, "transcribe_source", output_adapter=transcript_output_adapter
    )
    assert new_transcript.status is TaskStatus.SUCCEEDED
    projects.set_active(
        project_id, "transcribe_source", "transcript", new_transcript.output_bindings["transcript"]
    )
    assert runtime.states.blocked_by(project_id, "plan_source") == ("analyze_source",)
    with pytest.raises(StageNotRunnableError):
        execute_plan()
