"""Verify the Workspace's separate stores and provider-free editing loop."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from artifacts import ArtifactNotFoundError, ArtifactRepository, PurgeBlockedError
from planning.workflow import build_editor_workflow, create_editor_project
from preview.workflow import build_preview_workflow, create_preview_project
from runtime import (
    ProjectService,
    RuntimeNotFoundError,
    RuntimeRepository,
    StageNotRunnableError,
    TaskStatus,
    WorkflowCatalog,
)
from source_assets import SourceAssetNotFoundError, SourceAssetRepository
from timeline.service import TimelineService
from timeline.workflow import build_timeline_workflow, create_timeline_project
from understanding import build_understanding_workflow, create_understanding_project
from workflow import ExecutorNotFoundError


@pytest.fixture
def tools():
    resolved = []
    for name in ("ffmpeg", "ffprobe"):
        adjacent = Path(sys.executable).with_name(name)
        tool = os.environ.get(f"{name.upper()}_BIN", str(adjacent) if adjacent.is_file() else name)
        if shutil.which(tool) is None:
            pytest.skip(f"{name} is unavailable")
        resolved.append(tool)
    return resolved


def test_configured_real_project_store_reopens_all_four_pins_without_model_runs(tmp_path, monkeypatch):
    from workspace.composition import WorkspaceStores

    root = tmp_path / "existing"
    assets = SourceAssetRepository(root / "assets")
    source = assets.register_remote_video("https://example.invalid/video", display_name="Existing video")
    repository = RuntimeRepository(root / "runtime")
    projects = ProjectService(
        repository,
        WorkflowCatalog((
            build_understanding_workflow(), build_editor_workflow(),
            build_timeline_workflow(), build_preview_workflow(),
        )),
        ArtifactRepository(root / "artifacts"),
    )
    originals = [
        create(projects, name, source.asset_id)
        for create, name in (
            (create_understanding_project, "Understand"),
            (create_editor_project, "Plan"),
            (create_timeline_project, "Cut"),
            (create_preview_project, "Preview"),
        )
    ]
    monkeypatch.setenv("FFMPEG_BIN", str(tmp_path / "unavailable-ffmpeg"))
    monkeypatch.setenv("FFPROBE_BIN", str(tmp_path / "unavailable-ffprobe"))
    stores = WorkspaceStores(tmp_path / "new", real_root=root)
    real = stores.get("projects")
    assert {project_id for _, project_id in real.list_projects()} == {p.project_id for p in originals}
    assert stores.get("demo").list_projects() == []
    for original in originals:
        assert real.runtime.projects.get_project(original.project_id) == original
        assert not real.describe(original.project_id, "transcribe_source")["can_run"]
        assert all(not repository.get_stage_run(sid).task_ids for sid in original.stage_runs.values())
    preview_project = originals[-1].project_id
    assert not real.describe(preview_project, "plan_source")["can_run"]
    with pytest.raises(StageNotRunnableError, match="unavailable"):
        real.run(preview_project, "plan_source")
    assert real.sources.get(source.asset_id) == source
    for executor_id in ("video_grounded.transcribe_source", "video_grounded.analyze_source"):
        with pytest.raises(ExecutorNotFoundError):
            real.runtime.executors.resolve(executor_id)


def test_demo_creation_fails_cleanly_without_ffmpeg(tmp_path, monkeypatch):
    from workspace.composition import WorkspaceStores

    monkeypatch.setenv("FFMPEG_BIN", str(tmp_path / "missing" / "ffmpeg"))
    stores = WorkspaceStores(tmp_path)
    with pytest.raises(ValueError, match="FFmpeg.*FFMPEG_BIN") as error:
        stores.create_demo("Offline demo")
    assert str(tmp_path) not in str(error.value)
    assert stores.get("demo").list_projects() == []


def test_blocked_paths_cover_linked_existing_repository(tmp_path, create_symlink):
    from workspace.composition import WorkspaceStores

    data_root = tmp_path / "workspace"
    real_root = tmp_path / "projects"
    external_artifacts = tmp_path / "external_artifacts"
    real_root.mkdir()
    create_symlink(real_root / "artifacts", external_artifacts, target_is_directory=True)
    stores = WorkspaceStores(data_root, real_root=real_root)
    assert set(stores.blocked_paths) == {
        (data_root / "demo").resolve(),
        (data_root / "demo" / "runtime").resolve(),
        (data_root / "demo" / "artifacts").resolve(),
        (data_root / "demo" / "assets").resolve(),
        real_root.resolve(),
        (real_root / "runtime").resolve(),
        external_artifacts.resolve(),
        (real_root / "assets").resolve(),
    }


@pytest.mark.parametrize("alias", ["same", "nested", "linked", "linked_artifacts"])
def test_rejects_overlapping_demo_and_real_stores(tmp_path, alias, create_symlink):
    from workspace.composition import WorkspaceStores

    demo_root = tmp_path / "demo"
    real_root = demo_root
    if alias == "nested":
        real_root /= "projects"
    elif alias == "linked":
        real_root = tmp_path / "existing"
        create_symlink(real_root, demo_root, target_is_directory=True)
    elif alias == "linked_artifacts":
        real_root = tmp_path / "existing"
        real_root.mkdir()
        create_symlink(real_root / "artifacts", demo_root / "artifacts", target_is_directory=True)
    with pytest.raises(ValueError, match="separate"):
        WorkspaceStores(tmp_path, real_root=real_root)


def test_demo_round_trip_renders_two_contrasting_cuts_and_reopens(tmp_path, tools, monkeypatch):
    from workspace.composition import WorkspaceStores

    stores = WorkspaceStores(tmp_path)
    project_id = stores.create_demo("Motion study")
    demo = stores.get("demo")
    runtime = demo.runtime
    project = runtime.projects.get_project(project_id)
    assert demo.list_projects() == [("Motion study", project_id)]
    assert stores.get("projects").list_projects() == []
    with pytest.raises(RuntimeNotFoundError):
        stores.get("projects").runtime.projects.get_project(project_id)
    with pytest.raises(SourceAssetNotFoundError):
        demo.sources.get(project.source_bindings["primary_video"])
    source_id = project.artifact_bindings.project_inputs["source_video"]
    with pytest.raises(ArtifactNotFoundError):
        stores.get("projects").runtime.artifacts.get_revision(source_id)
    assert "director_control" not in project.artifact_bindings.project_inputs
    assert all(not runtime.repository.get_stage_run(sid).task_ids for sid in project.stage_runs.values())

    def run(stage):
        attempt = demo.run(project_id, stage)
        assert attempt.status is TaskStatus.SUCCEEDED, attempt.error
        artifact_id, = attempt.output_bindings.values()
        return runtime.artifacts.get_revision(artifact_id)

    transcript = run("transcribe_source")
    understanding = run("analyze_source")
    assert transcript.metadata["transcription_profile"].startswith("demo.")
    assert understanding.metadata["analysis_profile"].startswith("demo.")
    demo.approve(project_id, "analyze_source", understanding.artifact_id)
    control = demo.save(project_id, "director_control", None, {
        "creative_goal": "Compare the two cues",
        "format_preset": "info",
        "target_duration_sec": 4,
        "narration_language": "en",
    })
    demo.select(project_id, "director_control", control.artifact_id)

    plan = run("plan_source")
    assert plan.metadata["provider"] == "synthetic_demo"
    demo.approve(project_id, "plan_source", plan.artifact_id)
    timeline = run("build_timeline")
    cut = TimelineService(runtime).load_payload(project_id, timeline.artifact_id)
    assert [(clip.source_in_us, clip.source_out_us) for clip in cut.clips] == [
        (0, 2_000_000), (3_000_000, 5_000_000),
    ]
    demo.approve(project_id, "build_timeline", timeline.artifact_id)
    preview = run("render_preview")
    path = demo.resolve_preview(project_id, preview.artifact_id)

    # Decode both cuts; the sampled corner is cool blue in one and warm red in the other.
    ffmpeg, _ = tools

    def sample(time):
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-ss", time, "-i", str(path), "-vf", "crop=2:2:8:8",
             "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, timeout=20, check=True,
        )
        return result.stdout[:3]

    cool_red, _, cool_blue = sample("1")
    warm_red, _, warm_blue = sample("3")
    assert cool_blue > cool_red and warm_red > warm_blue

    # Reopening doesn't need FFmpeg, and resolving a checksummed existing Preview doesn't rerender.
    monkeypatch.setenv("FFMPEG_BIN", str(tmp_path / "unavailable-ffmpeg"))
    reopened = WorkspaceStores(tmp_path).get("demo")
    assert reopened.list_projects() == [("Motion study", project_id)]
    assert reopened.resolve_preview(project_id, preview.artifact_id) == path


def test_demo_prepared_source_has_a_retained_runtime_reference(tmp_path, tools):
    from workspace.composition import WorkspaceStores

    stores = WorkspaceStores(tmp_path)
    project_id = stores.create_demo("Retained media")
    runtime = stores.get("demo").runtime
    revision = runtime.projects.get_project(project_id).artifact_bindings.project_inputs["source_video"]
    runtime.artifacts.soft_delete_revision(revision)
    with pytest.raises(PurgeBlockedError, match="external reference"):
        runtime.artifacts.purge_revision(revision)


def test_demo_source_is_displayed_but_cannot_be_uploaded_over(tmp_path, tools):
    from workspace.composition import WorkspaceStores

    stores = WorkspaceStores(tmp_path)
    project_id = stores.create_demo("Reserved sample")
    demo = stores.get("demo")
    source = demo.describe(project_id, "source")
    assert source["content"]["prepared"]["duration_us"] == 6_000_000
    assert not source["can_import"]
    with pytest.raises(ValueError, match="[Dd]emo|[Ss]ynthetic"):
        demo.import_video(project_id, b"user-supplied bytes", confirmed=True)
