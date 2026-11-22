# Timeline v1 design

Status: Proposed for review. Baseline: `49d3f88` on the local architecture
branch. The first implementation starts after design approval.

## Outcome and scope

Turn a fresh, approved Edit Plan into a deterministic list of actual source
cuts. The Timeline says which exact media revision to open, which source time
ranges to read, and where each range lands in output frames. It can be inspected,
saved and approved independently of the Plan.

The proposed first slice compiles a single source video track with hard cuts.
Narration, text, and supplemental media intent remain available in the bound
Edit Plan. A Timeline produced here is a visual source cut. Measured narration,
captions, stock and generated media resolution, transitions, crop, soundtrack,
rendering, and publishing are separate work.

## Approaches considered

- **Source cuts first.** Verify exact media identity, frame placement, and
  approval with one local file. This supports review of the visual cut and
  establishes the interface for a later preview.
- **Narration-synced first.** Resolve and persist voice media and measured
  timings before shaping each clip. This would immediately support a fuller
  edit, but it needs new media outputs and policies for duration mismatches.

The proposal is source cuts first. Legacy Mode 2 already synthesizes voice,
matches clips, and assembles video. Keep that pipeline in service while the
staged implementation builds separately testable contracts.

## Workflow and exact inputs

Publish a new Workflow definition, `video_grounded.editor@1.1`, alongside
`video_grounded.editor@1.0` and `video_grounded.understand@1.0`. Copy the
editor's existing stages and add `build_timeline` in phase `timeline`.
Keep the existing definitions, pins, and logical executor IDs. T3 must
provide explicit creation of a Project pinned to `@1.1` and support the
full path from Director Control save and selection through Plan approval on
both editor pins. Preserve the existing `@1.0` creation default. Use one
explicit supported-editor-pin check wherever planning currently checks
`@1.0` alone. Existing Project records and approval snapshots stay with
their original Projects.

| Binding | Source |
| --- | --- |
| `primary_video` | Runtime's single Project source Asset role |
| `understanding` | Active `video_understanding` output of `analyze_source` |
| `plan` | Active `edit_plan` output of `plan_source` |
| `source_video` | Selected `prepared_source_video` Project input |

Declare the three Artifact slots with cardinality one. Direct dependencies
are `analyze_source` and `plan_source`, requiring both to be fresh and exactly
approved. Declare one output slot, `timeline: timeline / one`, and require
approval for the Timeline stage. Reject Project inputs that try to replace
stage-produced `understanding` or `plan`. Check plan ownership, variant,
content schema and exact source and Understanding dependencies through
the planning boundary.
Use the plan's effective scenes and the bound Understanding's effective
segments. The Timeline application exposes the source cut compiler as its
only save path. Its logical executor ID is `video_grounded.editor.build_timeline`.

The Timeline Family is Project-owned, type `timeline`, variant inherited
from the valid Plan Family (`growth` or `info`). The four inputs above are
stored as exact `input_refs`. Runtime continues to own staleness and
approval. The app checks dependencies at compile and approve time. Results
against replaced inputs retain their original dependencies and cannot
appear fresh against replacement input IDs. Revoking upstream approval
leaves saved Timeline approval snapshots intact and blocks building,
approving, and later rendering that Timeline until the relevant upstream
revisions are approved again. The future Preview gate must check upstream
approvals as well as the Timeline's freshness and exact approval.

## Prepared source media

Use an exact, live Asset-owned `prepared_source_video` revision (null
Family variant, schema `prepared_source_video.v1`) with video content
stored once through Artifact storage. Its one input is the same
`primary_video` Asset. The project explicitly selects a revision in
`project_inputs["source_video"]`. Save and Select are separate.

A small local preparation/import operation takes explicitly supplied MP4
bytes, checks a configured size bound before copying, and probes for a usable
video stream and duration. The initial default bound is 64 MiB because the
current Artifact API saves in-memory bytes. The importer accepts exactly one
usable video stream, excluding attached pictures, with a zero-based
presentation clock. It reads stream fields using the
[FFprobe JSON writer](https://ffmpeg.org/ffprobe.html#json), rejects missing
start or duration, and rounds durations down to whole microseconds. Revision
metadata records video stream `duration_us` and `container_duration_us`
(positive integers) and `video_stream_index` (nonnegative integer). The
compiler reads verified metadata and checks that media content resolves
through the public Artifact API. Content has the existing Artifact checksum. No local path,
download URL, cookie, or credential is stored in the Timeline.

For this slice the caller asserts that the prepared file is the same source
and time base used for Understanding. Compare the container duration with
the Understanding duration because the existing Understanding probe reads
container duration. Reject a difference greater than one output frame.
Bound every cut by both its segment and the selected video stream duration.
This keeps a trailing audio stream from being mistaken for available video.
Historic Understanding revisions identify a source
Asset and Transcript revision. They do not prove which media bytes were
analyzed. A later acquisition stage can provide that provenance end to end.

## Payload and compilation

The `timeline.v1` JSON envelope carries `schema_version`,
`frames_per_second`, and a `clips` array. V1 has one video track and a fixed
25 frames per second, matching the current renderer default. Each clip
stores `scene_id`, `source_segment_id`, `start_frame`, `frame_count`,
`source_in_us`, and `source_out_us`. Array order defines playback. The
asset bytes come from the exact `source_video` input. Image size and
encoding are later render configuration.

- Output and source ranges are half-open. Output starts at frame zero,
  contains no gaps or overlaps, and has a positive frame count for each
  clip. Source time refers to the selected stream's zero-based presentation
  clock in integer microseconds. Output frame position is exact even when
  input frame times vary. Later rendering must distinguish timestamp-based
  source trims from output frame counts. See the
  [FFmpeg trim filter](https://ffmpeg.org/ffmpeg-filters.html#trim).
- Convert the decimal representation of each effective scene's editorial
  target to a cumulative boundary at 25 FPS, rounding half up. The
  difference between adjacent boundaries is that scene's frame budget.
  Reject a scene that rounds to zero frames. Do not use editorial timing as
  a measured voice duration.
- For each effective scene, visit its source segment references in declared
  order. Within each referenced segment, intersect with the physical video
  range and round source bounds inward to whole microseconds. Take as many
  complete 40,000-microsecond frame intervals as still fit in the scene,
  starting at the available range's beginning. Emit a clip only if it can
  supply at least one interval. Preserve effective scene order and exact
  segment provenance. Different scenes may reuse source ranges.
- Fail for unsupported `stock` or `generated` scenes, unresolved segment
  IDs, insufficient in-range material, or invalid media metadata. Do not
  truncate scenes, stretch clips, add fallback footage, or silently drop
  an effective scene. Diagnostics identify the affected scene.
- Validate exact fields, canonical IDs, types and bounds before persisting.
  On application selection and approval, require the expected producer
  and compare the payload with the canonical compiler result for its
  recorded Plan, Understanding, and media context. Generic repository
  APIs keep their existing contracts. Produce compact, sorted-key UTF-8 JSON
  with stable array order. No filenames, paths, arbitrary execution settings,
  or duplicated status fields are required.

One successful first build may populate an empty Active binding. Rebuilds
save candidates without replacing Active or Approved. Selection and
approval are explicit. The first slice treats Timeline as compiler output
and supports inspection and review. Timing changes start from a new Plan
revision. Direct Timeline edits and formal Timeline reuse can follow once
their behavior is designed.

## Implementation checkpoints

1. **T1 — Typed payload and compiler.** Verify deterministic output bytes,
   one/multiple ranges, cumulative rounding, boundary failures, ordered
   scenes and unsupported media with small in-memory fixtures.
2. **T2 — Prepared media input.** Verify ownership and exact Artifact
   selection with injected probe results. Check one generated local test
   file with the available FFprobe executable. Use a private temporary
   directory.
3. **T3 — Pinned workflow and executor.** Verify existing pins reopen
   unchanged. Run from approved Understanding and Plan to first Timeline
   with the public Runtime and Artifact repositories. Verify incorrect or
   changed inputs cannot publish a false-fresh output. Check that compile
   failure leaves selections unchanged and that changing the selected media
   revision makes the output stale until the original revision is restored.
4. **T4 — Timeline review and handoff.** Verify candidate rebuilds and exact
   Active approval. Run the full existing suite once and record the
   accepted boundary for a later Preview. Preview will open the exact
   approved Timeline and its prepared media by Artifact ID.

Keep provider calls out of automated verification. No live Bilibili,
paid AI, or publishing step is required for this first implementation.
