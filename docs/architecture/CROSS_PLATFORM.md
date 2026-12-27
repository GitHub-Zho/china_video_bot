# Native cross-platform boundary

## Decision

Windows and macOS use the same `Mode → Workflow → Phase → Stage DAG → Executor / Strategy → Capability` design, existing project pins, Artifact Family/Revision schema, approval history, and preview workflow. The existing Linux server cron scripts remain server-only. There is no WSL or virtual-machine prerequisite for local development. The goal is not separate operating-system forks.

## Concrete incompatibilities found in the original source

| Prior behavior | Native adaptation |
|---|---|
| Importing `fcntl` in Artifact, Runtime and Source Asset repositories fails on Windows at import time. | `exclusive_file_lock`: POSIX `flock` or Windows `msvcrt` byte-range locking. Persistent lock file, serialized cross-process writes. |
| Directory `os.open`/`fsync` not portable; temporary files followed by `os.replace`. | File contents still flushed and fsynced; POSIX replace/directory sync retained, Windows same-directory `MoveFileExW` with replace/write-through. Windows does not claim POSIX-equivalent directory deletion/power-loss guarantees. |
| Path objects formatted with `str` use Windows separators. | Native relative `Path` inputs normalize to POSIX form; serialized strings remain strictly validated (no drive, backslash or traversal). |
| Launcher uses POSIX session + process-group signals. | Shared process-group adapter: POSIX signals, native Windows `CREATE_NEW_PROCESS_GROUP` and `taskkill /PID /T /F` scoped to the owned child. A tree termination failure is surfaced. Logs use explicit UTF-8. |
| FFmpeg discovery assumed POSIX adjacent executables and was duplicated. | Native tool resolution checks explicit env overrides, Python/Conda paths including `.exe`, then PATH; shared by legacy, Workspace demo, Preview and source probe. |
| FFmpeg filter argument paths and concat list used partial shell-like escaping; fallback fonts lacked Windows. | Separate filter parser and concat escaping; Windows path normalization and native system font fallback, while retaining bundled font and existing style. |
| Finder `.command`/venv instructions only. | `scripts/start_local.ps1` and direct Windows Python commands; native Mac Workspace launcher and shared read-only preflight. |

## Native acceptance (no credentials or external media)

1. Install project Python packages in a fresh local virtual environment, and native FFmpeg/FFprobe if unavailable. `python scripts/check_environment.py --mode workspace` and `--mode legacy` validate prerequisites but not correctness. No admin setting change or Linux environment is required.
2. Run `python -m pytest -q` (install `pytest` if absent). Tests include two-process lock contention, durable replacement, portable paths, real FFmpeg filters/concat and the existing artifact/runtime/workspace stage and preview tests. On Windows, a symlink-specific test may skip only when the OS explicitly denies symlink creation privileges. Do not enable Developer Mode just for tests.
3. Launch `python -m workspace.app` with a separate test data root; create the labeled local demo, proceed through stage approval, render a silent Preview, reopen the same project, and verify exact frame boundaries and revision gating. Original project store must not be modified. The demo uses synthetic planning/transcription, not external provider calls.
4. Verify legacy launcher cancellation/reaping and actual local output; validate live external providers separately with authorized inputs only, using `--dry-run` and never logging secrets. Verify both OSes at the actual commit before declaring production ready; Linux verification alone is not Windows or Mac acceptance.

The repository's `PROJECT_REVIEW.md` records observed outcomes. Native Windows does not yet imply GPU acceleration; support for specific CUDA/ONNX/FFmpeg hardware capabilities should be detected and evaluated independently, with CPU as the portable baseline.
