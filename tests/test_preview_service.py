from dataclasses import replace
from types import SimpleNamespace

import pytest

from artifacts import (
    ArtifactInputRef, ArtifactOwner, ArtifactProducer, ArtifactRepository,
    InputRefKind, ProducerKind, StorageMode,
)
from artifacts.storage import ContentIntegrityError
from planning.capabilities import PlannerResult
from planning.control import DirectorControlService, DirectorControlV1
from planning.models import EditPlanScene
from planning.service import PlanningService
from runtime import RuntimeRepository, StageNotRunnableError, TaskStatus, WorkflowCatalog, WorkflowRuntime
from timeline.prepared import PreparedSourceService, PreparedVideo
from timeline.service import TimelineService
from understanding import (
    TranscriptV1, analysis_output_adapter, effective_segments,
    register_understanding_executors, transcript_output_adapter,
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


@pytest.fixture
def edit(tmp_path):
    from preview.workflow import build_preview_workflow, create_preview_project

    runtime = WorkflowRuntime(
        RuntimeRepository(tmp_path / "runtime"), WorkflowCatalog((build_preview_workflow(),)),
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
    project_id = create_preview_project(runtime.projects, "Cut", "asset_source").project_id
    transcript = runtime.execute_stage(project_id, "transcribe_source", output_adapter=transcript_output_adapter)
    understanding = runtime.execute_stage(project_id, "analyze_source", output_adapter=analysis_output_adapter)
    assert transcript.status is understanding.status is TaskStatus.SUCCEEDED
    runtime.projects.approve_stage(project_id, "analyze_source")
    controls = DirectorControlService(runtime.projects)
    control = controls.save_version(project_id, DirectorControlV1("Teach ginger prep", "info", 2, "en"))
    controls.select(project_id, control.artifact_id)
    planning = PlanningService(runtime, planner=_planner)
    plan = planning.run_fresh_plan(project_id)
    assert plan.status is TaskStatus.SUCCEEDED, plan.error
    planning.approve_plan(project_id, plan.output_bindings["plan"])
    media = PreparedSourceService(runtime.projects, probe=lambda _: PreparedVideo(10_000_000, 10_000_000, 2))
    source = media.import_video("asset_source", b"fixture prepared video")
    media.select(project_id, source.artifact_id)
    timeline = TimelineService(runtime)
    build = timeline.build_timeline(project_id)
    assert build.status is TaskStatus.SUCCEEDED, build.error
    timeline_id = build.output_bindings["timeline"]
    timeline.approve(project_id, timeline_id)
    return SimpleNamespace(
        runtime=runtime, project_id=project_id, timeline=timeline, timeline_id=timeline_id,
        media=media, source_id=source.artifact_id,
        understanding_id=understanding.output_bindings["understanding"],
        plan_id=plan.output_bindings["plan"],
    )


def _renderer(path, index, timeline):
    assert path.is_absolute()
    assert path.read_bytes() == b"fixture prepared video"
    assert index == 2
    clip, = timeline.clips
    assert (clip.start_frame, clip.frame_count, clip.source_in_us, clip.source_out_us) == (0, 50, 1_500_000, 3_500_000)
    return b"test preview bytes"


def _service(edit, renderer=_renderer):
    from preview.service import PreviewService

    return PreviewService(edit.runtime, renderer=renderer)


def _render(edit, service):
    attempt = service.render(edit.project_id)
    assert attempt.status is TaskStatus.SUCCEEDED, attempt.error
    return attempt


def _active(edit):
    project = edit.runtime.projects.get_project(edit.project_id)
    return project.artifact_bindings.stage_outputs.get("render_preview", {}).get("preview")


def _family(edit):
    return edit.runtime.artifacts.find_family(
        ArtifactOwner.project(edit.project_id), "preview_video", variant_key="info"
    )


def test_render_records_exact_typed_inputs_and_resolves_checksummed_playback(edit):
    service = _service(edit)
    # Reconstructing the service with no override must preserve the bound renderer.
    from preview.service import PreviewService

    attempt = _render(edit, PreviewService(edit.runtime))
    artifact_id = attempt.output_bindings["preview"]
    artifacts = edit.runtime.artifacts
    revision = artifacts.get_revision(artifact_id)
    family = artifacts.get_family(revision.family_id)
    assert (family.owner, family.artifact_type, family.variant_key) == (
        ArtifactOwner.project(edit.project_id), "preview_video", "info",
    )
    assert revision.producer == ArtifactProducer(
        ProducerKind.EXECUTOR, "video_grounded.editor.render_preview", edit.project_id, attempt.stage_run_id,
    )
    assert revision.payload_schema_version == "preview_video.v1"
    assert revision.content_ref.storage is StorageMode.FILE
    assert revision.content_ref.media_type == "video/mp4"
    assert set(revision.input_refs) == {
        ArtifactInputRef("primary_video", InputRefKind.ASSET, "asset_source"),
        ArtifactInputRef("timeline", InputRefKind.ARTIFACT, edit.timeline_id),
        ArtifactInputRef("source_video", InputRefKind.ARTIFACT, edit.source_id),
    }
    assert revision.metadata == {
        "render_profile": "source_preview.v1", "frame_count": 50, "frames_per_second": 25,
        "width": 640, "height": 360,
    }
    assert _active(edit) == artifact_id
    path = service.resolve_current(edit.project_id)
    assert path.suffix == ".mp4"
    assert path.read_bytes() == b"test preview bytes"


@pytest.mark.parametrize("stage", ["analyze_source", "plan_source", "build_timeline"])
def test_each_approval_revocation_blocks_render_and_playback_without_moving_active(edit, stage):
    service = _service(edit)
    first = _render(edit, service).output_bindings["preview"]
    edit.runtime.projects.clear_approval(edit.project_id, stage)

    with pytest.raises(StageNotRunnableError):
        service.render(edit.project_id)
    with pytest.raises(StageNotRunnableError):
        service.resolve_current(edit.project_id)
    assert _active(edit) == first


@pytest.mark.parametrize("changed", ["source_video", "timeline"])
def test_historical_candidates_can_be_selected_but_playback_requires_restored_context(edit, changed):
    service = _service(edit)
    first = _render(edit, service).output_bindings["preview"]
    candidate = _render(edit, service).output_bindings["preview"]
    assert candidate != first
    assert _active(edit) == first
    if changed == "source_video":
        replacement = edit.media.import_video("asset_source", b"different prepared video")
        edit.media.select(edit.project_id, replacement.artifact_id)
    else:
        build = edit.timeline.build_timeline(edit.project_id)
        assert build.status is TaskStatus.SUCCEEDED, build.error
        new_timeline = build.output_bindings["timeline"]
        edit.timeline.set_active(edit.project_id, new_timeline)
        edit.timeline.approve(edit.project_id, new_timeline)

    service.set_active(edit.project_id, candidate)
    assert _active(edit) == candidate
    with pytest.raises(StageNotRunnableError):
        service.resolve_current(edit.project_id)
    if changed == "source_video":
        edit.media.select(edit.project_id, edit.source_id)
    else:
        edit.timeline.set_active(edit.project_id, edit.timeline_id)
        edit.timeline.approve(edit.project_id, edit.timeline_id)
    assert service.resolve_current(edit.project_id).read_bytes() == b"test preview bytes"


def test_playback_rejects_bytes_that_do_not_match_the_saved_checksum(edit):
    service = _service(edit)
    artifact_id = _render(edit, service).output_bindings["preview"]
    path = service.resolve_current(edit.project_id)
    path.write_bytes(b"tezt preview bytes")  # Same size, different digest.

    with pytest.raises(ContentIntegrityError):
        service.resolve_current(edit.project_id)
    assert _active(edit) == artifact_id


@pytest.mark.parametrize("slot", ["understanding", "plan", "timeline"])
def test_preview_rejects_project_inputs_shadowing_upstream_outputs(edit, slot):
    service = _service(edit)
    edit.runtime.projects.set_project_input(edit.project_id, slot, getattr(edit, f"{slot}_id"))

    with pytest.raises(ValueError, match="Stage output"):
        service.render(edit.project_id)
    assert _family(edit) is None


@pytest.mark.parametrize("changed", ["prepared media", "Plan approval", "renderer failure"])
def test_changes_and_errors_during_render_preserve_existing_selection_and_save_no_revision(edit, changed):
    def change_context(path, index, timeline):
        result = _renderer(path, index, timeline)
        if not switch:
            return result
        if changed == "prepared media":
            replacement = edit.media.import_video("asset_source", b"different prepared video")
            edit.media.select(edit.project_id, replacement.artifact_id)
        elif changed == "Plan approval":
            edit.runtime.projects.clear_approval(edit.project_id, "plan_source")
        else:
            raise RuntimeError(f"Raw decoder trace: {path}")
        return result

    switch = False
    service = _service(edit, change_context)
    first = _render(edit, service).output_bindings["preview"]
    switch = True
    failed = service.render(edit.project_id)

    assert failed.status is TaskStatus.FAILED
    assert not failed.output_bindings
    assert "Raw decoder trace" not in failed.error.message
    assert failed.input_bindings["source_video"].id == edit.source_id
    assert _active(edit) == first
    assert [item.artifact_id for item in edit.runtime.artifacts.list_revisions(_family(edit).family_id)] == [first]


def test_late_context_change_cannot_substitute_replacement_refs(edit, monkeypatch):
    service = _service(edit)
    initialize = edit.runtime.projects.set_initial_active_outputs
    replacement = edit.media.import_video("asset_source", b"different prepared video")

    def switch_source(project_id, stage_id, outputs):
        edit.media.select(project_id, replacement.artifact_id)
        return initialize(project_id, stage_id, outputs)

    monkeypatch.setattr(edit.runtime.projects, "set_initial_active_outputs", switch_source)
    saved = _render(edit, service).output_bindings["preview"]
    revision = edit.runtime.artifacts.get_revision(saved)
    assert ArtifactInputRef("source_video", InputRefKind.ARTIFACT, edit.source_id) in revision.input_refs
    assert _active(edit) == saved
    with pytest.raises(StageNotRunnableError):
        service.resolve_current(edit.project_id)


def test_post_render_validation_detects_earlier_gate_revoked_while_checking_later_gate(edit, monkeypatch):
    rendered = False

    def renderer(*args):
        nonlocal rendered
        rendered = True
        return _renderer(*args)

    get_view = edit.runtime.states.get_view

    def revoke_while_checking_timeline(project_id, stage_id):
        if rendered and stage_id == "build_timeline":
            edit.runtime.projects.clear_approval(project_id, "analyze_source")
        return get_view(project_id, stage_id)

    monkeypatch.setattr(edit.runtime.states, "get_view", revoke_while_checking_timeline)
    attempt = _service(edit, renderer).render(edit.project_id)

    assert rendered
    assert attempt.status is TaskStatus.FAILED
    assert not attempt.output_bindings
    assert _family(edit) is None


@pytest.mark.parametrize("register_reuse", [False, True])
def test_preview_cannot_be_forged_by_copying_revision_fields(edit, register_reuse):
    service = _service(edit)
    first = _render(edit, service).output_bindings["preview"]
    artifacts = edit.runtime.artifacts
    base = artifacts.get_revision(first)
    draft = artifacts.create_draft(base.family_id)
    draft.producer = base.producer
    draft.input_refs = base.input_refs
    draft.payload_schema_version = base.payload_schema_version
    draft.metadata = dict(base.metadata)
    draft.replace_content(b"not a rendered preview", media_type="video/mp4", storage=StorageMode.FILE)
    forged = artifacts.save_revision(draft).artifact_id
    if register_reuse:
        attempt = edit.runtime.reuse_stage_outputs(edit.project_id, "render_preview", {"preview": forged})
        assert attempt.status is TaskStatus.SUCCEEDED

    with pytest.raises(ValueError, match="successful Preview render"):
        service.set_active(edit.project_id, forged)
    assert _active(edit) == first
    # Generic Runtime selection alone must not bypass playback's validation.
    edit.runtime.projects.set_active(edit.project_id, "render_preview", "preview", forged)
    with pytest.raises(ValueError, match="successful Preview render"):
        service.resolve_current(edit.project_id)


@pytest.mark.parametrize("invalid", ["producer", "metadata", "variant", "dependency"])
def test_selection_rejects_incompatible_preview_revisions(edit, invalid):
    service = _service(edit)
    first = _render(edit, service).output_bindings["preview"]
    artifacts = edit.runtime.artifacts
    base = artifacts.get_revision(first)
    family_id = base.family_id
    if invalid == "variant":
        family_id = artifacts.get_or_create_family(
            ArtifactOwner.project(edit.project_id), "preview_video", variant_key="growth"
        ).family_id
    draft = artifacts.create_draft(family_id)
    draft.producer = base.producer
    draft.input_refs = base.input_refs
    draft.payload_schema_version = base.payload_schema_version
    draft.metadata = dict(base.metadata)
    if invalid == "producer":
        draft.producer = replace(base.producer, stage_run_id="stagerun_other")
    if invalid == "metadata":
        draft.metadata["frame_count"] = 49
    if invalid == "dependency":
        replacement = edit.media.import_video("asset_source", b"different prepared video")
        draft.input_refs = tuple(
            replace(ref, id=replacement.artifact_id) if ref.slot == "source_video" else ref
            for ref in base.input_refs
        )
    draft.replace_content(b"another test preview", media_type="video/mp4", storage=StorageMode.FILE)
    forged = artifacts.save_revision(draft).artifact_id

    with pytest.raises(ValueError):
        service.set_active(edit.project_id, forged)
    assert _active(edit) == first
