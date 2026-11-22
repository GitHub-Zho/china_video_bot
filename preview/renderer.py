"""Render and verify a local, silent fixed-profile Timeline preview."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from timeline.models import FRAMES_PER_SECOND, MICROSECONDS_PER_SECOND, TimelineClip, TimelineV1


PREVIEW_PROFILE = "source_preview.v1"
PREVIEW_WIDTH = 640
PREVIEW_HEIGHT = 360
PREVIEW_MAX_CLIPS = 64
PREVIEW_MAX_FRAMES = 3_000
PREVIEW_MAX_BYTES = 32 * 1024 * 1024

_TOTAL_TIMEOUT = 120
_PROCESS_TIMEOUT = 30
_LOCAL_MP4 = ("-f", "mov", "-protocol_whitelist", "file", "-enable_drefs", "0")


class PreviewRenderError(ValueError):
    """A render failure safe to record in a durable Task message."""


def _run(tool: str, args: list[str], deadline: float, action: str) -> bytes:
    adjacent = Path(sys.executable).with_name(tool)
    binary = os.environ.get(f"{tool.upper()}_BIN", str(adjacent) if adjacent.is_file() else tool)
    name = "FFmpeg" if tool == "ffmpeg" else "FFprobe"
    timeout = min(_PROCESS_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        raise PreviewRenderError("Preview subprocess time budget was exhausted")
    try:
        result = subprocess.run(
            [binary, "-v", "error", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise PreviewRenderError(f"{name} is unavailable; configure {tool.upper()}_BIN") from None
    except subprocess.TimeoutExpired:
        raise PreviewRenderError(f"Preview timed out during {action}") from None
    except (OSError, ValueError):
        raise PreviewRenderError(f"{name} could not run during {action}") from None
    # At the error log level, even stderr from an exit-0 process can signal
    # incomplete media or decode errors. Never include stderr in a Task error.
    if result.returncode or result.stderr:
        raise PreviewRenderError(f"{name} reported errors during {action}")
    return result.stdout


def _probe(path: Path, entries: list[str], deadline: float, action: str) -> dict:
    raw = _run(
        "ffprobe", [*_LOCAL_MP4, *entries, "-of", "json", str(path)], deadline, action
    )
    try:
        data = json.loads(raw)
    except ValueError:
        raise PreviewRenderError(f"FFprobe returned invalid metadata during {action}") from None
    if not isinstance(data, dict):
        raise PreviewRenderError(f"FFprobe returned invalid metadata during {action}")
    return data


def _source_time_base(source: Path, stream_index: int, deadline: float) -> Fraction:
    data = _probe(
        source,
        [
            "-select_streams", str(stream_index), "-show_entries",
            "stream=index,codec_type,time_base,start_pts:stream_disposition=attached_pic",
        ],
        deadline,
        "source inspection",
    )
    streams = data.get("streams")
    if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
        raise PreviewRenderError("Prepared source video stream index is unavailable")
    stream = streams[0]
    if (
        stream.get("index") != stream_index
        or stream.get("codec_type") != "video"
        or stream.get("start_pts") != 0
        or stream.get("disposition") != {"attached_pic": 0}
    ):
        raise PreviewRenderError("Prepared source video stream is not usable")
    try:
        time_base = Fraction(stream["time_base"])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        raise PreviewRenderError("Prepared source video stream has invalid timing") from None
    if time_base <= 0:
        raise PreviewRenderError("Prepared source video stream has invalid timing")
    return time_base


def _verify_video(path: Path, frame_count: int, deadline: float, label: str) -> None:
    data = _probe(
        path,
        [
            "-count_frames", "-show_frames", "-show_entries",
            "format=format_name:"
            "stream=codec_type,codec_name,width,height,pix_fmt,sample_aspect_ratio,"
            "r_frame_rate,avg_frame_rate,time_base,duration_ts,nb_read_frames:"
            "frame=best_effort_timestamp",
        ],
        deadline,
        f"{label} verification",
    )
    streams = data.get("streams")
    container = data.get("format")
    if (
        not isinstance(container, dict)
        or "mp4" not in str(container.get("format_name", "")).split(",")
        or not isinstance(streams, list)
        or len(streams) != 1
        or not isinstance(streams[0], dict)
    ):
        raise PreviewRenderError(f"{label} is not a single-stream MP4")

    stream = streams[0]
    required = {
        "codec_type": "video",
        "codec_name": "h264",
        "width": PREVIEW_WIDTH,
        "height": PREVIEW_HEIGHT,
        "pix_fmt": "yuv420p",
        "sample_aspect_ratio": "1:1",
        "avg_frame_rate": f"{FRAMES_PER_SECOND}/1",
        "r_frame_rate": f"{FRAMES_PER_SECOND}/1",
    }
    frames = data.get("frames")
    if (
        stream.get("nb_read_frames") != str(frame_count)
        or not isinstance(frames, list)
        or len(frames) != frame_count
    ):
        raise PreviewRenderError(f"{label} did not supply the required frame count")
    if any(stream.get(key) != value for key, value in required.items()):
        raise PreviewRenderError(f"{label} does not match the Preview video profile")
    try:
        time_base = Fraction(stream["time_base"])
        actual_duration = stream["duration_ts"] * time_base
        timestamps = [
            frame["best_effort_timestamp"] * time_base for frame in frames
        ]
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        raise PreviewRenderError(f"{label} has invalid frame timing") from None
    if (
        time_base <= 0
        or actual_duration != Fraction(frame_count, FRAMES_PER_SECOND)
        or any(timestamp != Fraction(i, FRAMES_PER_SECOND) for i, timestamp in enumerate(timestamps))
    ):
        raise PreviewRenderError(f"{label} does not match the Preview frame cadence")


def _encode_clip(
    source: Path,
    stream_index: int,
    source_time_base: Fraction,
    clip: TimelineClip,
    output: Path,
    deadline: float,
) -> None:
    # FFmpeg's time-based trim options can round a cut to the nearest tick.
    # A ceiling on both endpoints implements start <= PTS < end exactly.
    def cutoff(microseconds: int) -> int:
        return math.ceil(Fraction(microseconds, MICROSECONDS_PER_SECOND) / source_time_base)

    width, height = PREVIEW_WIDTH, PREVIEW_HEIGHT
    filters = (
        f"trim=start_pts={cutoff(clip.source_in_us)}:end_pts={cutoff(clip.source_out_us)},"
        f"setpts=PTS-STARTPTS,fps={FRAMES_PER_SECOND},"
        f"scale=w='max(2,2*trunc(min({width},{height}*dar)/2))':"
        f"h='max(2,2*trunc(min({height},{width}/dar)/2))',"
        f"setsar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black"
    )
    _run(
        "ffmpeg",
        [
            "-nostdin", "-xerror", "-copyts", *_LOCAL_MP4, "-i", str(source),
            "-map", f"0:{stream_index}",
            "-map_metadata", "-1", "-map_metadata:s:v", "-1", "-map_chapters", "-1",
            "-filter:v", filters, "-frames:v", str(clip.frame_count), "-vsync", "0",
            "-c:v", "libx264", "-preset", "veryfast", "-bf", "0", "-pix_fmt", "yuv420p",
            "-crf", "23", "-maxrate", "1600k", "-bufsize", "3200k",
            "-video_track_timescale", "25000", "-f", "mp4", str(output),
        ],
        deadline,
        "clip encoding",
    )


def render_preview(source_path: Path, video_stream_index: int, timeline: TimelineV1) -> bytes:
    """Encode each cut before concatenating, then return only verified MP4 bytes."""
    if not isinstance(timeline, TimelineV1):
        raise PreviewRenderError("Preview requires a TimelineV1")
    if type(video_stream_index) is not int or video_stream_index < 0:
        raise PreviewRenderError("Preview video stream index must be a nonnegative integer")
    if len(timeline.clips) > PREVIEW_MAX_CLIPS:
        raise PreviewRenderError("Timeline exceeds the Preview clip limit")
    frame_count = sum(clip.frame_count for clip in timeline.clips)
    if frame_count > PREVIEW_MAX_FRAMES:
        raise PreviewRenderError("Timeline exceeds the Preview frame limit")
    if not isinstance(source_path, Path):
        raise PreviewRenderError("Preview requires a local source file")
    try:
        source = source_path.resolve(strict=True)
        is_file = source.is_file()
    except (OSError, RuntimeError, ValueError):
        raise PreviewRenderError("Preview requires a local source file") from None
    if not is_file:
        raise PreviewRenderError("Preview requires a local source file")

    deadline = time.monotonic() + _TOTAL_TIMEOUT
    time_base = _source_time_base(source, video_stream_index, deadline)
    try:
        with TemporaryDirectory(prefix="source-preview-") as directory:
            workspace = Path(directory)
            files = []
            for i, clip in enumerate(timeline.clips):
                path = workspace / f"clip-{i:02d}.mp4"
                _encode_clip(source, video_stream_index, time_base, clip, path, deadline)
                _verify_video(path, clip.frame_count, deadline, f"Preview clip {i + 1}")
                files.append(f"file {path.name}\n")

            manifest = workspace / "clips.ffconcat"
            manifest.write_text("ffconcat version 1.0\n" + "".join(files), encoding="ascii")
            output = workspace / "preview.mp4"
            _run(
                "ffmpeg",
                [
                    "-nostdin", "-xerror", "-f", "concat", "-safe", "1",
                    "-protocol_whitelist", "file", "-i", str(manifest),
                    "-map", "0:v:0", "-c:v", "copy", "-movflags", "+faststart",
                    "-video_track_timescale", "25000", "-f", "mp4", str(output),
                ],
                deadline,
                "clip concatenation",
            )
            size = output.stat().st_size
            if not 0 < size <= PREVIEW_MAX_BYTES:
                raise PreviewRenderError("Preview is empty or exceeds the output size limit")
            _verify_video(output, frame_count, deadline, "Final Preview")
            return output.read_bytes()
    except OSError:
        raise PreviewRenderError("Preview could not use its local rendering workspace") from None
