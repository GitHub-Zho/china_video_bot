"""Small OS boundary for the shared workflow, repositories and media runtime.

Do not import platform-only modules in the workflow/domain layer. All paths in
persisted artifacts remain portable; OS-native operations belong here.
"""
from __future__ import annotations

import errno
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Iterator


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    """Cross-process lock on a persistent lock file; never remove the lock file.

    Windows byte-range locks can extend past EOF, so an existing empty POSIX
    lock file is valid. All writers in an OS take the same lock and release it
    on close, including after a crash. Storage roots must be local filesystems.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def replace_file(source: str | Path, destination: Path) -> None:
    """Same-directory atomic replacement; Windows requests write-through.

    Callers fsync the temporary file before replacing it. POSIX callers also
    fsync the containing directory. Windows does not expose the equivalent
    through Python's directory fd API; MoveFileExW requests write-through.
    """
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        if not move(str(Path(source).absolute()), str(destination.absolute()), 0x1 | 0x8):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.replace(source, destination)


def fsync_directory(directory: Path) -> None:
    """Flush POSIX directory metadata; Windows replacement is write-through.

    A Windows directory fd cannot be fsynced with os.open/os.fsync. Windows
    deletion has no identical durability guarantee; recovery still validates
    durable records. Never make a blanket power-loss guarantee across OSes.
    """
    if os.name != "nt":
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def media_tool(name: str) -> str:
    """Explicit config, interpreter/conda directory, then PATH; no installs."""
    if name not in ("ffmpeg", "ffprobe"):
        raise ValueError("Unsupported media tool")
    override = os.environ.get(f"{name.upper()}_BIN")
    if override:
        return override
    executable = name + (".exe" if os.name == "nt" else "")
    parent = Path(sys.executable).parent
    for candidate in (parent / executable, parent / "Library" / "bin" / executable,
                      parent.parent / "Library" / "bin" / executable):
        if candidate.is_file():
            return str(candidate)
    return shutil.which(executable) or name


def process_group_options() -> dict[str, int | bool]:
    """Use an isolated process group so cancellation cannot target the caller."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def stop_process_tree(process) -> None:
    """Cancel and reap the launched process, including active descendants."""
    if process.poll() is not None:
        process.wait()
        return
    if os.name == "nt":
        # taskkill is a built-in Windows tool, not an additional dependency.
        # Scope it to the child PID (never the caller/other FFmpeg processes).
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        result = subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                                capture_output=True, timeout=10, check=False)
        if result.returncode and process.poll() is None:
            # Reap the root even if Windows denied tree termination; surface
            # failure rather than silently claiming descendants were cleaned.
            process.kill()
            process.wait(timeout=5)
            raise OSError("Windows taskkill could not terminate the process tree")
        process.wait(timeout=10)
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def filter_path(path: str | Path) -> str:
    """Escape a filesystem path for FFmpeg's option and filtergraph parsers.

    Do not apply this to ordinary argv paths. Forward slashes are valid on
    Windows and remove ambiguity between a separator and an escaping token.
    """
    value = str(path)
    if PureWindowsPath(value).drive or os.name == "nt":
        value = value.replace("\\", "/")
    def escape(text: str, chars: str) -> str:
        return "".join("\\" + char if char in chars else char for char in text)
    return escape(escape(value, "\\':"), "\\'[],;")


def concat_entry(path: str | Path) -> str:
    """Generate one FFmpeg concat-demuxer file line, not a shell command."""
    absolute = Path(path).absolute().as_posix()
    if "\n" in absolute or "\r" in absolute:
        raise ValueError("Media paths cannot contain line breaks in concat lists")
    return "file '" + absolute.replace("'", "'\\''") + "'"
