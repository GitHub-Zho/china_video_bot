from types import SimpleNamespace

import pytest

from artifacts import ArtifactRepository
from planning.capabilities import PlannerResult
from planning.control import (
    TIMELINE_EDITOR_WORKFLOW_PIN,
    DirectorControlService,
    DirectorControlV1,
    is_supported_editor_pin,
)
from planning.models import EditPlanScene
from planning.service import PlanningService, load_edit_plan_revision
from planning.workflow import build_editor_workflow, create_editor_project
from runtime import (
    ProjectService,
    RuntimeRepository,
    TaskOperation,
    TaskStatus,
    WorkflowCatalog,
    WorkflowPin,
    WorkflowRuntime,
)
from timeline.workflow import (
    build_timeline_workflow,
    create_timeline_project,
    register_timeline_workflow,
)
from understanding import (
    TranscriptV1,
    analysis_output_adapter,
    build_understanding_workflow,
    create_understanding_project,
    effective_segments,
    register_understanding_executors,
    transcript_output_adapter,
)
from workflow import ArtifactSlotDefinition, Cardinality, ExecutorRegistry


def test_timeline_workflow_appends_one_stage_with_exact_artifact_slots():
    original = build_editor_workflow()
    timeline = build_timeline_workflow()
    assert (timeline.workflow_id, timeline.workflow_version, timeline.mode) == (
        "video_grounded.editor", "1.1", "video_grounded",
    )
    assert timeline.stages[:-1] == original.stages
    assert timeline.topological_stage_ids() == (
        "transcribe_source", "analyze_source", "plan_source", "build_timeline",
    )
    stage = timeline.stages[-1]
    assert (stage.phase, stage.executor, stage.depends_on, stage.approval_required) == (
        "timeline", "video_grounded.editor.build_timeline", ("analyze_source", "plan_source"), True,
    )
    assert stage.inputs == {
        "understanding": ArtifactSlotDefinition("video_understanding", Cardinality.ONE),
        "plan": ArtifactSlotDefinition("edit_plan", Cardinality.ONE),
        "source_video": ArtifactSlotDefinition("prepared_source_video", Cardinality.ONE),
    }
    assert stage.outputs == {"timeline": ArtifactSlotDefinition("timeline", Cardinality.ONE)}


def test_new_registration_reopens_all_three_projects_with_their_original_pins(tmp_path):
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    runtime_root = tmp_path / "runtime"
    existing = (build_understanding_workflow(), build_editor_workflow())
    catalog = WorkflowCatalog(existing)
    projects = ProjectService(RuntimeRepository(runtime_root), catalog, artifacts)
    understanding = create_understanding_project(projects, "Understand", "asset_video")
    editor = create_editor_project(projects, "Edit", "asset_video")
    register_timeline_workflow(catalog)
    timeline = create_timeline_project(projects, "Cut", "asset_video", project_id="proj_timeline")

    reopened_catalog = WorkflowCatalog(existing)
    register_timeline_workflow(reopened_catalog)
    reopened = ProjectService(RuntimeRepository(runtime_root), reopened_catalog, artifacts)
    for original, expected_pin in (
        (understanding, WorkflowPin("video_grounded.understand", "1.0")),
        (editor, WorkflowPin("video_grounded.editor", "1.0")),
        (timeline, WorkflowPin("video_grounded.editor", "1.1")),
    ):
        record = reopened.open_project(original.project_id)
        assert record.workflow == expected_pin
        assert record.source_bindings == {"primary_video": "asset_video"}
        assert record.stage_runs == original.stage_runs
    assert timeline.project_id == "proj_timeline"
    assert "build_timeline" in timeline.stage_runs
    assert "build_timeline" not in editor.stage_runs
    assert "build_timeline" not in understanding.stage_runs


def test_planning_accepts_default_editor_and_timeline_pins_but_not_unknown_workflows():
    assert TIMELINE_EDITOR_WORKFLOW_PIN == WorkflowPin("video_grounded.editor", "1.1")
    assert is_supported_editor_pin(TIMELINE_EDITOR_WORKFLOW_PIN)
    assert is_supported_editor_pin(WorkflowPin("video_grounded.editor", "1.0"))
    assert not is_supported_editor_pin(WorkflowPin("video_grounded.editor", "1.3"))
    assert not is_supported_editor_pin(WorkflowPin("video_grounded.understand", "1.0"))


def _fixture_planner(request):
    scene = EditPlanScene(
        scene_id="scene_00000000-0000-4000-8000-000000000001",
        role="body",
        narration="Example source narration",
        target_duration_sec=2,
        source_segment_ids=tuple(seg.segment_id for seg in effective_segments(request.understanding)),
        visual_intent="Show the first step",
        media_strategy="source",
        emotion=None,
        pacing=None,
        overlay_text=None,
        stock_query=None,
        generation_prompt=None,
    )
    return PlannerResult((scene,), "fixture", "fixture")


@pytest.mark.parametrize("editor_version", ["1.0", "1.1"])
def test_both_editor_pins_can_save_select_approve_and_reuse_a_plan(tmp_path, editor_version):
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    repository = RuntimeRepository(tmp_path / "runtime")
    catalog = WorkflowCatalog((build_editor_workflow(),))
    register_timeline_workflow(catalog)
    registry = ExecutorRegistry()
    register_understanding_executors(
        registry,
        transcriber=lambda _uri: TranscriptV1(20, None, "no_speech", ()),
        analyzer=lambda _uri, _topic: SimpleNamespace(
            summary="A cooking technique.",
            steps=[SimpleNamespace(start_sec=0, action="Arrange the ingredients.")],
        ),
        asset_resolver=lambda _asset_id: "https://example.com/video",
        artifacts=artifacts,
    )
    runtime = WorkflowRuntime(repository, catalog, artifacts, registry)
    create = create_editor_project if editor_version == "1.0" else create_timeline_project
    project = create(runtime.projects, "Editor", "asset_video")
    project_id = project.project_id
    transcript = runtime.execute_stage(
        project_id, "transcribe_source", output_adapter=transcript_output_adapter,
    )
    understanding = runtime.execute_stage(
        project_id, "analyze_source", output_adapter=analysis_output_adapter,
    )
    assert transcript.status is TaskStatus.SUCCEEDED
    assert understanding.status is TaskStatus.SUCCEEDED
    runtime.projects.approve_stage(project_id, "analyze_source")

    controls = DirectorControlService(runtime.projects)
    control = DirectorControlV1("Explain the first step", "info", 2, "en")
    saved_control = controls.save_version(project_id, control)
    controls.select(project_id, saved_control.artifact_id)
    planning = PlanningService(runtime, planner=_fixture_planner)
    attempt = planning.run_fresh_plan(project_id)
    assert attempt.status is TaskStatus.SUCCEEDED, attempt.error
    artifact_id = attempt.output_bindings["plan"]

    draft = planning.draft_from(project_id, artifact_id)
    candidate = planning.save_review_version(project_id, artifact_id, draft)
    planning.set_active_plan(project_id, candidate.artifact_id)
    approval = planning.approve_plan(project_id, candidate.artifact_id).approval
    assert approval.approved_outputs == {"plan": candidate.artifact_id}
    reuse = planning.reuse_plan(project_id, candidate.artifact_id)
    assert (reuse.operation, reuse.status) == (TaskOperation.REUSE, TaskStatus.SUCCEEDED)
    assert reuse.output_bindings == {"plan": candidate.artifact_id}

    revision, payload, inputs = load_edit_plan_revision(artifacts, project, candidate.artifact_id)
    assert revision.artifact_id == candidate.artifact_id
    assert payload.effective_scenes()[0].narration == "Example source narration"
    assert inputs.control == control
    assert {(ref.slot, ref.kind.value, ref.id) for ref in inputs.refs} == {
        ("primary_video", "asset", "asset_video"),
        ("understanding", "artifact", understanding.output_bindings["understanding"]),
        ("director_control", "artifact", saved_control.artifact_id),
    }
    other = create(runtime.projects, "Another Editor", "asset_video")
    with pytest.raises(ValueError, match="must belong to this Project"):
        load_edit_plan_revision(artifacts, other, candidate.artifact_id)
