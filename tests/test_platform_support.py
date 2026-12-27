"""Run the same tests natively on Windows and POSIX, not only mock branches."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from platform_support import concat_entry, exclusive_file_lock, filter_path, fsync_directory, media_tool, replace_file


def test_cross_process_lock_serializes_writers_and_releases_on_close(tmp_path):
    lock = tmp_path / "shared.lock"
    marker = tmp_path / "child acquired"
    started = tmp_path / "child started"
    code = (
        "from pathlib import Path; from platform_support import exclusive_file_lock\n"
        f"Path({str(started)!r}).touch()\n"
        f"with exclusive_file_lock(Path({str(lock)!r})):\n"
        f"    Path({str(marker)!r}).touch()\n"
    )
    with exclusive_file_lock(lock):
        process = subprocess.Popen([sys.executable, "-c", code])
        try:
            deadline = time.monotonic() + 10
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(.025)
            assert started.exists()
            time.sleep(.2)
            assert not marker.exists() and process.poll() is None
        except BaseException:
            process.kill()
            process.wait(timeout=5)
            raise
    try:
        assert process.wait(timeout=10) == 0 and marker.exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_atomic_replace_of_existing_file_and_directory_policy(tmp_path):
    target = tmp_path / "artifact.json"
    target.write_bytes(b"old")
    for data in (b"new", b"again"):
        temp = tmp_path / "temporary.json"
        with temp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(temp, target)
        fsync_directory(tmp_path)
        assert target.read_bytes() == data and not temp.exists()


def test_tool_configuration_is_authoritative(monkeypatch):
    monkeypatch.setenv("FFMPEG_BIN", "custom-ffmpeg")
    monkeypatch.setenv("FFPROBE_BIN", "custom-ffprobe")
    assert media_tool("ffmpeg") == "custom-ffmpeg"
    assert media_tool("ffprobe") == "custom-ffprobe"


def test_windows_filter_path_uses_forward_slashes_and_two_parse_levels():
    assert filter_path(r"C:\My Files\caption.srt") == r"C\\:/My Files/caption.srt"


def test_native_ffmpeg_filter_and_concat_with_nontrivial_paths(tmp_path):
    # Generated color frames and literal text only, no downloaded media/audio.
    ffmpeg = media_tool("ffmpeg")
    nested = tmp_path / "a [folder] with 'quote', 中文"
    nested.mkdir()
    caption = nested / "text 'cue'.txt"
    caption.write_text("local demo", encoding="utf-8")
    font = (Path(__file__).resolve().parent.parent / "assets/fonts/Anton-Regular.ttf")
    video = nested / "test 'video'.mp4"
    args = [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=25:d=0.2",
            "-vf", f"drawtext=fontfile={filter_path(font)}:textfile={filter_path(caption)}:fontsize=16:fontcolor=white",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)]
    subprocess.run(args, check=True, capture_output=True, timeout=20)
    manifest = nested / "concat.txt"
    manifest.write_text(concat_entry(video) + "\n", encoding="utf-8")
    out = nested / "joined.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "concat", "-safe", "0", "-i", str(manifest),
                    "-c", "copy", str(out)], check=True, capture_output=True, timeout=20)
    assert out.stat().st_size > 0


def test_native_cancellation_stops_spawned_descendant(tmp_path):
    from platform_support import process_group_options, stop_process_tree
    pulse = tmp_path / 'pulse'
    child = (
        'import time; from pathlib import Path\n'
        f'p=Path({str(pulse)!r})\n'
        'for i in range(120):\n    p.write_text(str(i)); time.sleep(.05)\n'
    )
    parent = (
        'import subprocess,sys,time; from pathlib import Path\n'
        f'subprocess.Popen([sys.executable,"-c",{child!r}]); p=Path({str(pulse)!r})\n'
        'while not p.exists(): time.sleep(.02)\n'
        'print("ready",flush=True); time.sleep(30)\n'
    )
    process = subprocess.Popen([sys.executable, '-c', parent], stdout=subprocess.PIPE,
                               text=True, **process_group_options())
    try:
        deadline = time.monotonic() + 10
        while not pulse.exists() and time.monotonic() < deadline:
            time.sleep(.025)
        assert pulse.exists(), 'descendant never started'
        stop_process_tree(process)
        assert process.poll() is not None
        # The descendant has a bounded lifetime even if termination fails;
        # verify it cannot make further progress, not just parent exit.
        time.sleep(.2)
        before = pulse.read_text()
        time.sleep(.35)
        assert pulse.read_text() == before
    finally:
        if process.poll() is None:
            stop_process_tree(process)
        if process.stdout:
            process.stdout.close()
