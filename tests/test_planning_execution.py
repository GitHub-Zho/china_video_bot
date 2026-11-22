from dataclasses import replace
from types import SimpleNamespace

import pytest

from artifacts import ArtifactInputRef, ArtifactOwner, ArtifactRepository, InputRefKind
from planning.capabilities import PLANNER_PROFILE, PROMPT_TEMPLATE_VERSION, PlannerResult
from planning.control import DirectorControlService, DirectorControlV1
from planning.executors import plan_output_adapter, register_planning_executor
from planning.models import EditPlanScene, EditPlanV1
from planning.workflow import build_editor_workflow, create_editor_project
from runtime import RuntimeRef, RuntimeRefKind, RuntimeRepository, StageFreshness, StageReview
from runtime import TaskStatus, WorkflowCatalog, WorkflowRuntime
from understanding import (
    TranscriptV1,
    analysis_output_adapter,
    register_understanding_executors,
    transcript_output_adapter,
)
from workflow import ExecutorRegistry


@pytest.fixture
def editor(tmp_path):
    runtime = WorkflowRuntime(
        RuntimeRepository(tmp_path / "runtime"),
        WorkflowCatalog((build_editor_workflow(),)),
        ArtifactRepository(tmp_path / "artifacts"),
        ExecutorRegistry(),
    )
    project = create_editor_project(runtime.projects, "Edit", "asset_source")
    register_understanding_executors(
        runtime.executors,
        transcriber=lambda _handle: TranscriptV1(10, None, "no_speech", ()),
        analyzer=lambda _handle, _topic: SimpleNamespace(
            summary="A cook demonstrates preparation.",
            steps=[SimpleNamespace(start_sec=0, action="slices ginger", detail="knife closeup")],
        ),
        asset_resolver=lambda _asset_id: "local-video.mp4",
        artifacts=runtime.artifacts,
    )
    runtime.execute_stage(
        project.project_id, "transcribe_source", output_adapter=transcript_output_adapter
    )
    analysis = runtime.execute_stage(
        project.project_id, "analyze_source", output_adapter=analysis_output_adapter
    )
    runtime.projects.approve_stage(project.project_id, "analyze_source")
    controls = DirectorControlService(runtime.projects)
    control = DirectorControlV1("Teach ginger prep", "growth", 10, "en")
    selected = controls.save_version(project.project_id, control)
    controls.select(project.project_id, selected.artifact_id)
    return SimpleNamespace(
        runtime=runtime,
        project_id=project.project_id,
        understanding_id=analysis.output_bindings["understanding"],
        controls=controls,
        control=control,
        control_id=selected.artifact_id,
    )


def fake_plan(request):
    segment, = request.understanding.ai_baseline.segments
    return PlannerResult(
        (
            EditPlanScene(
                scene_id="scene_be466f95-b24a-41d6-bd18-ba2c020dfaa0",
                role="hook",
                narration="First, slice the ginger.",
                target_duration_sec=10,
                source_segment_ids=(segment.segment_id,),
                visual_intent="Start with the source knife closeup",
                media_strategy="source",
                emotion=None,
                pacing=None,
                overlay_text=None,
                stock_query=None,
                generation_prompt=None,
            ),
        ),
        "fake-director",
        "test-model",
    )


def run_plan(editor, planner):
    register_planning_executor(editor.runtime, planner=planner)
    return editor.runtime.execute_stage(
        editor.project_id, "plan_source", output_adapter=plan_output_adapter
    )


def test_success_uses_exact_context_and_leaves_first_plan_awaiting_approval(editor):
    def planner(request):
        assert request.control == editor.control
        assert request.understanding.ai_baseline.global_summary == "A cook demonstrates preparation."
        assert request.scenes_to_refresh == ()
        return fake_plan(request)

    attempt = run_plan(editor, planner)
    assert attempt.status is TaskStatus.SUCCEEDED
    plan_id = attempt.output_bindings["plan"]
    revision = editor.runtime.artifacts.get_revision(plan_id)
    family = editor.runtime.artifacts.get_family(revision.family_id)
    assert family.owner == ArtifactOwner.project(editor.project_id)
    assert family.variant_key == "growth"
    assert set(revision.input_refs) == {
        ArtifactInputRef("primary_video", InputRefKind.ASSET, "asset_source"),
        ArtifactInputRef("understanding", InputRefKind.ARTIFACT, editor.understanding_id),
        ArtifactInputRef("director_control", InputRefKind.ARTIFACT, editor.control_id),
    }
    assert revision.metadata["provider"] == "fake-director"
    assert revision.metadata["model"] == "test-model"
    assert revision.metadata["planner_profile"] == PLANNER_PROFILE
    assert revision.metadata["prompt_template_version"] == PROMPT_TEMPLATE_VERSION
    plan = EditPlanV1.from_json_bytes(editor.runtime.artifacts.resolve_content(plan_id).read_bytes())
    assert plan.ai_baseline.scenes[0].narration == "First, slice the ginger."
    view = editor.runtime.states.get_view(editor.project_id, "plan_source")
    assert view.freshness is StageFreshness.FRESH
    assert view.review is StageReview.NEEDS_REVIEW
    project = editor.runtime.projects.get_project(editor.project_id)
    assert project.artifact_bindings.stage_outputs["plan_source"]["plan"] == plan_id


@pytest.mark.parametrize("invalid_output", [False, True])
def test_planner_failure_records_sanitized_error_and_no_output(editor, invalid_output):
    def planner(request):
        if invalid_output:
            result = fake_plan(request)
            stale = replace(
                result.scenes[0], source_segment_ids=("seg_1c5e0b9e-8682-4de7-b03e-ab17a2f22cf9",)
            )
            return replace(result, scenes=(stale,))
        raise RuntimeError("provider returned private request text")

    attempt = run_plan(editor, planner)
    assert attempt.status is TaskStatus.FAILED
    expected = "Planner returned invalid scene output" if invalid_output else "Planner request failed"
    assert attempt.error.message == expected
    assert_no_plan(editor, attempt)


def test_input_change_during_provider_call_fails_exact_recorded_attempt(editor):
    new_control = replace(editor.control, creative_goal="Show only the knife work")
    newer = editor.controls.save_version(
        editor.project_id, new_control, base_artifact_id=editor.control_id
    )

    def planner(request):
        assert request.control == editor.control
        editor.controls.select(editor.project_id, newer.artifact_id)
        return fake_plan(request)

    attempt = run_plan(editor, planner)
    assert attempt.status is TaskStatus.FAILED
    assert "inputs changed" in attempt.error.message
    assert dict(attempt.input_bindings) == {
        "primary_video": RuntimeRef(RuntimeRefKind.ASSET, "asset_source"),
        "understanding": RuntimeRef(RuntimeRefKind.ARTIFACT, editor.understanding_id),
        "director_control": RuntimeRef(RuntimeRefKind.ARTIFACT, editor.control_id),
    }
    assert_no_plan(editor, attempt)


def assert_no_plan(editor, attempt):
    assert not attempt.output_bindings
    project = editor.runtime.projects.get_project(editor.project_id)
    assert project.artifact_bindings.stage_outputs["plan_source"] == {}
    assert editor.runtime.artifacts.find_family(
        ArtifactOwner.project(editor.project_id), "edit_plan", variant_key="growth"
    ) is None
