from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from artifacts import ArtifactRepository, ProducerKind
from planning.capabilities import PlannerResult
from planning.control import DirectorControlService, DirectorControlV1
from planning.executors import register_planning_executor
from planning.models import EditPlanScene
from planning.service import PlanningService
from planning.workflow import build_editor_workflow, create_editor_project
from runtime import (
    RuntimeRepository,
    StageFreshness,
    StageNotRunnableError,
    StageReview,
    TaskOperation,
    TaskStatus,
    WorkflowCatalog,
    WorkflowRuntime,
)
from understanding import (
    TranscriptV1,
    analysis_output_adapter,
    effective_segments,
    register_understanding_executors,
    transcript_output_adapter,
)
from workflow import ExecutorRegistry


class FakePlanner:
    def __init__(self):
        self.requests = []
        self.on_call = None
        self.duplicate_scenes = False

    def __call__(self, request):
        self.requests.append(request)
        if self.on_call is not None:
            self.on_call()
        segment_ids = tuple(segment.segment_id for segment in effective_segments(request.understanding))
        if request.scenes_to_refresh:
            scenes = tuple(
                replace(scene, narration="Refreshed narration", visual_intent="Refreshed source framing")
                for scene in request.scenes_to_refresh
            )
        else:
            scenes = tuple(
                EditPlanScene(
                    scene_id=f"scene_00000000-0000-4000-8000-{index:012d}",
                    role=role,
                    narration=f"Original {role} narration",
                    target_duration_sec=10,
                    source_segment_ids=segment_ids,
                    visual_intent=f"Show {role} source footage",
                    media_strategy="source",
                    emotion=None,
                    pacing=None,
                    overlay_text=None,
                    stock_query=None,
                    generation_prompt=None,
                )
                for index, role in enumerate(("hook", "body", "close"), start=1)
            )
        if self.duplicate_scenes:
            scenes = (scenes[0], scenes[0])
        return PlannerResult(scenes=scenes, provider="fake", model="fixture")


@pytest.fixture
def editor(tmp_path):
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    repository = RuntimeRepository(tmp_path / "runtime")
    catalog = WorkflowCatalog((build_editor_workflow(),))
    registry = ExecutorRegistry()
    register_understanding_executors(
        registry,
        transcriber=lambda _uri: TranscriptV1(30, None, "no_speech", ()),
        analyzer=lambda _uri, _topic: SimpleNamespace(
            summary="The source demonstrates a cooking technique.",
            steps=[SimpleNamespace(start_sec=0, action="Arrange ingredients.")],
        ),
        asset_resolver=lambda _asset_id: "https://example.com/video",
        artifacts=artifacts,
    )
    runtime = WorkflowRuntime(repository, catalog, artifacts, registry)
    planner = FakePlanner()
    service = PlanningService(runtime, planner=planner)
    project = create_editor_project(runtime.projects, "Editor", "asset_source")
    project_id = project.project_id
    transcript = runtime.execute_stage(
        project_id, "transcribe_source", output_adapter=transcript_output_adapter
    )
    understanding = runtime.execute_stage(
        project_id, "analyze_source", output_adapter=analysis_output_adapter
    )
    assert transcript.status is TaskStatus.SUCCEEDED
    assert understanding.status is TaskStatus.SUCCEEDED
    runtime.projects.approve_stage(project_id, "analyze_source")
    controls = DirectorControlService(runtime.projects)
    control = DirectorControlV1("Explain a cooking technique", "info", 30, "en")
    original_control = controls.save_version(project_id, control)
    controls.select(project_id, original_control.artifact_id)
    return SimpleNamespace(
        runtime=runtime,
        service=service,
        project_id=project_id,
        planner=planner,
        controls=controls,
        control=control,
        control_id=original_control.artifact_id,
        understanding_id=understanding.output_bindings["understanding"],
        artifacts=artifacts,
    )


def fresh_plan(editor):
    attempt = editor.service.run_fresh_plan(editor.project_id)
    assert attempt.status is TaskStatus.SUCCEEDED
    return editor.artifacts.get_revision(attempt.output_bindings["plan"])


def test_review_selection_approval_and_reuse_preserve_exact_history(editor):
    service, runtime, project_id = editor.service, editor.runtime, editor.project_id
    base = fresh_plan(editor)
    assert {(ref.slot, ref.kind.value, ref.id) for ref in base.input_refs} == {
        ("primary_video", "asset", "asset_source"),
        ("understanding", "artifact", editor.understanding_id),
        ("director_control", "artifact", editor.control_id),
    }
    view = runtime.states.get_view(project_id, "plan_source")
    assert view.freshness is StageFreshness.FRESH
    assert view.review is StageReview.NEEDS_REVIEW
    approval = service.approve_plan(project_id, base.artifact_id).approval
    assert approval.approved_outputs == {"plan": base.artifact_id}

    draft = service.draft_from(project_id, base.artifact_id)
    scene = service.load_payload(project_id, base.artifact_id).effective_scenes()[0]
    draft.set_scene_field(scene.scene_id, "narration", "Human narration")
    candidate = service.save_review_version(project_id, base.artifact_id, draft)
    assert candidate.parent_artifact_id == base.artifact_id
    assert candidate.input_refs == base.input_refs
    assert candidate.producer.kind is ProducerKind.HUMAN
    assert candidate.metadata["planner_profile"] == base.metadata["planner_profile"]
    assert runtime.projects.get_project(project_id).artifact_bindings.stage_outputs[
        "plan_source"
    ] == {"plan": base.artifact_id}

    service.set_active_plan(project_id, candidate.artifact_id)
    with pytest.raises(ValueError, match="Active"):
        service.approve_plan(project_id, base.artifact_id)
    assert runtime.states.get_view(project_id, "plan_source").review is StageReview.NEEDS_REVIEW
    candidate_payload = service.load_payload(project_id, candidate.artifact_id)
    assert candidate_payload.effective_scenes()[0].narration == "Human narration"

    next_control = editor.controls.save_version(project_id, replace(editor.control, notes="New intent"))
    editor.controls.select(project_id, next_control.artifact_id)
    assert runtime.states.get_view(project_id, "plan_source").freshness is StageFreshness.STALE
    with pytest.raises((ValueError, StageNotRunnableError), match="fresh|input"):
        service.approve_plan(project_id, candidate.artifact_id)
    with pytest.raises(ValueError, match="input"):
        service.reuse_plan(project_id, base.artifact_id)
    # A historical review save retains the context of the base.
    historical = service.save_review_version(project_id, base.artifact_id, draft)
    assert historical.input_refs == base.input_refs

    editor.controls.select(project_id, editor.control_id)
    assert runtime.states.get_view(project_id, "plan_source").freshness is StageFreshness.FRESH
    revision_count = len(editor.artifacts.list_revisions(base.family_id))
    reuse = service.reuse_plan(project_id, base.artifact_id)
    assert (reuse.operation, reuse.status) == (TaskOperation.REUSE, TaskStatus.SUCCEEDED)
    assert reuse.output_bindings == {"plan": base.artifact_id}
    assert len(editor.artifacts.list_revisions(base.family_id)) == revision_count
    assert runtime.projects.get_project(project_id).artifact_bindings.stage_outputs[
        "plan_source"
    ] == {"plan": candidate.artifact_id}
    assert runtime.states.get_view(project_id, "plan_source").review is StageReview.NEEDS_REVIEW


def test_normal_and_partial_regeneration_keep_human_review_and_leave_pointers(editor):
    service, runtime, project_id = editor.service, editor.runtime, editor.project_id
    initial = fresh_plan(editor)
    scenes = service.load_payload(project_id, initial.artifact_id).ai_baseline.scenes
    draft = service.draft_from(project_id, initial.artifact_id)
    draft.set_scene_field(scenes[0].scene_id, "narration", "Human narration")
    draft.lock_field(scenes[0].scene_id, "narration")
    draft.remove_scene(scenes[2].scene_id)
    draft.reorder_scenes((scenes[1].scene_id, scenes[0].scene_id))
    reviewed = service.save_review_version(project_id, initial.artifact_id, draft)
    service.set_active_plan(project_id, reviewed.artifact_id)
    service.approve_plan(project_id, reviewed.artifact_id)

    normal = service.regenerate_plan(project_id, reviewed.artifact_id)
    assert normal.status is TaskStatus.SUCCEEDED
    normal_revision = editor.artifacts.get_revision(normal.output_bindings["plan"])
    normal_plan = service.load_payload(project_id, normal_revision.artifact_id)
    assert tuple(scene.scene_id for scene in editor.planner.requests[-1].scenes_to_refresh) == (
        scenes[0].scene_id, scenes[1].scene_id,
    )
    assert tuple(scene.scene_id for scene in normal_plan.ai_baseline.scenes) == tuple(
        scene.scene_id for scene in scenes
    )
    assert normal_plan.ai_baseline.scenes[-1] == scenes[-1]
    assert tuple(scene.scene_id for scene in normal_plan.effective_scenes()) == (
        scenes[1].scene_id, scenes[0].scene_id,
    )
    assert normal_plan.effective_scenes()[1].narration == "Human narration"
    assert normal_plan.human_review == draft.to_payload().human_review
    assert normal_revision.parent_artifact_id == reviewed.artifact_id

    partial = service.regenerate_scenes(project_id, reviewed.artifact_id, [scenes[1].scene_id])
    assert partial.status is TaskStatus.SUCCEEDED
    partial_revision = editor.artifacts.get_revision(partial.output_bindings["plan"])
    partial_plan = service.load_payload(project_id, partial_revision.artifact_id)
    assert partial_plan.ai_baseline.scenes[0] == scenes[0]
    assert partial_plan.ai_baseline.scenes[1].narration == "Refreshed narration"
    assert partial_plan.ai_baseline.scenes[2] == scenes[2]
    assert partial_plan.human_review == normal_plan.human_review
    assert partial_revision.metadata["selected_scene_ids"] == (scenes[1].scene_id,)
    assert partial_revision.input_refs == reviewed.input_refs

    fresh = service.run_fresh_plan(project_id, base_artifact_id=reviewed.artifact_id)
    assert fresh.status is TaskStatus.SUCCEEDED
    fresh_revision = editor.artifacts.get_revision(fresh.output_bindings["plan"])
    fresh_payload = service.load_payload(project_id, fresh_revision.artifact_id)
    assert fresh_revision.parent_artifact_id == reviewed.artifact_id
    assert not fresh_payload.human_review.scene_locks
    assert set(scene.scene_id for scene in fresh_payload.ai_baseline.scenes).isdisjoint(
        scene.scene_id for scene in scenes
    )
    assert runtime.projects.get_project(project_id).artifact_bindings.stage_outputs[
        "plan_source"
    ] == {"plan": reviewed.artifact_id}
    assert runtime.states.get_view(project_id, "plan_source").review is StageReview.APPROVED


def test_regeneration_rejects_invalid_target_ids_and_stale_base(editor):
    service, project_id = editor.service, editor.project_id
    base = fresh_plan(editor)
    first, second, _ = service.load_payload(project_id, base.artifact_id).ai_baseline.scenes
    addition = replace(first, scene_id=f"scene_{uuid4()}")
    draft = service.draft_from(project_id, base.artifact_id)
    draft.remove_scene(second.scene_id)
    draft.add_scene(addition)
    reviewed = service.save_review_version(project_id, base.artifact_id, draft)
    invalid_selections = (
        [], [first.scene_id, first.scene_id], [f"scene_{uuid4()}"],
        [second.scene_id], [addition.scene_id],
    )
    for ids in invalid_selections:
        with pytest.raises(ValueError, match="IDs"):
            service.regenerate_scenes(project_id, reviewed.artifact_id, ids)
    replacement = editor.controls.save_version(project_id, replace(editor.control, notes="Changed intent"))
    editor.controls.select(project_id, replacement.artifact_id)
    with pytest.raises(ValueError, match="context"):
        service.regenerate_plan(project_id, base.artifact_id)
    assert len(editor.planner.requests) == 1


def test_regeneration_fails_cleanly_when_control_changes_during_capability(editor):
    service, project_id = editor.service, editor.project_id
    base = fresh_plan(editor)
    replacement = editor.controls.save_version(project_id, replace(editor.control, notes="Changed intent"))
    editor.planner.on_call = lambda: editor.controls.select(project_id, replacement.artifact_id)

    attempt = service.regenerate_plan(project_id, base.artifact_id)

    assert attempt.status is TaskStatus.FAILED
    assert attempt.output_bindings == {}
    assert attempt.input_bindings["director_control"].id == editor.control_id
    assert editor.artifacts.list_revisions(base.family_id) == (base,)
    assert editor.runtime.states.get_view(project_id, "plan_source").freshness is StageFreshness.STALE


def test_regeneration_records_sanitized_provider_failure(editor):
    base = fresh_plan(editor)

    def fail():
        raise RuntimeError("private provider details")

    editor.planner.on_call = fail
    attempt = editor.service.regenerate_plan(editor.project_id, base.artifact_id)

    assert attempt.status is TaskStatus.FAILED
    assert attempt.output_bindings == {}
    assert "private provider details" not in attempt.error.message
    assert editor.artifacts.list_revisions(base.family_id) == (base,)


def test_cancellation_during_regeneration_preserves_plan_history(editor):
    base = fresh_plan(editor)
    runtime, project_id = editor.runtime, editor.project_id
    stage_run_id = runtime.projects.get_project(project_id).stage_runs["plan_source"]

    def cancel_running_attempt():
        current = runtime.repository.list_task_attempts(stage_run_id)[-1]
        assert current.status is TaskStatus.RUNNING
        runtime.tasks.request_cancel(current.task_id)

    editor.planner.on_call = cancel_running_attempt
    attempt = editor.service.regenerate_plan(project_id, base.artifact_id)

    assert attempt.status is TaskStatus.CANCELLED
    assert attempt.output_bindings == {}
    assert editor.artifacts.list_revisions(base.family_id) == (base,)


def test_approval_requires_upstream_approval_even_when_plan_is_fresh(editor):
    base = fresh_plan(editor)
    editor.runtime.projects.clear_approval(editor.project_id, "analyze_source")
    plan_view = editor.runtime.states.get_view(editor.project_id, "plan_source")
    assert plan_view.freshness is StageFreshness.FRESH
    with pytest.raises(StageNotRunnableError, match="approved Active Understanding"):
        editor.service.approve_plan(editor.project_id, base.artifact_id)
    assert editor.runtime.states.get_view(editor.project_id, "plan_source").review is StageReview.NEEDS_REVIEW


def test_planning_service_reuses_registered_planner_and_profile(editor):
    runtime = WorkflowRuntime(
        editor.runtime.repository, editor.runtime.workflows, editor.artifacts, ExecutorRegistry()
    )
    profile = "test_planner.v2"
    register_planning_executor(runtime, planner=editor.planner, planner_profile=profile)
    service = PlanningService(runtime)
    matching = PlanningService(runtime, planner=editor.planner, planner_profile=profile)

    fresh = service.run_fresh_plan(editor.project_id)
    assert fresh.status is TaskStatus.SUCCEEDED
    base = editor.artifacts.get_revision(fresh.output_bindings["plan"])
    regenerated = matching.regenerate_plan(editor.project_id, base.artifact_id)
    assert regenerated.status is TaskStatus.SUCCEEDED
    assert len(editor.planner.requests) == 2
    revision = editor.artifacts.get_revision(regenerated.output_bindings["plan"])
    assert base.metadata["planner_profile"] == revision.metadata["planner_profile"] == profile
    with pytest.raises(ValueError, match="planner profile"):
        PlanningService(runtime, planner_profile="test_planner.v3")
    with pytest.raises(ValueError, match="planner"):
        PlanningService(runtime, planner=FakePlanner())
    with pytest.raises(ValueError, match="planner profile"):
        editor.service.reuse_plan(editor.project_id, base.artifact_id)


def test_editor_refuses_a_shadowed_understanding_project_input(editor):
    editor.runtime.projects.set_project_input(
        editor.project_id, "understanding", editor.understanding_id
    )

    with pytest.raises(ValueError, match="upstream Stage"):
        editor.service.run_fresh_plan(editor.project_id)
    assert editor.planner.requests == []


def test_editor_refuses_to_select_another_projects_plan(editor):
    base = fresh_plan(editor)
    other = create_editor_project(editor.runtime.projects, "Other", "asset_source")

    with pytest.raises(ValueError, match="belong to this Project"):
        editor.service.set_active_plan(other.project_id, base.artifact_id)
    assert editor.runtime.projects.get_project(other.project_id).artifact_bindings.stage_outputs[
        "plan_source"
    ] == {}


def test_fresh_plan_rejects_duplicate_planner_scene_ids(editor):
    editor.planner.duplicate_scenes = True

    attempt = editor.service.run_fresh_plan(editor.project_id)

    assert attempt.status is TaskStatus.FAILED
    assert attempt.output_bindings == {}
    assert attempt.error.message == "Planner returned invalid scene output"
