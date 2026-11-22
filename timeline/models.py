"""Immutable payloads for the single-track Timeline v1 schema."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, fields
from typing import ClassVar


TIMELINE_TYPE = "timeline"
FRAMES_PER_SECOND = 25
MICROSECONDS_PER_SECOND = 1_000_000
FRAME_DURATION_US = MICROSECONDS_PER_SECOND // FRAMES_PER_SECOND


def _check_identifier(value: object, prefix: str, path: str) -> None:
    if isinstance(value, str) and value.startswith(prefix):
        suffix = value[len(prefix):]
        try:
            parsed = uuid.UUID(suffix)
        except ValueError:
            pass
        else:
            if parsed.version == 4 and str(parsed) == suffix:
                return
    raise ValueError(f"{path} must be a canonical {prefix}<UUIDv4> ID")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"duplicate JSON object field: {name}")
        result[name] = value
    return result


@dataclass(frozen=True)
class TimelineClip:
    scene_id: str
    source_segment_id: str
    start_frame: int
    frame_count: int
    source_in_us: int
    source_out_us: int

    def __post_init__(self) -> None:
        _check_identifier(self.scene_id, "scene_", "scene_id")
        _check_identifier(self.source_segment_id, "seg_", "source_segment_id")
        for field_name in ("start_frame", "frame_count", "source_in_us", "source_out_us"):
            if type(getattr(self, field_name)) is not int:
                raise ValueError(f"{field_name} must be an integer")
        if self.start_frame < 0 or self.source_in_us < 0:
            raise ValueError("start_frame and source_in_us must be nonnegative")
        if self.frame_count <= 0:
            raise ValueError("frame_count must be positive")
        if self.source_out_us - self.source_in_us != self.frame_count * FRAME_DURATION_US:
            raise ValueError("source range must match the clip's output duration")


_CLIP_FIELDS = frozenset(field.name for field in fields(TimelineClip))


@dataclass(frozen=True)
class TimelineV1:
    clips: tuple[TimelineClip, ...]
    frames_per_second: int = FRAMES_PER_SECOND

    SCHEMA_VERSION: ClassVar[str] = "timeline.v1"

    def __post_init__(self) -> None:
        if (
            type(self.frames_per_second) is not int
            or self.frames_per_second != FRAMES_PER_SECOND
        ):
            raise ValueError(f"frames_per_second must be {FRAMES_PER_SECOND}")
        if not isinstance(self.clips, (tuple, list)) or not self.clips:
            raise ValueError("clips must be a nonempty array of TimelineClip values")
        clips = tuple(self.clips)
        expected_start_frame = 0
        for clip in clips:
            if not isinstance(clip, TimelineClip):
                raise ValueError("clips must contain TimelineClip values")
            if clip.start_frame != expected_start_frame:
                raise ValueError("output clips must be contiguous starting at frame zero")
            expected_start_frame += clip.frame_count
        object.__setattr__(self, "clips", clips)

    def to_json_bytes(self) -> bytes:
        data = {
            "schema_version": self.SCHEMA_VERSION,
            "frames_per_second": self.frames_per_second,
            "clips": [
                {name: getattr(clip, name) for name in _CLIP_FIELDS}
                for clip in self.clips
            ],
        }
        serialized = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return (serialized + "\n").encode("utf-8")

    @classmethod
    def from_json_bytes(cls, value: bytes) -> TimelineV1:
        if not isinstance(value, bytes):
            raise ValueError("Timeline must be UTF-8 JSON bytes")
        try:
            data = json.loads(value.decode("utf-8"), object_pairs_hook=_unique_json_object)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Timeline must be a UTF-8 JSON object") from exc
        if not isinstance(data, dict) or data.keys() != {
            "schema_version", "frames_per_second", "clips",
        }:
            raise ValueError(
                f"{cls.SCHEMA_VERSION} requires exactly schema_version, frames_per_second, and clips"
            )
        if data["schema_version"] != cls.SCHEMA_VERSION:
            raise ValueError(f"schema_version must be {cls.SCHEMA_VERSION}")
        if not isinstance(data["clips"], list):
            raise ValueError("clips must be a JSON array")
        clips = []
        for index, item in enumerate(data["clips"]):
            if not isinstance(item, dict) or item.keys() != _CLIP_FIELDS:
                raise ValueError(f"clips[{index}] must contain exactly the TimelineClip fields")
            clips.append(TimelineClip(**item))
        return cls(clips=tuple(clips), frames_per_second=data["frames_per_second"])
