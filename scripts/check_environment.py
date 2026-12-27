#!/usr/bin/env python3
"""Read-only native setup diagnosis, no credentials, network or installation."""
from __future__ import annotations

import argparse
import importlib.util
import platform
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from platform_support import media_tool


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("workspace", "legacy"), default="workspace")
    args = parser.parse_args()
    print(f"Platform: {platform.system()} {platform.machine()}, Python {platform.python_version()}")
    failures = []
    if sys.version_info < (3, 10):
        failures.append("Python >=3.10 required; 3.12 recommended for the project environment")
    for module in ("gradio", "fastapi", "uvicorn"):
        if importlib.util.find_spec(module) is None:
            failures.append(f"Python module {module} is missing; use the project's requirements.txt")
    for name in ("ffmpeg", "ffprobe"):
        binary = media_tool(name)
        try:
            version = subprocess.run([binary, "-version"], capture_output=True, text=True,
                                     timeout=10, check=True).stdout.splitlines()[0]
            print(f"{name}: {version}")
        except (OSError, subprocess.SubprocessError, IndexError):
            failures.append(f"{name} unavailable; install a native build or set {name.upper()}_BIN")
            continue
        if name == "ffmpeg":
            try:
                enc = subprocess.run([binary, "-encoders"], capture_output=True, text=True,
                                     timeout=10, check=True).stdout
                filters = subprocess.run([binary, "-filters"], capture_output=True, text=True,
                                         timeout=10, check=True).stdout
                if "libx264" not in enc:
                    failures.append("FFmpeg lacks libx264; use a compatible native build")
                if args.mode == "legacy" and "drawtext" not in filters:
                    failures.append("Legacy rendering needs FFmpeg drawtext support for captions and overlays")
                print("Subtitle filters:", ", ".join(x for x in ("drawtext", "subtitles") if x in filters) or "none")
            except (OSError, subprocess.SubprocessError):
                failures.append("FFmpeg capability probe failed")
    if failures:
        print("Preflight failed:\n - " + "\n - ".join(failures), file=sys.stderr)
        return 1
    print("Local launcher prerequisites available. Runtime behavior still requires an actual demo/preview test.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
