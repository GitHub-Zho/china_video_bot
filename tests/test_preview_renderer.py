"""Exercise the Preview contract with an actual H.264 source and local tools."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from timeline.models import TimelineClip, TimelineV1


def _render(source, stream_index, timeline):
    from preview import renderer
    from unittest.mock import patch

    # Capture diagnostics only for these generated local test fixtures.
    # Production Task errors still must omit raw subprocess stderr.
    original_run = subprocess.run

    def diagnostic_run(*args, **kwargs):
        result = original_run(*args, **kwargs)
        if result.returncode and result.stderr:
            print("Synthetic preview subprocess failed:", result.stderr.decode("utf-8", errors="replace"))
        return result

    with patch.object(renderer.subprocess, "run", diagnostic_run):
        return renderer.render_preview(source, stream_index, timeline)


def _timeline(*intervals):
    clips = []
    cursor = 0
    for start, end in intervals:
        count = (end - start) // 40_000
        clips.append(TimelineClip(
            "scene_0b404087-954d-4841-bc7b-aea72d429cd3",
            "seg_5afe2880-ab4c-4b03-b1fd-9b91e397077c",
            cursor,
            count,
            start,
            end,
        ))
        cursor += count
    return TimelineV1(tuple(clips))


@pytest.fixture(scope="module")
def toolchain():
    tools = []
    for name in ("ffmpeg", "ffprobe"):
        adjacent = Path(sys.executable).with_name(name)
        tool = os.environ.get(name.upper() + "_BIN", str(adjacent) if adjacent.is_file() else name)
        if shutil.which(tool) is None:
            pytest.skip(f"{name} is unavailable")
        tools.append(tool)
    return tools


def _run(command):
    return subprocess.run(command, capture_output=True, check=True, timeout=20).stdout


@pytest.fixture(scope="module")
def source_mp4(tmp_path_factory, toolchain):
    ffmpeg, _ = toolchain
    source = tmp_path_factory.mktemp("preview-source") / "colors.mp4"
    _run([
        ffmpeg, "-v", "error", "-nostdin",
        "-f", "lavfi", "-i", "color=c=red:s=96x96:r=25:d=0.4",
        "-f", "lavfi", "-i", "color=c=blue:s=96x96:r=25:d=0.4",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=0.8",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,setsar=2[v]",
        "-map", "2:a", "-map", "[v]",
        "-metadata:s:v", "handler_name=/private/location/source.mp4",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ])
    return source


def test_reverses_cuts_with_exact_frame_boundary_and_preserves_display_aspect(
    tmp_path, toolchain, source_mp4
):
    ffmpeg, ffprobe = toolchain
    output = tmp_path / "preview.mp4"
    output.write_bytes(_render(
        source_mp4,
        1,  # The audio stream is 0; this is an absolute stream index.
        _timeline((480_000, 600_000), (240_000, 400_000)),
    ))

    streams = json.loads(_run([
        ffprobe, "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(output),
    ]))["streams"]
    assert len(streams) == 1
    video = streams[0]
    assert (video["codec_type"], video["codec_name"], video["pix_fmt"]) == ("video", "h264", "yuv420p")
    assert (video["width"], video["height"], video["sample_aspect_ratio"]) == (640, 360, "1:1")
    assert (video["avg_frame_rate"], video["nb_read_frames"]) == ("25/1", "7")
    assert b"/private/location/source.mp4" not in output.read_bytes()

    rgb = _run([ffmpeg, "-v", "error", "-i", str(output), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
    frame_size = 640 * 360 * 3
    assert len(rgb) == frame_size * 7

    def pixel(frame, x, y):
        offset = frame * frame_size + (y * 640 + x) * 3
        return rgb[offset:offset + 3]

    for frame in range(7):
        red, green, blue = pixel(frame, 320, 180)
        assert green < 20
        assert (red < 20 and blue > 200) if frame < 3 else (red > 200 and blue < 20)
        assert max(pixel(frame, 320, 9)) < 20
        # A 2:1 display image in 640x360 fits at 640x320, not 360x360.
        assert max(pixel(frame, 10, 180)) > 200


def test_insufficient_source_frames_fail_instead_of_freezing(source_mp4):
    with pytest.raises(ValueError, match="frame count"):
        _render(source_mp4, 1, _timeline((720_000, 1_040_000)))


def test_cut_between_stream_ticks_keeps_only_frames_with_timestamps_in_range(
    tmp_path, toolchain, source_mp4
):
    ffmpeg, _ = toolchain
    output = tmp_path / "preview.mp4"
    # The red frame at .360000 precedes the cut; the blue frame at .400000
    # is inside it. Rounding the endpoints to nearest source ticks picks red.
    output.write_bytes(_render(source_mp4, 1, _timeline((360_001, 400_001))))
    rgb = _run([
        ffmpeg, "-v", "error", "-i", str(output), "-vf", "crop=2:2:320:180",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ])
    assert len(rgb) == 12
    assert rgb[0] < 20 and rgb[1] < 20 and rgb[2] > 200


def test_refuses_audio_stream_index_instead_of_choosing_video(source_mp4):
    with pytest.raises(ValueError, match="stream is not usable"):
        _render(source_mp4, 0, _timeline((0, 40_000)))


@pytest.mark.parametrize("intervals, message", [
    ([(0, 40_000)] * 65, "clip limit"),
    ([(0, 120_040_000)], "frame limit"),
])
def test_preview_bounds_checked_before_reading_source(tmp_path, intervals, message):
    with pytest.raises(ValueError, match=message):
        _render(tmp_path / "missing.mp4", 0, _timeline(*intervals))


@pytest.mark.parametrize("stream_index", [True, -1, "0", 0.0])
def test_stream_index_must_be_a_nonnegative_integer(tmp_path, stream_index):
    with pytest.raises(ValueError, match="stream index"):
        _render(tmp_path / "missing.mp4", stream_index, _timeline((0, 40_000)))


def test_network_input_is_not_a_local_source():
    with pytest.raises(ValueError, match="local") as error:
        _render(Path("https://example.invalid/not-local.mp4"), 0, _timeline((0, 40_000)))
    assert "example.invalid" not in str(error.value)


def test_invalid_media_error_omits_path(tmp_path, toolchain):
    source = tmp_path / "private-media-name.mp4"
    source.write_bytes(b"not an MP4")
    with pytest.raises(ValueError, match="FFprobe") as error:
        _render(source, 0, _timeline((0, 40_000)))
    assert str(source) not in str(error.value)
    assert source.name not in str(error.value)


def test_subprocess_timeout_hides_command_and_stderr(tmp_path, monkeypatch):
    source = tmp_path / "private-media-name.mp4"
    source.touch()

    def blocked_source_probe(command, **options):
        raise subprocess.TimeoutExpired(command, options["timeout"], stderr=b"private path")

    monkeypatch.setattr(subprocess, "run", blocked_source_probe)
    with pytest.raises(ValueError, match="timed out") as error:
        _render(source, 0, _timeline((0, 40_000)))
    assert source.name not in str(error.value)
    assert "private path" not in str(error.value)


def test_oversize_final_preview_is_rejected(monkeypatch, source_mp4):
    from preview import renderer

    # Lower the limit to stay fast, but exercise the real encoded output.
    monkeypatch.setattr(renderer, "PREVIEW_MAX_BYTES", 500)
    with pytest.raises(ValueError, match="size limit"):
        _render(source_mp4, 1, _timeline((0, 80_000)))
