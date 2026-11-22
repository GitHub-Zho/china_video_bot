from dataclasses import replace
from types import SimpleNamespace

import pytest

from artifacts import ArtifactInputRef, ArtifactOwner, ArtifactProducer, ArtifactRepository
from artifacts import InputRefKind, ProducerKind
from planning.capabilities import PlannerResult
from planning.control import DirectorControlService, DirectorControlV1
from planning.models import EditPlanScene
from planning.service import PlanningService
from runtime import RuntimeRef, RuntimeRefKind, RuntimeRepository, StageFreshness
from runtime import StageNotRunnableError, StageReview, TaskStatus, WorkflowCatalog, WorkflowRuntime
from timeline.prepared import PreparedSourceService, PreparedVideo
from timeline.service import TimelineService
from timeline.workflow import build_timeline_workflow, create_timeline_project
from understanding import TranscriptV1, analysis_output_adapter, effective_segments
from understanding import register_understanding_executors, transcript_output_adapter
from workflow import ExecutorRegistry


def _planner(request):
    segment, = effective_segments(request.understanding)
    scene = EditPlanScene(
        scene_id="scene_00000000-0000-4000-8000-000000000001",
        role="body",
        narration="Slice the ginger.",
        target_duration_sec=2,
        source_segment_ids=(segment.segment_id,),
        visual_intent="Show how to use the knife.",
        media_strategy="source",
        emotion=None,
        pacing=None,
        overlay_text=None,
        stock_query=None,
        generation_prompt=None,
    )
    return PlannerResult((scene,), "test", "test")


@pytest.fixture
def edit(tmp_path):
    runtime = WorkflowRuntime(
        RuntimeRepository(tmp_path / "runtime"),
        WorkflowCatalog((build_timeline_workflow(),)),
        ArtifactRepository(tmp_path / "artifacts"),
        ExecutorRegistry(),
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
    project_id = create_timeline_project(runtime.projects, "Cut", "asset_source").project_id
    transcript = runtime.execute_stage(project_id, "transcribe_source", output_adapter=transcript_output_adapter)
    understanding = runtime.execute_stage(project_id, "analyze_source", output_adapter=analysis_output_adapter)
    assert transcript.status is TaskStatus.SUCCEEDED
    assert understanding.status is TaskStatus.SUCCEEDED
    runtime.projects.approve_stage(project_id, "analyze_source")
    controls = DirectorControlService(runtime.projects)
    control = DirectorControlV1("Teach ginger prep", "info", 2, "en")
    saved_control = controls.save_version(project_id, control)
    controls.select(project_id, saved_control.artifact_id)
    planning = PlanningService(runtime, planner=_planner)
    plan = planning.run_fresh_plan(project_id)
    assert plan.status is TaskStatus.SUCCEEDED, plan.error
    plan_id = plan.output_bindings["plan"]
    planning.approve_plan(project_id, plan_id)

    media = PreparedSourceService(
        runtime.projects,
        probe=lambda content: PreparedVideo(
            1_500_000 if content == b"short video" else 10_000_000, 10_000_000, 0
        ),
    )
    video = media.import_video("asset_source", b"fixture media")
    media.select(project_id, video.artifact_id)
    return SimpleNamespace(
        runtime=runtime, project_id=project_id, plan_id=plan_id, video_id=video.artifact_id,
        understanding_id=understanding.output_bindings["understanding"], media=media,
        service=TimelineService(runtime), controls=controls, control=control,
    )


def _build(edit):
    attempt = edit.service.build_timeline(edit.project_id)
    assert attempt.status is TaskStatus.SUCCEEDED, attempt.error
    return attempt.output_bindings["timeline"]


def _view(edit):
    return edit.runtime.states.get_view(edit.project_id, "build_timeline")


def _active(edit):
    project = edit.runtime.projects.get_project(edit.project_id)
    return project.artifact_bindings.stage_outputs["build_timeline"].get("timeline")


def _approval(edit):
    project = edit.runtime.projects.get_project(edit.project_id)
    return edit.runtime.repository.get_stage_run(project.stage_runs["build_timeline"]).approval


def test_first_build_records_exact_typed_context_and_activates_one_output(edit):
    # A second service must preserve the existing executor configuration.
    attempt = TimelineService(edit.runtime).build_timeline(edit.project_id)
    assert attempt.status is TaskStatus.SUCCEEDED, attempt.error
    assert attempt.executor_id == "video_grounded.editor.build_timeline"
    artifact_id = attempt.output_bindings["timeline"]
    revision = edit.runtime.artifacts.get_revision(artifact_id)
    family = edit.runtime.artifacts.get_family(revision.family_id)
    assert (family.owner, family.artifact_type, family.variant_key) == (
        ArtifactOwner.project(edit.project_id), "timeline", "info",
    )
    assert revision.payload_schema_version == "timeline.v1"
    assert revision.producer == ArtifactProducer(
        ProducerKind.EXECUTOR, "video_grounded.editor.build_timeline", edit.project_id, attempt.stage_run_id,
    )
    assert set(revision.input_refs) == {
        ArtifactInputRef("primary_video", InputRefKind.ASSET, "asset_source"),
        ArtifactInputRef("understanding", InputRefKind.ARTIFACT, edit.understanding_id),
        ArtifactInputRef("plan", InputRefKind.ARTIFACT, edit.plan_id),
        ArtifactInputRef("source_video", InputRefKind.ARTIFACT, edit.video_id),
    }
    assert dict(attempt.input_bindings) == {
        "primary_video": RuntimeRef(RuntimeRefKind.ASSET, "asset_source"),
        "understanding": RuntimeRef(RuntimeRefKind.ARTIFACT, edit.understanding_id),
        "plan": RuntimeRef(RuntimeRefKind.ARTIFACT, edit.plan_id),
        "source_video": RuntimeRef(RuntimeRefKind.ARTIFACT, edit.video_id),
    }
    payload = edit.service.load_payload(edit.project_id, artifact_id)
    clip, = payload.clips
    assert (clip.start_frame, clip.frame_count, clip.source_in_us, clip.source_out_us) == (0, 50, 1_500_000, 3_500_000)
    assert _active(edit) == artifact_id
    assert _view(edit).freshness is StageFreshness.FRESH
    assert _view(edit).review is StageReview.NEEDS_REVIEW


def test_rebuild_preserves_active_and_approved_until_explicit_selection_and_approval(edit):
    first = _build(edit)
    approved = edit.service.approve(edit.project_id, first).approval
    second = _build(edit)
    assert second != first
    assert _active(edit) == first
    assert _approval(edit) == approved
    with pytest.raises(ValueError, match="exact Active"):
        edit.service.approve(edit.project_id, second)

    edit.service.set_active(edit.project_id, second)
    assert _active(edit) == second
    assert _approval(edit) == approved
    assert _view(edit).review is StageReview.NEEDS_REVIEW
    assert edit.service.approve(edit.project_id, second).approval.approved_outputs == {"timeline": second}


def test_changed_media_stales_timeline_but_historical_selection_remains_valid(edit):
    historical = _build(edit)
    approved = edit.service.approve(edit.project_id, historical).approval
    new_video = edit.media.import_video("asset_source", b"revised video")
    edit.media.select(edit.project_id, new_video.artifact_id)
    assert _view(edit).freshness is StageFreshness.STALE
    assert edit.service.load_payload(edit.project_id, historical).clips

    candidate = _build(edit)
    edit.service.set_active(edit.project_id, candidate)
    edit.service.set_active(edit.project_id, historical)
    with pytest.raises(ValueError, match="fresh Active"):
        edit.service.approve(edit.project_id, historical)
    edit.media.select(edit.project_id, edit.video_id)
    assert _view(edit).freshness is StageFreshness.FRESH
    assert _view(edit).review is StageReview.APPROVED
    assert _approval(edit) == approved


@pytest.mark.parametrize("upstream", ["analyze_source", "plan_source"])
def test_revoked_upstream_approval_blocks_build_and_approval_without_rewriting_snapshot(edit, upstream):
    artifact_id = _build(edit)
    approved = edit.service.approve(edit.project_id, artifact_id).approval
    edit.runtime.projects.clear_approval(edit.project_id, upstream)
    assert _view(edit).freshness is StageFreshness.FRESH
    with pytest.raises(StageNotRunnableError):
        edit.service.build_timeline(edit.project_id)
    with pytest.raises(StageNotRunnableError):
        edit.service.approve(edit.project_id, artifact_id)
    edit.service.set_active(edit.project_id, artifact_id)
    assert _approval(edit) == approved


def test_stale_plan_blocks_build_even_when_its_active_id_and_approval_are_unchanged(edit):
    artifact_id = _build(edit)
    changed = edit.controls.save_version(edit.project_id, replace(edit.control, creative_goal="Different goal"))
    edit.controls.select(edit.project_id, changed.artifact_id)
    with pytest.raises(StageNotRunnableError):
        edit.service.build_timeline(edit.project_id)
    assert _active(edit) == artifact_id
    assert _view(edit).freshness is StageFreshness.STALE


@pytest.mark.parametrize("slot", ["understanding", "plan"])
def test_project_inputs_cannot_shadow_upstream_stage_outputs(edit, slot):
    artifact_id = edit.understanding_id if slot == "understanding" else edit.plan_id
    edit.runtime.projects.set_project_input(edit.project_id, slot, artifact_id)
    with pytest.raises(ValueError, match="Stage output"):
        edit.service.build_timeline(edit.project_id)
    assert _active(edit) is None


def test_compile_failure_leaves_prior_active_and_approval_alone(edit):
    first = _build(edit)
    approval = edit.service.approve(edit.project_id, first).approval
    short = edit.media.import_video("asset_source", b"short video")
    edit.media.select(edit.project_id, short.artifact_id)

    attempt = edit.service.build_timeline(edit.project_id)
    assert attempt.status is TaskStatus.FAILED
    assert "scene_" in attempt.error.message
    assert not attempt.output_bindings
    assert _active(edit) == first
    assert _approval(edit) == approval


def test_invalid_selected_source_video_cannot_be_compiled_through_generic_binding(edit):
    foreign = edit.media.import_video("asset_foreign", b"foreign video")
    edit.runtime.projects.set_project_input(edit.project_id, "source_video", foreign.artifact_id)
    attempt = edit.service.build_timeline(edit.project_id)
    assert attempt.status is TaskStatus.FAILED
    assert "source Asset" in attempt.error.message
    assert not attempt.output_bindings
    assert _active(edit) is None


@pytest.mark.parametrize("changed", ["timeline content", "producer", "variant", "refs", "understanding"])
def test_review_rejects_invalid_saved_timelines_without_moving_active(edit, changed):
    first = _build(edit)
    artifacts = edit.runtime.artifacts
    base = artifacts.get_revision(first)
    family_id = base.family_id
    if changed == "variant":
        family_id = artifacts.get_or_create_family(ArtifactOwner.project(edit.project_id), "timeline", variant_key="growth").family_id
    draft = artifacts.create_draft(family_id)
    draft.producer = base.producer
    draft.input_refs = base.input_refs
    draft.payload_schema_version = base.payload_schema_version
    content = artifacts.resolve_content(first).read_bytes()
    if changed == "timeline content":
        content = content.replace(b'1500000', b'1540000').replace(b'3500000', b'3540000')
    elif changed == "producer":
        draft.producer = replace(base.producer, stage_run_id="stagerun_other")
    elif changed == "refs":
        draft.input_refs = tuple(ref for ref in base.input_refs if ref.slot != "source_video")
    elif changed == "understanding":
        another = edit.runtime.execute_stage(edit.project_id, "analyze_source", output_adapter=analysis_output_adapter)
        draft.input_refs = tuple(
            replace(ref, id=another.output_bindings["understanding"]) if ref.slot == "understanding" else ref
            for ref in base.input_refs
        )
    draft.replace_content(content, media_type="application/json")
    invalid = artifacts.save_revision(draft).artifact_id

    with pytest.raises(ValueError):
        edit.service.set_active(edit.project_id, invalid)
    assert _active(edit) == first


@pytest.mark.parametrize("change", ["prepared media", "approval"])
def test_context_change_during_compilation_fails_captured_attempt(edit, monkeypatch, change):
    import timeline.service as timeline_service

    compile_timeline = timeline_service.compile_timeline
    replacement = edit.media.import_video("asset_source", b"other prepared source")

    def changing_context(*args, **kwargs):
        if change == "prepared media":
            edit.media.select(edit.project_id, replacement.artifact_id)
        else:
            edit.runtime.projects.clear_approval(edit.project_id, "plan_source")
        return compile_timeline(*args, **kwargs)

    monkeypatch.setattr(timeline_service, "compile_timeline", changing_context)
    attempt = edit.service.build_timeline(edit.project_id)
    assert attempt.status is TaskStatus.FAILED
    assert not attempt.output_bindings
    assert attempt.input_bindings["source_video"].id == edit.video_id
    assert _active(edit) is None
    assert edit.runtime.artifacts.find_family(ArtifactOwner.project(edit.project_id), "timeline", variant_key="info") is None


def test_media_switch_before_first_activation_keeps_captured_ref_and_stales_output(edit, monkeypatch):
    replacement = edit.media.import_video("asset_source", b"revised video")
    initialize = edit.runtime.projects.set_initial_active_outputs

    def switch_media(project_id, stage_id, bindings):
        edit.media.select(project_id, replacement.artifact_id)
        return initialize(project_id, stage_id, bindings)

    monkeypatch.setattr(edit.runtime.projects, "set_initial_active_outputs", switch_media)
    artifact_id = _build(edit)
    revision = edit.runtime.artifacts.get_revision(artifact_id)

    assert ArtifactInputRef("source_video", InputRefKind.ARTIFACT, edit.video_id) in revision.input_refs
    assert _active(edit) == artifact_id
    assert _view(edit).freshness is StageFreshness.STALE
