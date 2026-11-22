"""Import local MP4 bytes and bind one exact prepared source revision."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from artifacts import (
    ArtifactInputRef,
    ArtifactOwner,
    ArtifactProducer,
    ArtifactRepository,
    ArtifactRevision,
    InputRefKind,
    ProducerKind,
    StorageMode,
)
from planning.control import is_supported_timeline_pin
from runtime import ProjectLifecycleStatus, ProjectRuntimeV1, ProjectService
from understanding import PRIMARY_VIDEO_ROLE

from .workflow import PREPARED_VIDEO_TYPE, SOURCE_VIDEO_SLOT


PREPARED_VIDEO_SCHEMA_VERSION = "prepared_source_video.v1"
DEFAULT_MAX_PREPARED_VIDEO_BYTES = 64 * 1024 * 1024
_MP4_MEDIA_TYPE = "video/mp4"
_MP4_BRANDS = {"mp41", "mp42", "avc1", "av01", "dash", "M4V ", "MSNV"}


@dataclass(frozen=True)
class PreparedVideo:
    duration_us: int
    container_duration_us: int
    video_stream_index: int

    def __post_init__(self) -> None:
        for name in ("duration_us", "container_duration_us"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if type(self.video_stream_index) is not int or self.video_stream_index < 0:
            raise ValueError("video_stream_index must be a nonnegative integer")


def probe_prepared_video(content: bytes) -> PreparedVideo:
    """Read timings and stream identity without resolving any external media."""
    if not isinstance(content, bytes) or not content:
        raise ValueError("Prepared source video must be nonempty MP4 bytes")

    adjacent = Path(sys.executable).with_name("ffprobe")
    binary = os.environ.get("FFPROBE_BIN", str(adjacent) if adjacent.is_file() else "ffprobe")
    with TemporaryDirectory(prefix="timeline-video-") as private_dir:
        source = Path(private_dir) / "source.mp4"
        source.write_bytes(content)
        try:
            result = subprocess.run(
                [
                    binary, "-v", "error", "-f", "mov", "-protocol_whitelist", "file",
                    "-enable_drefs", "0", "-count_packets", "-show_entries",
                    "format=duration:format_tags=major_brand,compatible_brands:"
                    "stream=index,codec_type,codec_name,width,height,start_pts,duration_ts,"
                    "time_base,nb_read_packets:"
                    "stream_disposition=attached_pic",
                    "-of", "json", str(source),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
                check=True,
            )
        except FileNotFoundError as exc:
            raise ValueError("FFprobe is unavailable; configure FFPROBE_BIN to import MP4 bytes") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("FFprobe could not read the supplied MP4 bytes") from exc

    # At error log level FFprobe can still report a partial file and exit 0.
    if result.stderr:
        raise ValueError("FFprobe found errors reading the supplied MP4 bytes")

    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError("FFprobe returned invalid MP4 metadata") from exc
    if not isinstance(payload, dict):
        raise ValueError("FFprobe returned invalid MP4 metadata")
    container = payload.get("format")
    streams = payload.get("streams")
    if not isinstance(container, dict) or not isinstance(streams, list):
        raise ValueError("FFprobe returned invalid MP4 metadata")
    if not _has_mp4_brand(container.get("tags")):
        raise ValueError("Prepared source video must be an MP4 container")

    video_streams = []
    for stream in streams:
        if not isinstance(stream, dict):
            raise ValueError("FFprobe returned invalid video stream metadata")
        if stream.get("codec_type") != "video":
            continue
        disposition = stream.get("disposition")
        if not isinstance(disposition, dict) or disposition.get("attached_pic") not in (0, 1):
            raise ValueError("FFprobe returned invalid video stream disposition")
        if disposition["attached_pic"] == 0:
            video_streams.append(stream)
    if len(video_streams) != 1:
        raise ValueError("Prepared MP4 must have exactly one video stream, excluding attached pictures")

    video = video_streams[0]
    if not video.get("codec_name") or not all(
        type(video.get(key)) is int and video[key] > 0 for key in ("width", "height")
    ):
        raise ValueError("Prepared MP4 has no usable video stream")
    packets = video.get("nb_read_packets")
    if (
        not isinstance(packets, str)
        or not packets.isascii()
        or not packets.isdecimal()
        or int(packets) <= 0
    ):
        raise ValueError("Prepared MP4 video stream must contain readable packets")
    # FFprobe's display fields have already been rounded to six decimals.
    # Use exact stream ticks so neither the clock nor the bounds drift.
    start = video.get("start_pts")
    if type(start) is not int or start != 0:
        raise ValueError("Prepared MP4 video stream start_pts must be zero")
    container_seconds = _probe_seconds(container.get("duration"), "container_duration_us")
    return PreparedVideo(
        duration_us=_stream_duration_us(video.get("duration_ts"), video.get("time_base")),
        container_duration_us=int(Fraction(container_seconds) * 1_000_000),
        video_stream_index=video.get("index"),
    )


def _stream_duration_us(ticks: object, time_base: object) -> int:
    if type(ticks) is not int or ticks <= 0 or not isinstance(time_base, str):
        raise ValueError("FFprobe did not report a usable video stream duration")
    try:
        unit = Fraction(time_base)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("FFprobe did not report a valid video stream time base") from exc
    if unit <= 0:
        raise ValueError("FFprobe did not report a positive video stream time base")
    return int(ticks * unit * 1_000_000)


def _has_mp4_brand(tags: object) -> bool:
    # FFprobe uses the same demuxer for QuickTime, MP4, 3GP and related formats.
    if not isinstance(tags, dict):
        return False
    major = tags.get("major_brand")
    compatible = tags.get("compatible_brands", "")
    if not isinstance(major, str) or not isinstance(compatible, str):
        return False
    brands = [major, *(compatible[i:i + 4] for i in range(0, len(compatible), 4))]
    return any(brand in _MP4_BRANDS or brand[:3] == "iso" and len(brand) == 4 for brand in brands)


def _probe_seconds(raw: object, label: str) -> Decimal:
    if not isinstance(raw, str):
        raise ValueError(f"FFprobe did not report {label}")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"FFprobe did not report a valid {label}") from exc
    if not value.is_finite():
        raise ValueError(f"FFprobe did not report a finite {label}")
    return value


def _primary_video_ref(asset_id: str) -> ArtifactInputRef:
    return ArtifactInputRef(PRIMARY_VIDEO_ROLE, InputRefKind.ASSET, asset_id)


def load_prepared_video(
    artifacts: ArtifactRepository, asset_id: str, artifact_id: str
) -> PreparedVideo:
    """Verify the exact live Artifact and its content, then return recorded timings."""
    revision = artifacts.get_revision(artifact_id)
    family = artifacts.get_family(revision.family_id)
    if family.owner != ArtifactOwner.asset(asset_id):
        raise ValueError("Prepared source video must belong to this source Asset")
    if (
        family.artifact_type != PREPARED_VIDEO_TYPE
        or revision.artifact_type != PREPARED_VIDEO_TYPE
        or family.variant_key is not None
        or revision.payload_schema_version != PREPARED_VIDEO_SCHEMA_VERSION
        or revision.input_refs != (_primary_video_ref(asset_id),)
        or revision.content_ref.storage is not StorageMode.BLOB
        or revision.content_ref.media_type != _MP4_MEDIA_TYPE
        or revision.content_ref.size_bytes <= 0
    ):
        raise ValueError("Prepared source video does not match the Artifact contract")
    if set(revision.metadata) != {"duration_us", "container_duration_us", "video_stream_index"}:
        raise ValueError("Prepared source video has invalid metadata fields")
    prepared = PreparedVideo(**revision.metadata)
    artifacts.resolve_content(artifact_id)
    return prepared


class PreparedSourceService:
    def __init__(
        self,
        projects: ProjectService,
        *,
        probe: Callable[[bytes], PreparedVideo] = probe_prepared_video,
        max_bytes: int = DEFAULT_MAX_PREPARED_VIDEO_BYTES,
    ) -> None:
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        self.projects = projects
        self.artifacts = projects.artifacts
        self.probe = probe
        self.max_bytes = max_bytes

    def import_video(self, asset_id: str, content: bytes) -> ArtifactRevision:
        owner = ArtifactOwner.asset(asset_id)
        if not isinstance(content, bytes) or not content:
            raise ValueError("Prepared source video must be nonempty MP4 bytes")
        if len(content) > self.max_bytes:
            raise ValueError(f"Prepared source video exceeds the {self.max_bytes}-byte size limit")
        prepared = self.probe(content)
        if not isinstance(prepared, PreparedVideo):
            raise ValueError("Prepared source video probe must return PreparedVideo metadata")

        family = self.artifacts.get_or_create_family(owner, PREPARED_VIDEO_TYPE)
        draft = self.artifacts.create_draft(family.family_id)
        draft.payload_schema_version = PREPARED_VIDEO_SCHEMA_VERSION
        draft.producer = ArtifactProducer(ProducerKind.IMPORT)
        draft.input_refs = (_primary_video_ref(asset_id),)
        draft.metadata = asdict(prepared)
        draft.replace_content(content, media_type=_MP4_MEDIA_TYPE, storage=StorageMode.BLOB)
        return self.artifacts.save_revision(draft)

    def select(self, project_id: str, artifact_id: str | None) -> ProjectRuntimeV1:
        project = self.projects.get_project(project_id)
        if not is_supported_timeline_pin(project.workflow):
            raise ValueError("Prepared source video selection requires video_grounded.editor@1.1 or @1.2")
        if project.deleted_at is not None or project.lifecycle_status is not ProjectLifecycleStatus.ACTIVE:
            raise ValueError("Prepared source video selection requires an active Project")
        asset_id = project.source_bindings.get(PRIMARY_VIDEO_ROLE)
        if project.source_bindings.keys() != {PRIMARY_VIDEO_ROLE} or not isinstance(asset_id, str):
            raise ValueError("Prepared source video selection requires a single primary_video Asset")
        if artifact_id is not None:
            if not isinstance(artifact_id, str):
                raise ValueError("Prepared source video selection requires one exact Artifact ID")
            load_prepared_video(self.artifacts, asset_id, artifact_id)
        return self.projects.set_project_input(project_id, SOURCE_VIDEO_SLOT, artifact_id)
