from types import SimpleNamespace

import pytest

from artifacts import ArtifactInputRef, ArtifactRepository, InputRefKind
from planning.capabilities import PlannerResult
from planning.control import DirectorControlService, DirectorControlV1, is_supported_editor_pin
from planning.models import EditPlanScene
from planning.service import PlanningService
from planning.workflow import build_editor_workflow, create_editor_project
from preview.workflow import build_preview_workflow, create_preview_project, register_preview_workflow
from runtime import ProjectService, RuntimeRepository, StageReview, TaskOperation, TaskStatus
from runtime import WorkflowCatalog, WorkflowPin, WorkflowRuntime
from timeline.prepared import PreparedSourceService, PreparedVideo
from timeline.service import TimelineService
from timeline.workflow import build_timeline_workflow, create_timeline_project
from understanding import TranscriptV1, analysis_output_adapter, build_understanding_workflow
from understanding import create_understanding_project, effective_segments
from understanding import register_understanding_executors, transcript_output_adapter
from workflow import ArtifactSlotDefinition, Cardinality, ExecutorRegistry


def test_preview_workflow_appends_one_stage_without_changing_timeline_pipeline():
    timeline = build_timeline_workflow()
    preview = build_preview_workflow()
    assert (preview.workflow_id, preview.workflow_version, preview.mode) == (
        "video_grounded.editor", "1.2", "video_grounded",
    )
    assert preview.stages[:-1] == timeline.stages
    stage = preview.stages[-1]
    assert (stage.stage_id, stage.phase, stage.executor) == (
        "render_preview", "preview", "video_grounded.editor.render_preview",
    )
    assert stage.depends_on == ("analyze_source", "plan_source", "build_timeline")
    assert not stage.approval_required
    assert stage.inputs == {
        "timeline": ArtifactSlotDefinition("timeline", Cardinality.ONE),
        "source_video": ArtifactSlotDefinition("prepared_source_video", Cardinality.ONE),
    }
    assert stage.outputs == {"preview": ArtifactSlotDefinition("preview_video", Cardinality.ONE)}


def test_preview_is_opt_in_and_prior_projects_reopen_on_original_pins(tmp_path):
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    runtime_root = tmp_path / "runtime"
    existing = (build_understanding_workflow(), build_editor_workflow(), build_timeline_workflow())
    catalog = WorkflowCatalog(existing)
    projects = ProjectService(RuntimeRepository(runtime_root), catalog, artifacts)
    understanding = create_understanding_project(projects, "Understand", "asset_source")
    editor = create_editor_project(projects, "Edit", "asset_source")
    timeline = create_timeline_project(projects, "Cut", "asset_source")

    register_preview_workflow(catalog)
    preview = create_preview_project(projects, "Preview", "asset_source", project_id="proj_preview")
    assert preview.project_id == "proj_preview"
    with pytest.raises(ValueError, match="source_asset_id"):
        create_preview_project(projects, "Missing source", " ")

    reopened_catalog = WorkflowCatalog(existing)
    register_preview_workflow(reopened_catalog)
    reopened = ProjectService(RuntimeRepository(runtime_root), reopened_catalog, artifacts)
    for original, pin, includes_preview in (
        (understanding, WorkflowPin("video_grounded.understand", "1.0"), False),
        (editor, WorkflowPin("video_grounded.editor", "1.0"), False),
        (timeline, WorkflowPin("video_grounded.editor", "1.1"), False),
        (preview, WorkflowPin("video_grounded.editor", "1.2"), True),
    ):
        record = reopened.open_project(original.project_id)
        assert record.workflow == pin
        assert record.source_bindings == {"primary_video": "asset_source"}
        assert record.stage_runs == original.stage_runs
        assert ("render_preview" in record.stage_runs) is includes_preview
    assert create_editor_project(reopened, "New editor", "asset_source").workflow == editor.workflow
    assert create_timeline_project(reopened, "New timeline", "asset_source").workflow == timeline.workflow


def test_supported_editor_pins_include_preview_without_admitting_unknown_versions():
    assert is_supported_editor_pin(WorkflowPin("video_grounded.editor", "1.2"))
    assert not is_supported_editor_pin(WorkflowPin("video_grounded.editor", "1.3"))
    assert not is_supported_editor_pin(WorkflowPin("video_grounded.understand", "1.2"))


def _planner(request):
    segment, = effective_segments(request.understanding)
    return PlannerResult((EditPlanScene(
        scene_id="scene_00000000-0000-4000-8000-000000000001",
        role="body",
        narration="Slice the ginger.",
        target_duration_sec=2,
        source_segment_ids=(segment.segment_id,),
        visual_intent="Show the knife technique.",
        media_strategy="source",
        emotion=None,
        pacing=None,
        overlay_text=None,
        stock_query=None,
        generation_prompt=None,
    ),), "fixture", "fixture")


def test_preview_pin_runs_the_existing_director_and_timeline_apis(tmp_path):
    catalog = WorkflowCatalog()
    register_preview_workflow(catalog)
    runtime = WorkflowRuntime(
        RuntimeRepository(tmp_path / "runtime"), catalog,
        ArtifactRepository(tmp_path / "artifacts"), ExecutorRegistry(),
    )
    register_understanding_executors(
        runtime.executors,
        transcriber=lambda _: TranscriptV1(10, None, "no_speech", ()),
        analyzer=lambda *_: SimpleNamespace(
            summary="Ginger preparation",
            steps=[SimpleNamespace(start_sec=1.5, action="Slice ginger.")],
        ),
        asset_resolver=lambda _: "local-video.mp4",
        artifacts=runtime.artifacts,
    )
    project_id = create_preview_project(runtime.projects, "Preview", "asset_source").project_id
    transcript = runtime.execute_stage(project_id, "transcribe_source", output_adapter=transcript_output_adapter)
    analysis = runtime.execute_stage(project_id, "analyze_source", output_adapter=analysis_output_adapter)
    assert transcript.status is TaskStatus.SUCCEEDED, transcript.error
    assert analysis.status is TaskStatus.SUCCEEDED, analysis.error
    analysis_approval = runtime.projects.approve_stage(project_id, "analyze_source").approval

    controls = DirectorControlService(runtime.projects)
    control = controls.save_version(project_id, DirectorControlV1("Teach ginger prep", "info", 2, "en"))
    controls.select(project_id, control.artifact_id)
    planning = PlanningService(runtime, planner=_planner)
    plan = planning.run_fresh_plan(project_id)
    assert plan.status is TaskStatus.SUCCEEDED, plan.error
    plan_id = plan.output_bindings["plan"]
    reviewed = planning.save_review_version(project_id, plan_id, planning.draft_from(project_id, plan_id))
    planning.set_active_plan(project_id, reviewed.artifact_id)
    plan_approval = planning.approve_plan(project_id, reviewed.artifact_id).approval
    assert plan_approval.approved_outputs == {"plan": reviewed.artifact_id}
    reuse = planning.reuse_plan(project_id, reviewed.artifact_id)
    assert (reuse.operation, reuse.status) == (TaskOperation.REUSE, TaskStatus.SUCCEEDED)

    media = PreparedSourceService(runtime.projects, probe=lambda _: PreparedVideo(10_000_000, 10_000_000, 0))
    video = media.import_video("asset_source", b"fixture media")
    project = media.select(project_id, video.artifact_id)
    assert project.artifact_bindings.project_inputs["source_video"] == video.artifact_id

    timeline = TimelineService(runtime)
    first = timeline.build_timeline(project_id)
    assert first.status is TaskStatus.SUCCEEDED, first.error
    candidate = timeline.build_timeline(project_id)
    assert candidate.status is TaskStatus.SUCCEEDED, candidate.error
    timeline_id = candidate.output_bindings["timeline"]
    timeline.set_active(project_id, timeline_id)
    assert not runtime.states.get_view(project_id, "render_preview").runnable
    approval = timeline.approve(project_id, timeline_id).approval
    assert approval.approved_outputs == {"timeline": timeline_id}
    clip, = timeline.load_payload(project_id, timeline_id).clips
    assert (clip.start_frame, clip.frame_count, clip.source_in_us, clip.source_out_us) == (
        0, 50, 1_500_000, 3_500_000,
    )
    assert runtime.repository.get_stage_run(project.stage_runs["analyze_source"]).approval == analysis_approval
    assert runtime.repository.get_stage_run(project.stage_runs["plan_source"]).approval == plan_approval

    project = runtime.projects.get_project(project_id)
    preview = runtime.states.get_view(project_id, "render_preview")
    assert preview.runnable
    assert preview.review is StageReview.NOT_REQUIRED
    refs = runtime.states.bindings.expected_input_refs(
        project, runtime.projects.workflow_for(project), "render_preview",
    )
    assert set(refs) == {
        ArtifactInputRef("primary_video", InputRefKind.ASSET, "asset_source"),
        ArtifactInputRef("source_video", InputRefKind.ARTIFACT, video.artifact_id),
        ArtifactInputRef("timeline", InputRefKind.ARTIFACT, timeline_id),
    }
