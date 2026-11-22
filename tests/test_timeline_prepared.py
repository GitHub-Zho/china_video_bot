import json
import os
import subprocess
from decimal import localcontext

import pytest

from artifacts import (
    ArtifactConflictError,
    ArtifactInputRef,
    ArtifactOwner,
    ArtifactProducer,
    ArtifactRepository,
    InputRefKind,
    ProducerKind,
    StorageMode,
)
from artifacts.storage import ContentIntegrityError
from planning.workflow import build_editor_workflow, create_editor_project
from runtime import ProjectService, RuntimeRepository, WorkflowCatalog
from timeline import prepared
from timeline.prepared import PreparedSourceService, PreparedVideo, load_prepared_video
from timeline.workflow import build_timeline_workflow


@pytest.fixture
def project_store(tmp_path):
    catalog = WorkflowCatalog((build_editor_workflow(), build_timeline_workflow()))
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    return ProjectService(RuntimeRepository(tmp_path / "runtime"), catalog, artifacts)


def new_project(projects, *, sources=None):
    return projects.create_project(
        "Timeline",
        workflow_id="video_grounded.editor",
        workflow_version="1.1",
        source_bindings={"primary_video": "source-a"} if sources is None else sources,
    )


def test_import_saves_asset_blob_without_selecting_it(project_store):
    project = new_project(project_store)
    service = PreparedSourceService(project_store, probe=lambda _: PreparedVideo(40_000, 90_000, 1))
    first = service.import_video("source-a", b"fixture MP4 data")
    second = service.import_video("source-a", b"fixture MP4 data")
    artifacts = project_store.artifacts

    family = artifacts.get_family(first.family_id)
    assert family.owner == ArtifactOwner.asset("source-a")
    assert family.artifact_type == "prepared_source_video"
    assert family.variant_key is None
    assert first.payload_schema_version == "prepared_source_video.v1"
    assert first.producer.kind is ProducerKind.IMPORT
    assert first.input_refs == (ArtifactInputRef("primary_video", InputRefKind.ASSET, "source-a"),)
    assert first.content_ref.storage is StorageMode.BLOB
    assert first.content_ref.media_type == "video/mp4"
    assert first.content_ref.path is None
    assert first.metadata == {"duration_us": 40_000, "container_duration_us": 90_000, "video_stream_index": 1}
    assert artifacts.resolve_content(first.artifact_id).read_bytes() == b"fixture MP4 data"
    assert first.artifact_id != second.artifact_id
    assert first.content_ref == second.content_ref
    assert project_store.get_project(project.project_id).artifact_bindings.project_inputs == {}

    selected = service.select(project.project_id, first.artifact_id)
    assert selected.artifact_bindings.project_inputs == {"source_video": first.artifact_id}
    assert load_prepared_video(artifacts, "source-a", first.artifact_id) == PreparedVideo(40_000, 90_000, 1)
    assert service.select(project.project_id, None).artifact_bindings.project_inputs == {"source_video": None}


@pytest.mark.parametrize("content", [b"", b"oversize", bytearray(b"abc"), "/tmp/input.mp4"])
def test_rejects_unbounded_or_non_byte_input_before_probing(project_store, content):
    def unintended_probe(_):
        pytest.fail("input must be rejected before it reaches the probe")

    service = PreparedSourceService(project_store, probe=unintended_probe, max_bytes=3)
    with pytest.raises(ValueError, match="bytes|size"):
        service.import_video("source-a", content)
    assert project_store.artifacts.list_families(ArtifactOwner.asset("source-a")) == ()


def test_probe_failure_leaves_no_artifact(project_store):
    def unusable_video(_):
        raise ValueError("no usable video")

    service = PreparedSourceService(project_store, probe=unusable_video)
    with pytest.raises(ValueError, match="usable video"):
        service.import_video("source-a", b"not an MP4")
    assert project_store.artifacts.list_families(ArtifactOwner.asset("source-a")) == ()


def test_rejects_non_timeline_project_and_non_single_source_binding(project_store):
    old_editor = create_editor_project(project_store, "Editor", "source-a")
    no_source = new_project(project_store, sources={})
    many_sources = new_project(project_store, sources={"primary_video": ["source-a", "source-b"]})
    extra_role = new_project(project_store, sources={"primary_video": "source-a", "other_video": "source-b"})
    archived = new_project(project_store)
    project_store.archive_project(archived.project_id)
    service = PreparedSourceService(project_store)

    for project in (old_editor, no_source, many_sources, extra_role, archived):
        with pytest.raises(ValueError, match=r"editor@1\.1|primary_video|active Project"):
            service.select(project.project_id, None)


def test_rejects_foreign_media_without_replacing_selected_revision(project_store):
    project_id = new_project(project_store).project_id
    service = PreparedSourceService(project_store, probe=lambda _: PreparedVideo(90_000, 90_000, 0))
    original = service.import_video("source-a", b"original")
    foreign = service.import_video("source-b", b"other source")
    service.select(project_id, original.artifact_id)

    with pytest.raises(ValueError, match="source Asset"):
        service.select(project_id, foreign.artifact_id)
    assert project_store.get_project(project_id).artifact_bindings.project_inputs == {
        "source_video": original.artifact_id
    }


@pytest.mark.parametrize(
    "kind",
    ("project-owner", "type", "variant", "schema", "wrong-ref", "extra-ref", "mime", "storage", "empty"),
)
def test_loader_checks_the_entire_artifact_contract(project_store, kind):
    artifacts = project_store.artifacts
    owner = ArtifactOwner.project("source-a") if kind == "project-owner" else ArtifactOwner.asset("source-a")
    family = artifacts.get_or_create_family(
        owner,
        "other" if kind == "type" else "prepared_source_video",
        "growth" if kind == "variant" else None,
    )
    draft = artifacts.create_draft(family.family_id)
    draft.producer = ArtifactProducer(ProducerKind.IMPORT)
    draft.payload_schema_version = "other.v1" if kind == "schema" else "prepared_source_video.v1"
    draft.input_refs = (
        ArtifactInputRef("primary_video", InputRefKind.ASSET, "source-b" if kind == "wrong-ref" else "source-a"),
    )
    if kind == "extra-ref":
        draft.input_refs += (ArtifactInputRef("other_video", InputRefKind.ASSET, "source-b"),)
    draft.metadata = {"duration_us": 90_000, "container_duration_us": 90_000, "video_stream_index": 0}
    draft.replace_content(
        b"" if kind == "empty" else b"fixture",
        media_type="application/json" if kind == "mime" else "video/mp4",
        storage=StorageMode.FILE if kind == "storage" else StorageMode.BLOB,
    )
    invalid = artifacts.save_revision(draft)
    with pytest.raises(ValueError, match="Prepared source video"):
        load_prepared_video(artifacts, "source-a", invalid.artifact_id)


@pytest.mark.parametrize(
    "update",
    ({"duration_us": 0}, {"duration_us": True}, {"duration_us": "100"},
     {"container_duration_us": 1.5}, {"video_stream_index": -1}, {"path": "/video.mp4"}),
)
def test_loader_rejects_invalid_or_unexpected_metadata(project_store, update):
    service = PreparedSourceService(project_store, probe=lambda _: PreparedVideo(100, 200, 0))
    original = service.import_video("source-a", b"fixture")
    artifacts = project_store.artifacts
    altered = artifacts.create_draft(original.family_id, original.artifact_id)
    altered.metadata.update(update)
    invalid = artifacts.save_revision(altered)
    with pytest.raises(ValueError, match="duration_us|video_stream_index|metadata"):
        load_prepared_video(artifacts, "source-a", invalid.artifact_id)


@pytest.mark.parametrize("problem", ["deleted", "purged", "tampered", "missing"])
def test_loader_requires_live_checksummed_content(project_store, problem):
    service = PreparedSourceService(project_store, probe=lambda _: PreparedVideo(90_000, 90_000, 0))
    revision = service.import_video("source-a", b"MP4 data")
    artifacts = project_store.artifacts
    artifact_id = revision.artifact_id
    if problem in ("deleted", "purged"):
        artifacts.soft_delete_revision(artifact_id)
        if problem == "purged":
            artifacts.purge_revision(artifact_id)
        error = ArtifactConflictError
    else:
        path = artifacts.resolve_content(artifact_id)
        if problem == "tampered":
            path.write_bytes(b"MP5 data")  # Same size; only the digest changes.
        else:
            path.unlink()
        error = ContentIntegrityError
    with pytest.raises(error):
        load_prepared_video(artifacts, "source-a", artifact_id)


def ffprobe_result(monkeypatch, *streams):
    payload = {"streams": streams, "format": {"duration": "0.3900099", "tags": {"major_brand": "isom"}}}
    monkeypatch.setattr(
        prepared.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout=json.dumps(payload), stderr=""
        )
    )


def video_stream(**changes):
    return {
        "index": 2, "codec_name": "mpeg4", "codec_type": "video", "width": 16, "height": 16,
        "start_time": "0.000000", "start_pts": 0, "duration": "0.210006", "duration_ts": 2_100_059,
        "time_base": "1/10000000", "nb_read_packets": "5", "disposition": {"attached_pic": 0},
        **changes,
    }


def test_probe_excludes_attached_pictures_and_floors_separate_durations(monkeypatch):
    ffprobe_result(monkeypatch, video_stream(index=0, disposition={"attached_pic": 1}), video_stream())
    with localcontext() as context:
        context.prec = 3
        assert prepared.probe_prepared_video(b"fixture") == PreparedVideo(210_005, 390_009, 2)


@pytest.mark.parametrize(
    "streams",
    ((), (video_stream(disposition={"attached_pic": 1}),), (video_stream(), video_stream(index=3)),
     (video_stream(start_pts=None),), (video_stream(start_pts=1),),
     (video_stream(duration_ts=None),), (video_stream(duration_ts=1),), (video_stream(time_base="1/0"),),
     (video_stream(width=0),), (video_stream(nb_read_packets=None),),
     (video_stream(nb_read_packets="0"),), (video_stream(nb_read_packets="1.5"),)),
)
def test_probe_rejects_ambiguous_unusable_or_nonzero_clock_video(monkeypatch, streams):
    ffprobe_result(monkeypatch, *streams)
    with pytest.raises(ValueError, match="video stream|start_pts|duration_us"):
        prepared.probe_prepared_video(b"fixture")


@pytest.fixture
def ffmpeg_binary():
    ffmpeg = os.environ.get("FFMPEG_BIN", "ffmpeg")
    ffprobe = os.environ.get("FFPROBE_BIN", "ffprobe")
    for binary in (ffmpeg, ffprobe):
        try:
            subprocess.run([binary, "-version"], check=True, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pytest.skip("configured FFmpeg and FFprobe executables are unavailable")
    return ffmpeg


def test_probe_real_tiny_mp4_with_audio_tail(tmp_path, ffmpeg_binary):
    source = tmp_path / "two-frames.mp4"
    subprocess.run(
        [ffmpeg_binary, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=size=16x16:rate=25:duration=0.08",
         "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=48000", "-t", "0.20",
         "-c:v", "mpeg4", "-c:a", "aac", str(source)],
        check=True, capture_output=True, timeout=10,
    )
    result = prepared.probe_prepared_video(source.read_bytes())
    assert result.duration_us == 80_000
    assert result.video_stream_index == 0
    # The audio tail is 200 ms. Some FFmpeg versions add an AAC priming packet.
    assert 200_000 <= result.container_duration_us <= 225_000
    with pytest.raises(ValueError, match="MP4"):
        prepared.probe_prepared_video(b"not video data")


def test_probe_rejects_truncated_fragmented_mp4(ffmpeg_binary):
    data = subprocess.run(
        [ffmpeg_binary, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=size=16x16:rate=25:duration=0.20",
         "-c:v", "mpeg4", "-movflags", "+frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"],
        check=True, capture_output=True, timeout=10,
    ).stdout
    assert prepared.probe_prepared_video(data) == PreparedVideo(200_000, 200_000, 0)
    # Preserve the MP4 and fragment headers, then cut the media packet data.
    with pytest.raises(ValueError, match="MP4"):
        prepared.probe_prepared_video(data[:data.index(b"mdat") + 24])
