# Timeline v1

Timeline turns a fresh, approved Edit Plan into a deterministic visual cut
of a single prepared source video. It produces a reviewable `timeline.v1`
Artifact, not a rendered video. The legacy one-shot pipeline is unchanged.

## Use an existing editor Runtime

Register `video_grounded.editor@1.1` once in the existing `WorkflowCatalog`.
Keep `video_grounded.understand@1.0` and `video_grounded.editor@1.0` registered
when reopening Projects pinned to those definitions. `create_editor_project`
still creates `@1.0` Projects. Opt into Timeline with `create_timeline_project`;
existing pins and approval snapshots are not migrated. Both editor pins use
the same Director Control and Edit Plan services.

```python
from pathlib import Path

from runtime import TaskStatus
from timeline.prepared import PreparedSourceService
from timeline.service import TimelineService
from timeline.workflow import create_timeline_project, register_timeline_workflow

# `runtime` is the application's existing WorkflowRuntime.
register_timeline_workflow(runtime.workflows)  # once at composition time
project = create_timeline_project(runtime.projects, "Source cut", source_asset_id)
project_id = project.project_id

# Run and approve Understanding and the Edit Plan using the editor APIs first.
# Use the same local MP4 bytes and presentation clock that Understanding used.
sample_mp4 = Path("path/to/local-sample.mp4")
prepared = PreparedSourceService(runtime.projects)
if sample_mp4.stat().st_size > prepared.max_bytes:
    raise ValueError("Local MP4 exceeds the prepared-source size limit")
media = prepared.import_video(source_asset_id, sample_mp4.read_bytes())
prepared.select(project_id, media.artifact_id)

timeline = TimelineService(runtime)
attempt = timeline.build_timeline(project_id)
if attempt.status is not TaskStatus.SUCCEEDED:
    raise RuntimeError(f"Timeline build did not succeed: {attempt.error}")
timeline_id = attempt.output_bindings["timeline"]
payload = timeline.load_payload(project_id, timeline_id)

# Inspect payload.clips before making these explicit review actions.
# timeline.set_active(project_id, timeline_id)
# timeline.approve(project_id, timeline_id)
```

For upstream setup, see [Director Control and Edit Plan](DIRECTOR_CONTROL_EDIT_PLAN_IMPLEMENTED.md).
Supply a local MP4 you have permission to use. Once the approved upstream
revisions exist, preparing, building and reviewing the Timeline need no live
acquisition, AI provider, or publishing credentials.

## Prepare and select source media

`PreparedSourceService.import_video(asset_id, content)` accepts nonempty MP4
bytes up to 64 MiB by default (`max_bytes` is configurable). It probes a local
temporary copy with `probe_prepared_video` and stores the original bytes as a
checksummed Artifact blob; it does not download or transcode them. The probe
uses `FFPROBE_BIN` from the process environment when set, otherwise `ffprobe`
next to the running Python executable when available, then `ffprobe` on `PATH`.
Set the environment variable before importing if a specific binary is needed.

The importer requires exactly one usable video stream, ignoring attached
pictures, with readable packets, a zero-based presentation clock, and positive
duration. It rejects FFprobe read errors even if the probe exits successfully.
`PreparedVideo` records `duration_us`, `container_duration_us`, and
`video_stream_index`. The `prepared_source_video.v1` revision belongs to the
source Asset, has no Family variant, and refers to that exact `primary_video`
Asset. `load_prepared_video(artifacts, asset_id, artifact_id)` validates the
live revision, metadata, and content. `select` separately chooses the exact
revision for one `@1.1` Project; passing `None` clears the selection.

**The caller must verify that the MP4 bytes and source presentation clock
match those used for Understanding.** Historic Understanding does not store
the identity of the analyzed media bytes. Timeline checks that the container
duration agrees with Understanding to within one output frame (40,000 μs).
This check cannot identify another video of the same length, a re-encode,
or a time-shifted copy. Cuts are bounded by video stream duration, not the
container duration, so trailing audio cannot appear as available footage.

## Compile and review the cut

`TimelineService(runtime)` registers the compiler executor on that Runtime.
Its `build_timeline(project_id)` runs the `build_timeline` Stage with executor
`video_grounded.editor.build_timeline`. Success records a TaskAttempt with
one Project-owned `timeline` revision in `output_bindings["timeline"]`; the
revision inherits the Plan's Family variant (`growth` or `info`). Its exact
input references are:

| Input | Binding |
| --- | --- |
| `primary_video` | The Project's single source Asset |
| `understanding` | Active `video_understanding` from `analyze_source` |
| `plan` | Active `edit_plan` from `plan_source` |
| `source_video` | Selected `prepared_source_video` revision |

Understanding and Plan must be fresh and exactly approved. Project inputs
cannot substitute for those stage outputs. Plan validation checks ownership,
type, schema, variant, and its recorded source and Understanding dependencies.

`compile_timeline(plan, understanding, *, duration_us, container_duration_us)`
uses effective scenes and effective Understanding segments. It assigns
contiguous output frames at 25 FPS by rounding cumulative editorial scene
boundaries half up. For each scene it takes whole 40,000 μs intervals in
declared source-segment order, rounding source bounds inward. Source ranges
and output ranges are half-open. Every `TimelineClip` carries `scene_id`,
`source_segment_id`, `start_frame`, `frame_count`, `source_in_us`, and
`source_out_us`. `TimelineV1.to_json_bytes()` serializes stable UTF-8 JSON;
`TimelineV1.from_json_bytes()` validates its schema. No filenames or paths
are saved in the cut.

Compilation fails instead of dropping a scene, stretching footage, or
substituting media. Failure cases include a zero-frame scene, unresolved
segments, insufficient usable video, unsupported stock or generated scenes,
and invalid source metadata. A blocked preflight raises an exception; a
compilation error records a failed attempt with no output. Neither replaces
Active or Approved. The executor checks exact input bindings and upstream
approval before and after compilation; saved references remain tied to the
original inputs.

- The first successful build can fill an empty Active slot. Later builds save
  candidates without changing Active or Approved.
- `load_payload(project_id, artifact_id)` inspects a saved revision.
  `set_active(project_id, artifact_id)` selects it. Both validate the producer
  and check the saved output against the canonical cut for its recorded
  context. A valid historical cut can be selected without making it fresh.
- `approve` requires the exact Active Timeline, fresh against current inputs,
  and fresh, exactly approved Understanding and Plan. Changing the media
  selection can stale an approved Timeline; restoring the exact revision can
  restore freshness. Clearing upstream approval blocks building and approving
  without deleting the saved Timeline approval snapshot.

## Verification and Preview boundary

The full regression suite passed **357 tests** with no skips. The run used
`python -m pytest -q -rs` with `FFMPEG_BIN` and `FFPROBE_BIN` set to the Conda
executables on this host.

The focused real-MP4 check used Conda FFmpeg and FFprobe 4.3.2 on a locally
generated two-frame fixture with an audio tail. It measured **80,000 μs** of
video and **222,000 μs** of container duration, confirming the two durations
are not interchangeable. A separate generated fragmented MP4 test verified
that the probe accepts the intact file and rejects the truncated copy.

A future Preview must verify that the exact Active Timeline is fresh and
approved **and** that its exact upstream Understanding and Plan are still
fresh and approved. It must open the bound prepared media by Artifact ID,
use source timestamps for trimming, and respect the Timeline's output frame
counts. A saved Timeline approval alone is not permission to render.

Narration, captions, supplemental media, transitions, crop, soundtrack,
Preview, rendering, publishing, and Project Workspace UI are out of scope.
To change timing in this slice, revise and approve the Plan, then build a new
Timeline candidate. Direct Timeline edits and formal Timeline reuse are not
implemented.
