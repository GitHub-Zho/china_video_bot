"""Compose persistent Workspace stores with an isolated, local-only demo."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from artifacts import ArtifactOwner, ArtifactRepository
from planning.capabilities import PlannerRequest, PlannerResult
from planning.control import PREVIEW_EDITOR_WORKFLOW_PIN
from planning.executors import register_planning_executor
from planning.models import EditPlanScene
from planning.workflow import build_editor_workflow
from preview.workflow import PREVIEW_STAGE_ID, build_preview_workflow
from runtime import RuntimeArtifactReferenceChecker, RuntimeRepository, WorkflowCatalog, WorkflowRuntime
from source_assets import SourceAssetRepository
from timeline.prepared import PreparedSourceService
from timeline.workflow import PREPARED_VIDEO_TYPE, SOURCE_VIDEO_SLOT, TIMELINE_STAGE_ID, build_timeline_workflow
from understanding import (
    ANALYSIS_EXECUTOR_ID,
    PRIMARY_VIDEO_ROLE,
    TRANSCRIPTION_EXECUTOR_ID,
    TranscriptSpan,
    TranscriptV1,
    build_understanding_workflow,
    effective_segments,
    make_transcript_grounded_analysis_executor,
    make_transcription_executor,
)
from workflow import ExecutorRegistry

from .service import WorkspaceService


_DEMO_ASSET_ID = "asset_workspace_demo_v1"
_DEMO_DURATION = 6
_DEMO_SPLIT = 3
_DEMO_MAX_BYTES = 2 * 1024 * 1024
_LOCAL_RUNS = (TIMELINE_STAGE_ID, PREVIEW_STAGE_ID)
_DEMO_RUNS = ("transcribe_source", "analyze_source", "plan_source", *_LOCAL_RUNS)


class WorkspaceStores:
    """Use distinct Runtime, source, and Artifact repositories for each store."""

    def __init__(self, data_root: Path, *, real_root: Path | None = None) -> None:
        root = Path(data_root).expanduser().resolve()
        demo_root = (root / "demo").resolve()
        projects_root = (
            Path(real_root).expanduser() if real_root is not None else root / "projects"
        ).resolve()
        # Resolve each repository as well as its parent: an existing mount can
        # share an Artifact or Runtime directory through a symlink.
        demo_paths = _repository_paths(demo_root)
        real_paths = _repository_paths(projects_root)
        demo_roots = (demo_root, *demo_paths)
        real_roots = (projects_root, *real_paths)
        if any(
            left.is_relative_to(right) or right.is_relative_to(left)
            for left in demo_roots for right in real_roots
        ):
            raise ValueError("Demo and real project stores must use separate directories")
        self.blocked_paths: tuple[Path, ...] = (*demo_roots, *real_roots)
        self._stores = {
            "demo": _compose(*demo_paths, demo=True),
            "projects": _compose(*real_paths, demo=False),
        }

    def get(self, store_id: str) -> WorkspaceService:
        try:
            return self._stores[store_id]
        except KeyError:
            raise LookupError("Unknown Workspace store") from None

    def create_demo(self, title: str) -> str:
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Enter a title for the demo project")
        projects = self.get("demo").runtime.projects
        video = PreparedSourceService(projects, max_bytes=_DEMO_MAX_BYTES).import_video(
            _DEMO_ASSET_ID, _make_demo_video(),
        )
        pin = PREVIEW_EDITOR_WORKFLOW_PIN
        return projects.create_project(
            title.strip(),
            workflow_id=pin.workflow_id,
            workflow_version=pin.workflow_version,
            source_bindings={PRIMARY_VIDEO_ROLE: _DEMO_ASSET_ID},
            project_inputs={SOURCE_VIDEO_SLOT: video.artifact_id},
        ).project_id


def _repository_paths(root: Path) -> tuple[Path, Path, Path]:
    return (
        (root / "runtime").resolve(), (root / "artifacts").resolve(), (root / "assets").resolve(),
    )


def _compose(runtime_path: Path, artifact_path: Path, asset_path: Path, *, demo: bool) -> WorkspaceService:
    repository = RuntimeRepository(runtime_path)
    artifacts = ArtifactRepository(
        artifact_path, external_reference_checker=RuntimeArtifactReferenceChecker(repository),
    )
    catalog = WorkflowCatalog((
        build_understanding_workflow(), build_editor_workflow(),
        build_timeline_workflow(), build_preview_workflow(),
    ))
    executors = ExecutorRegistry()
    runtime = WorkflowRuntime(repository, catalog, artifacts, executors)
    if demo:
        def resolve_sample(asset_id: str) -> str:
            if asset_id != _DEMO_ASSET_ID:
                raise ValueError("Synthetic capabilities only accept the demo sample Asset")
            family = artifacts.find_family(ArtifactOwner.asset(asset_id), PREPARED_VIDEO_TYPE)
            revisions = () if family is None else artifacts.list_revisions(family.family_id)
            if not revisions:
                raise ValueError("The demo sample video is unavailable")
            return str(artifacts.resolve_content(revisions[0].artifact_id))

        executors.register(
            TRANSCRIPTION_EXECUTOR_ID,
            make_transcription_executor(
                _demo_transcript, asset_resolver=resolve_sample,
                transcription_profile="demo.synthetic_transcript.v1",
            ),
        )
        executors.register(
            ANALYSIS_EXECUTOR_ID,
            make_transcript_grounded_analysis_executor(
                _demo_analysis, asset_resolver=resolve_sample, artifacts=artifacts,
                analysis_profile="demo.synthetic_analysis.v1",
                prompt_template_version="demo.scripted_observations.v1",
                sampling_profile="demo.generated_animation.v1",
            ),
        )
        register_planning_executor(runtime, planner=_demo_plan, planner_profile="demo.synthetic_plan.v1")
    return WorkspaceService(
        runtime, sources=SourceAssetRepository(asset_path),
        runnable_stages=_DEMO_RUNS if demo else _LOCAL_RUNS,
        synthetic_source_ids=(_DEMO_ASSET_ID,) if demo else (),
    )


def _demo_transcript(_media: str) -> TranscriptV1:
    return TranscriptV1(
        _DEMO_DURATION, "en", "speech",
        (
            TranscriptSpan(0.3, 2.4, "Synthetic cue: follow the teal block as it crosses the cool grid.", None, None),
            TranscriptSpan(3.3, 5.5, "Synthetic cue: notice how the warm scene changes the mood.", None, None),
        ),
    )


def _demo_analysis(_media: str, _topic: str) -> SimpleNamespace:
    return SimpleNamespace(
        summary="Two synthetic motion studies contrast a cool grid with a warm field.",
        steps=(
            SimpleNamespace(
                start_sec=0, action="Introduce the cool study.",
                detail="A teal block drifts across a navy grid.",
            ),
            SimpleNamespace(
                start_sec=_DEMO_SPLIT, action="Switch to the warm study.",
                detail="An amber block moves back across a rust-colored grid.",
            ),
        ),
    )


def _demo_plan(request: PlannerRequest) -> PlannerResult:
    segments = effective_segments(request.understanding)
    target_per_scene = request.control.target_duration_sec / len(segments)
    return PlannerResult(
        tuple(
            EditPlanScene(
                scene_id=f"scene_{uuid4()}",
                role="hook" if index == 0 and request.control.format_preset == "growth" else "body",
                narration=None,
                target_duration_sec=min(target_per_scene, segment.end_sec - segment.start_sec),
                source_segment_ids=(segment.segment_id,),
                visual_intent=segment.visual_description,
                media_strategy="source",
                emotion=None,
                pacing=request.control.pacing,
                overlay_text=None,
                stock_query=None,
                generation_prompt=None,
            )
            for index, segment in enumerate(segments)
        ),
        provider="synthetic_demo",
        model="scripted_motion_study_v1",
    )


def _make_demo_video() -> bytes:
    adjacent = Path(sys.executable).with_name("ffmpeg")
    binary = os.environ.get("FFMPEG_BIN", str(adjacent) if adjacent.is_file() else "ffmpeg")
    inputs = (
        f"color=c=0x173454:s=320x180:r=25:d={_DEMO_SPLIT}",
        f"color=c=0x4ACFC0:s=52x38:r=25:d={_DEMO_SPLIT}",
        f"color=c=0x9E4C28:s=320x180:r=25:d={_DEMO_DURATION - _DEMO_SPLIT}",
        f"color=c=0xFFCF70:s=52x38:r=25:d={_DEMO_DURATION - _DEMO_SPLIT}",
    )
    graph = (
        "[0:v]drawgrid=w=32:h=32:t=1:c=white@0.2[cool];"
        "[cool][1:v]overlay=x=24+65*t:y=64+18*sin(3*t):shortest=1[a];"
        "[2:v]drawgrid=w=40:h=40:t=1:c=white@0.2[warm];"
        "[warm][3:v]overlay=x=244-65*t:y=64+18*cos(3*t):shortest=1[b];"
        "[a][b]concat=n=2:v=1:a=0[v]"
    )
    with TemporaryDirectory(prefix="workspace-demo-") as private_dir:
        out = Path(private_dir) / "sample.mp4"
        try:
            result = subprocess.run(
                [
                    binary, "-v", "error", "-nostdin",
                    *(arg for source in inputs for arg in ("-f", "lavfi", "-i", source)),
                    "-filter_complex_threads", "1", "-filter_complex", graph, "-map", "[v]",
                    "-an", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
                    "-t", str(_DEMO_DURATION), "-fs", str(_DEMO_MAX_BYTES), "-movflags", "+faststart",
                    str(out),
                ],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=False,
            )
        except FileNotFoundError:
            raise ValueError("FFmpeg is unavailable; configure FFMPEG_BIN to create the demo") from None
        except subprocess.TimeoutExpired:
            raise ValueError("FFmpeg timed out creating the demo sample") from None
        except (OSError, ValueError):
            raise ValueError("FFmpeg could not run to create the demo sample") from None
        if result.returncode or result.stderr:
            raise ValueError("FFmpeg reported errors creating the demo sample")
        try:
            with out.open("rb") as video:
                content = video.read(_DEMO_MAX_BYTES + 1)
        except OSError:
            raise ValueError("The generated demo sample could not be read") from None
        if not 0 < len(content) <= _DEMO_MAX_BYTES:
            raise ValueError("The generated demo sample is empty or exceeds its size limit")
        return content
