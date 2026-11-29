from types import SimpleNamespace

import pytest

from artifacts import ArtifactInputRef, ArtifactRepository, InputRefKind
from planning.capabilities import PlannerResult
from planning.models import EditPlanScene
from planning.service import PlanningService
from planning.workflow import build_editor_workflow, create_editor_project
from preview.service import PreviewService
from preview.workflow import build_preview_workflow, create_preview_project
from runtime import RuntimeRepository, StageNotRunnableError, TaskStatus, WorkflowCatalog, WorkflowRuntime
from source_assets import SourceAssetRepository
from timeline.prepared import PreparedSourceService, PreparedVideo
from timeline.workflow import build_timeline_workflow, create_timeline_project
from understanding import (
    TranscriptV1, build_understanding_workflow, create_understanding_project,
    effective_segments, register_understanding_executors,
)
from workflow import ExecutorRegistry


def _planner(request):
    segment, = effective_segments(request.understanding)
    return PlannerResult((EditPlanScene(
        scene_id="scene_00000000-0000-4000-8000-000000000001",
        role="body", narration="Slice the ginger.", target_duration_sec=2,
        source_segment_ids=(segment.segment_id,), visual_intent="Show the ginger.",
        media_strategy="source", emotion=None, pacing=None, overlay_text=None,
        stock_query=None, generation_prompt=None,
    ),), "test", "test")


def _stack(tmp_path, *, runnable=("transcribe_source", "analyze_source", "plan_source", "build_timeline", "render_preview")):
    from workspace.service import WorkspaceService

    sources = SourceAssetRepository(tmp_path / "sources")
    source = sources.register_remote_video("https://example.com/source")
    runtime = WorkflowRuntime(
        RuntimeRepository(tmp_path / "runtime"), WorkflowCatalog((
            build_understanding_workflow(), build_editor_workflow(),
            build_timeline_workflow(), build_preview_workflow(),
        )), ArtifactRepository(tmp_path / "artifacts"), ExecutorRegistry(),
    )
    calls = []

    def transcribe(source_uri):
        calls.append(("transcribe", source_uri))
        return TranscriptV1(10, None, "no_speech", ())

    def analyze(source_uri, _topic):
        calls.append(("analyze", source_uri))
        return SimpleNamespace(summary="Ginger preparation", steps=[
            SimpleNamespace(start_sec=1.5, action="Slice ginger."),
        ])

    register_understanding_executors(
        runtime.executors, transcriber=transcribe, analyzer=analyze,
        asset_resolver=sources.resolve, artifacts=runtime.artifacts,
    )
    PlanningService(runtime, planner=_planner)
    PreviewService(runtime, renderer=lambda _path, _index, _timeline: b"workspace preview fixture")
    project = create_preview_project(runtime.projects, "Ginger", source.asset_id)
    facade = WorkspaceService(runtime, sources=sources, runnable_stages=runnable)
    return facade, project, source, calls


def _run(workspace, project_id, stage, slot):
    attempt = workspace.run(project_id, stage)
    assert attempt.status is TaskStatus.SUCCEEDED, attempt.error
    return attempt.output_bindings[slot]


def _analysis(workspace, project_id):
    transcript_id = _run(workspace, project_id, "transcribe_source", "transcript")
    understanding_id = _run(workspace, project_id, "analyze_source", "understanding")
    return transcript_id, understanding_id


def test_listing_and_opening_historical_pins_is_read_only(tmp_path, monkeypatch):
    facade, project, source, calls = _stack(tmp_path, runnable=())
    runtime = facade.runtime
    understand = create_understanding_project(runtime.projects, "Understand", source.asset_id)
    edit = create_editor_project(runtime.projects, "Edit", source.asset_id)
    timeline = create_timeline_project(runtime.projects, "Timeline", source.asset_id)
    runtime.projects.archive_project(edit.project_id)

    def never_recover(_project_id):
        pytest.fail("read-only Workspace inspection must not recover Runtime tasks")

    monkeypatch.setattr(runtime.projects.tasks, "recover_project", never_recover)
    assert dict(facade.list_projects()) == {
        "Ginger": project.project_id, "Understand": understand.project_id,
        "Edit": edit.project_id, "Timeline": timeline.project_id,
    }
    assert [key for _, key in facade.stages(understand.project_id)] == [
        "source", "transcribe_source", "analyze_source",
    ]
    assert [key for _, key in facade.stages(edit.project_id)][-2:] == ["director_control", "plan_source"]
    assert facade.stages(timeline.project_id)[-1][1] == "build_timeline"
    assert facade.stages(project.project_id)[-1][1] == "render_preview"
    assert not facade.describe(edit.project_id, "director_control")["can_save"]
    assert not facade.describe(project.project_id, "transcribe_source")["can_run"]
    with pytest.raises(StageNotRunnableError, match="unavailable"):
        facade.run(project.project_id, "transcribe_source")
    assert calls == []


def test_save_and_inspect_do_not_set_active_and_approval_targets_exact_active(tmp_path):
    facade, project, _, _ = _stack(tmp_path)
    project_id = project.project_id
    _, original = _analysis(facade, project_id)
    reviewed = facade.save(project_id, "analyze_source", original, {"global_summary": "Human summary"})
    view = facade.describe(project_id, "analyze_source", reviewed.artifact_id)
    assert view["content"]["global_summary"] == "Human summary"
    assert view["selected"] == reviewed.artifact_id
    assert view["active"] == original
    assert view["approved"] is None
    assert not view["can_approve"]
    with pytest.raises(ValueError, match="exact Active"):
        facade.approve(project_id, "analyze_source", reviewed.artifact_id)
    facade.select(project_id, "analyze_source", reviewed.artifact_id)
    facade.approve(project_id, "analyze_source", reviewed.artifact_id)
    assert facade.describe(project_id, "analyze_source")["approved"] == reviewed.artifact_id

    new_transcript = _run(facade, project_id, "transcribe_source", "transcript")
    facade.select(project_id, "transcribe_source", new_transcript)
    assert not facade.describe(project_id, "analyze_source")["can_approve"]
    with pytest.raises(ValueError, match="fresh"):
        facade.approve(project_id, "analyze_source", reviewed.artifact_id)


def test_candidates_must_validate_owner_and_exact_source_dependencies(tmp_path):
    facade, project, source, _ = _stack(tmp_path)
    project_id = project.project_id
    transcript_id, understanding_id = _analysis(facade, project_id)
    other = facade.sources.register_remote_video("https://example.com/other")
    other_project = create_preview_project(facade.runtime.projects, "Other", other.asset_id)
    other_transcript = _run(facade, other_project.project_id, "transcribe_source", "transcript")

    artifacts = facade.runtime.artifacts
    base = artifacts.get_revision(understanding_id)
    draft = artifacts.create_draft(base.family_id, understanding_id)
    draft.input_refs = (
        ArtifactInputRef("primary_video", InputRefKind.ASSET, source.asset_id),
        ArtifactInputRef("transcript", InputRefKind.ARTIFACT, other_transcript),
    )
    bad_understanding = artifacts.save_revision(draft).artifact_id
    assert [key for _, key in facade.describe(project_id, "analyze_source")["revisions"]] == [understanding_id]
    with pytest.raises(ValueError):
        facade.select(project_id, "analyze_source", bad_understanding)
    with pytest.raises(ValueError):
        facade.select(project_id, "transcribe_source", other_transcript)
    assert facade.describe(project_id, "transcribe_source")["active"] == transcript_id


def test_prepared_import_requires_confirmation_and_never_selects(tmp_path, monkeypatch):
    facade, project, source, _ = _stack(tmp_path)
    monkeypatch.setattr(facade.prepared, "probe", lambda _: PreparedVideo(10_000_000, 10_000_000, 0))
    with pytest.raises(ValueError, match="confirm"):
        facade.import_video(project.project_id, b"fixture bytes", False)
    artifact = facade.import_video(project.project_id, b"fixture bytes", True)
    view = facade.describe(project.project_id, "source", artifact.artifact_id)
    assert view["active"] is None
    assert view["content"]["source_asset_id"] == source.asset_id
    assert view["content"]["prepared"]["duration_us"] == 10_000_000
    facade.select(project.project_id, "source", artifact.artifact_id)
    assert facade.describe(project.project_id, "source")["active"] == artifact.artifact_id


def test_synthetic_source_cannot_accept_a_user_upload_even_if_registered(tmp_path):
    from workspace.service import WorkspaceService

    base, project, source, _ = _stack(tmp_path)
    facade = WorkspaceService(base.runtime, sources=base.sources, synthetic_source_ids=(source.asset_id,))
    assert not facade.describe(project.project_id, "source")["can_import"]
    with pytest.raises(ValueError, match="sample"):
        facade.import_video(project.project_id, b"user video", True)


def test_source_inspection_does_not_return_a_signed_query_string(tmp_path):
    facade, _, _, _ = _stack(tmp_path)
    source = facade.sources.register_remote_video("https://example.com/video?signature=private")
    project = create_preview_project(facade.runtime.projects, "Signed source", source.asset_id)
    assert facade.describe(project.project_id, "source")["content"]["source_uri"] == "https://example.com/video"


def test_plan_edit_is_candidate_and_revoked_context_blocks_playback(tmp_path, monkeypatch):
    facade, project, source, _ = _stack(tmp_path)
    project_id = project.project_id
    _, understanding = _analysis(facade, project_id)
    facade.approve(project_id, "analyze_source", understanding)
    control = facade.save(project_id, "director_control", None, {
        "creative_goal": "Teach ginger prep", "format_preset": "info",
        "target_duration_sec": 2, "narration_language": "en",
    })
    assert facade.describe(project_id, "director_control")["active"] is None
    facade.select(project_id, "director_control", control.artifact_id)
    plan = _run(facade, project_id, "plan_source", "plan")
    facade.approve(project_id, "plan_source", plan)
    media = PreparedSourceService(facade.runtime.projects, probe=lambda _: PreparedVideo(10_000_000, 10_000_000, 0))
    prepared = media.import_video(source.asset_id, b"prepared video fixture")
    facade.select(project_id, "source", prepared.artifact_id)
    timeline = _run(facade, project_id, "build_timeline", "timeline")
    facade.approve(project_id, "build_timeline", timeline)
    preview = _run(facade, project_id, "render_preview", "preview")
    rerender = _run(facade, project_id, "render_preview", "preview")
    assert preview != rerender
    assert facade.resolve_preview(project_id, preview).read_bytes() == b"workspace preview fixture"
    with pytest.raises(StageNotRunnableError):
        facade.resolve_preview(project_id, rerender)
    assert facade.describe(project_id, "render_preview", rerender)["preview_id"] == preview

    def resolve_after_concurrent_selection(then_project_id):
        facade.select(then_project_id, "render_preview", rerender)
        return PreviewService(facade.runtime).resolve_current(then_project_id)

    with monkeypatch.context() as patch:
        patch.setattr(facade.preview, "resolve_current", resolve_after_concurrent_selection)
        with pytest.raises(StageNotRunnableError, match="changed"):
            facade.resolve_preview(project_id, preview)
    facade.select(project_id, "render_preview", preview)

    content = facade.describe(project_id, "plan_source")["content"]
    scene, = content["scenes"]
    source_segment_id, = scene["source_segment_ids"]
    assert content["source_evidence"][source_segment_id]["start_sec"] == 1.5
    changed = facade.save(project_id, "plan_source", plan, {
        "scene_id": scene["scene_id"], "narration": "Cut ginger thinly.",
    })
    changed_view = facade.describe(project_id, "plan_source", changed.artifact_id)
    assert changed_view["active"] == plan
    assert changed_view["content"]["scenes"][0]["narration"] == "Cut ginger thinly."
    facade.select(project_id, "plan_source", changed.artifact_id)
    assert facade.describe(project_id, "render_preview")["preview_id"] is None
    with pytest.raises(StageNotRunnableError):
        facade.resolve_preview(project_id, preview)

    facade.runtime.projects.archive_project(project_id)
    archived = facade.describe(project_id, "render_preview", rerender)
    assert archived["selected"] == rerender
    assert not archived["can_select"]
    assert archived["preview_id"] is None
