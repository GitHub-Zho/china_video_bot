# Preview v1 design

Baseline: `2b27273`. The source-cut Timeline is already implemented.

## Outcome

Render the exact approved Timeline to one local, playable MP4 for checking
cut order, framing and timing. Use a fixed silent, letterboxed 640×360 H.264
preview at the Timeline's 25 FPS. The scope ends with viewing this revision.
Voice, captions, effects, final export, publishing and a Workspace player
are separate work.

The legacy assembler chooses its own scene timing and music. A small
dedicated renderer can consume the exact cut list and prove each clip's
frame count. Use the dedicated renderer for the staged preview.

## Workflow and eligibility

Add the opt-in `video_grounded.editor@1.2` definition. Copy the `@1.1`
stages and append `render_preview` in phase `preview`, with logical
executor `video_grounded.editor.render_preview`. Its required inputs are
`timeline: timeline` and `source_video: prepared_source_video` (one each).
Runtime also binds the Project's `primary_video` Asset. The stage directly
depends on `analyze_source`, `plan_source` and `build_timeline` so revoking
any upstream approval blocks entry. Output slot `preview` takes one
`preview_video`. Preview has no separate Stage approval.

Add explicit `@1.2` creation/registration. Extend the existing planning,
prepared media and Timeline application pin checks to accept the new pin.
Keep existing workflow definitions, creation defaults, pins and approval
snapshots intact. Check liveness and the exact fresh Active and Approved
revisions at every upstream gate. Reject Project inputs that shadow stage
outputs, and require the selected media to match the exact source revision
recorded by the validated Timeline. Use the Timeline application's canonical
validation and the prepared media resolver. Check the captured refs and all
approval gates before and after the renderer returns. Runtime persists the
original captured inputs. A late selection switch can make an old-context
output stale. It cannot make it claim replacement inputs.

## Rendering contract

- Resolve the exact prepared MP4 and its recorded video stream index. Work
  in a private temporary directory. FFmpeg and FFprobe accept local file inputs
  only. Use `FFMPEG_BIN` and `FFPROBE_BIN` process overrides, the Python-adjacent
  executables when available, then PATH. Use argument lists without a shell.
- In stored Timeline order, timestamp-trim each clip to its half-open source
  interval before resampling. Reset each clip's timestamps, convert to 25 FPS,
  cap to its exact assigned frame count, and fit the source display aspect
  ratio into the square-pixel canvas with black padding. The resampler may
  repeat or drop in-range frames to match the cadence. Fail if it cannot
  supply a clip's full frame budget. Do not add filler or include frames
  outside the approved source interval.
- Probe each encoded clip and prove its frame count, codec, dimensions and
  cadence. Concatenate verified clips in order, preferably without a second
  encode. Probe the finished MP4 for one video stream, zero audio streams,
  square pixels, H.264/yuv420p, 640×360, 25 FPS and the exact sum of the
  requested frames. Read the final bytes only after verification. See the
  [FFmpeg trim and FPS filters](https://ffmpeg.org/ffmpeg-filters.html#trim)
  and [FFprobe documentation](https://ffmpeg.org/ffprobe.html).
- Initial profile bounds are 64 clips, 3,000 frames and 32 MiB of final
  output. Use a bounded subprocess time budget and sanitized errors without
  raw paths in durable task messages. Treat reported decode errors, timeouts,
  empty output, or contract mismatches as failures.

## Saved output and playback

Save binary MP4 in a checksummed `preview_video.v1` Artifact owned by the
Project. Family variant is the Timeline Family's `growth` or `info`; this
variant does not determine the fixed Preview canvas. Store exact
`primary_video`, `timeline`, and `source_video` refs. Metadata contains
`render_profile=source_preview.v1`, `frame_count`, `frames_per_second`,
`width`, and `height`. The binary payload stores no dependency paths.

An initial successful attempt may fill an empty Active preview slot.
Subsequent renders create candidates. Explicit selection validates the
revision's producer, family, variant, profile and exact dependencies.
Provide application playback resolution for the current Active preview
only when it is fresh and all upstream approvals remain valid. Resolve
the checksummed content to a local file for the caller. Upstream changes
preserve historical preview revisions. Failed rendering or validation
creates no preview revision and leaves existing selection undisturbed.

## Acceptance

1. Use a tiny generated MP4 with two distinguishable regions. Render two
   cuts in reversed source order. Verify decoded order and the exact frame
   counts at the boundary, including absence of audio.
2. Exact Timeline and prepared media refs survive persistence. Switching to
   a different selected media or Timeline blocks current playback. Restoring
   the original context restores eligibility when approvals match.
3. Clearing any upstream approval blocks rendering and playback even when
   the Artifact IDs are unchanged. Changes during rendering do not produce
   an output with substitute refs. Render failures leave Active intact.
4. Reopen old pins, run the full Director and Timeline APIs on `@1.2`, and
   run the existing suite with one real local FFmpeg smoke.
