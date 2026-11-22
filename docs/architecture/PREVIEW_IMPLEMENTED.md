# Preview v1

Preview renders the exact approved source-cut Timeline as a local, playable
MP4 for reviewing cut order, framing, and timing. It is opt-in through
`video_grounded.editor@1.2`. The earlier workflow definitions, creation
defaults, existing Project pins, and approval snapshots are unchanged.

## Compose and use Preview

Register the new workflow in the application's existing `WorkflowCatalog`.
Keep the other pins registered when reopening Projects that use them.
`create_preview_project` creates an `@1.2` Project; `create_editor_project`
and `create_timeline_project` continue to create `@1.0` and `@1.1` Projects.

```python
from preview.service import PreviewService
from preview.workflow import create_preview_project, register_preview_workflow

# runtime is the application's existing WorkflowRuntime.
register_preview_workflow(runtime.workflows)  # Once at composition time.
project = create_preview_project(runtime.projects, "Source cut review", source_asset_id)
project_id = project.project_id
preview = PreviewService(runtime)  # Registers the renderer on this Runtime.
```

Use the existing APIs on that Project to review and approve Understanding
and the Edit Plan, import and select the prepared MP4, and build, select, and
approve the Timeline. Selecting a different Timeline does not update its
approval snapshot: review it and call `TimelineService.approve` for that
exact Active revision before rendering. For setup, see
[Director Control and Edit Plan](DIRECTOR_CONTROL_EDIT_PLAN_IMPLEMENTED.md)
and [Timeline](TIMELINE_IMPLEMENTED.md). As with Timeline,
the caller must ensure the prepared media matches the bytes and presentation
clock used for Understanding. Preview reuses the prepared Artifact bound to
the Timeline, not a newly downloaded or transcoded input.

```python
from runtime import TaskStatus

attempt = preview.render(project_id)
if attempt.status is not TaskStatus.SUCCEEDED:
    raise RuntimeError(f"Preview did not render: {attempt.error}")
preview_id = attempt.output_bindings["preview"]

# The first success can fill an empty Active slot. Later renders are candidates.
# To watch this specific revision, explicitly select it before resolving playback.
preview.set_active(project_id, preview_id)
preview_path = preview.resolve_current(project_id)  # Checksummed local .mp4 Path.
```

Treat the returned path as read-only. It identifies the stored revision, not
a stable alias for whatever is Active later. Call `resolve_current` again
to check eligibility after Project changes.

## Eligibility and saved revisions

`@1.2` appends the `render_preview` Stage in phase `preview` with executor
`video_grounded.editor.render_preview`. The Stage has no separate approval.
Rendering and current playback both require fresh, exactly Active and
Approved outputs from `analyze_source`, `plan_source`, and `build_timeline`.
Clearing any upstream approval blocks both operations even when the Artifact
IDs are unchanged. Project inputs cannot substitute for those stage outputs.

Preview reuses `TimelineService.load_payload` for canonical cut validation
and the prepared-source resolver for the exact media revision and video stream
index. A successful TaskAttempt records the captured inputs and the exact
saved revision ID in `output_bindings["preview"]`. The Project-owned
`preview_video.v1` revision stores the same exact `primary_video` (Asset),
`timeline` (Artifact), and `source_video` (Artifact) input refs.
Its Family inherits the Timeline's `growth` or `info` variant; neither
changes the render profile. The `video/mp4` payload uses checksummed,
per-revision `FILE` storage. Metadata records `render_profile`, `frame_count`,
`frames_per_second`, `width`, and `height`. The payload does not record
dependency paths.

`set_active` validates the saved revision, including its producer, variant,
profile metadata, exact dependencies, and checksum. It can select a valid
historical revision without rendering or approving it, but selection does
not make it current. `resolve_current` rejects a stale Active revision;
restoring the exact source and Timeline context and approvals can restore
playback. If an approval was cleared or replaced, reapprove the restored
Active upstream revision. Upstream changes do not delete historical revisions.

Preflight can reject a blocked render before a TaskAttempt starts. Once
running, a renderer failure or detected context change fails the attempt
without producing a Preview revision or replacing Active. The executor checks
captured refs and upstream approvals before and after the renderer call.
These checks are not a cross-file transaction: a late Project change can
leave the saved or initially selected Preview stale. Runtime persists the
original captured refs rather than substituting the new inputs, and playback
rechecks current eligibility before returning a path.

## Fixed rendering profile

`source_preview.v1` is one silent H.264/yuv420p video stream at 640×360,
square pixels, and 25 FPS. The renderer reads the exact recorded source
stream from the local prepared MP4. In stored Timeline order it trims each
clip to its half-open source timestamp range before resampling. It fits
the source display aspect into the canvas with black padding. Resampling
can drop or repeat in-range frames, but a clip that cannot supply its exact
frame budget fails without filler. The renderer probes each encoded clip,
concatenates them without re-encoding, and probes the finished MP4 for
profile, exact per-frame cadence, total frame count, and absence of audio.

The limits are 64 clips, 3,000 frames (120 seconds), and 32 MiB of final
output, with a 120-second shared subprocess budget and at most 30 seconds
per invocation. The default renderer uses a temporary workspace and local
file inputs only. It requires FFmpeg with `libx264` and FFprobe. Set
`FFMPEG_BIN` and `FFPROBE_BIN` to override tool discovery; otherwise it
looks beside the running Python executable, then on `PATH`. Timeouts,
reported decode errors, and invalid output fail with sanitized renderer
messages rather than raw subprocess diagnostics.

## Verification and scope

The full regression suite passed **396 tests** in 8.54 seconds with no
skips, with `FFMPEG_BIN` and `FFPROBE_BIN` set to the Conda executables.
A separate end-to-end `@1.2` smoke check imported a
generated local MP4, approved its Timeline, used the default Preview renderer,
and decoded the resolved `.mp4` as eight blue frames followed by eight red.

The focused renderer suite passed **14 tests** using Conda FFmpeg and
FFprobe 4.3.2. A generated red-then-blue MP4 with audio was cut in reverse
source order. The output decoded to exactly three blue frames followed by
four red frames, with one video stream, no audio, and aspect-correct black
padding. A separate cut between source clock ticks verified that trimming
excludes a frame immediately before the approved interval. Workflow and
service tests separately cover old pins, upstream APIs, exact persisted
refs, checksum rejection, historical selection, and changes to context or
approval. Those service tests use an injected renderer.

This is a local Python playback API only. There is no Workspace player,
voice, captions, effects, final export, publishing, or change to the legacy
CLI or renderer. The real-media check uses a generated local fixture, not
live acquisition or a paid provider.
