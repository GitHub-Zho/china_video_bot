# Project Workspace v1

Status: Proposed for design review. Starting point: `9cb2f59`.

## Goal

Give a creator one local browser window to create or reopen a project, run
each available editing stage, review specific revisions, and play the
current Preview. The first release makes the existing staged video-grounded
workflow usable without writing Python. It keeps the legacy launcher entry
point available. QA, final export, publication, and free-form Timeline
editing are future work.

## Interface direction

Choose the **review-first workspace** for v1. Keep a compact stage rail on
the left, reviewed content in the center, and revision details with explicit
actions on the right. Use a matte charcoal editing surface, high-contrast
text, and a restrained amber accent for the next eligible action. Text
labels identify ready, running, stale, failed, and approved states. Keep
technical IDs and diagnostic details in a collapsible area. Stack the rail,
content, and revision actions on narrow windows. Always keep keyboard
focus visible and use text as well as color for status.

The independent media monitor draws on
[Kdenlive's Project Monitor](https://docs.kdenlive.org/en/user_interface/monitors/project_monitor.html).
Stage navigation and explicit review actions draw on
[GitHub's review flow](https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/reviewing-proposed-changes-in-a-pull-request).

A second direction is a monitor-first editing bay with the player always
visible and a cut strip underneath. This helps when refining an existing
edit. Review-first makes it easier to see what blocks the very first render,
and fits the current read-only Timeline.

## Project flow

| Step | What the user sees and does |
| --- | --- |
| Project | Select or reopen a project, or create a guided demo using explicitly labeled synthetic sample data. |
| Source | Inspect the source and select the exact prepared MP4 revision. See import limits and validation errors near the field. |
| Transcript and Understanding | Read timestamped transcript spans, review the summary and semantic segments, run an available analysis stage, save supported edits, select a revision, and approve Understanding. |
| Director Control | Edit creative intent, duration, format, and language. Open advanced schema fields in a details section. Save a version, then explicitly select it. |
| Edit Plan | Inspect ordered scenes and source evidence. Edit supported fields, save a candidate, select it, and approve the exact selected Plan. |
| Timeline | Build a candidate and inspect ordered cuts, source ranges, and output duration. Select and approve separately. |
| Preview | Render, select a saved preview, and play the current eligible MP4. Show the reason if any input is stale or approval is missing. |

The stage rail stays navigable even when a step is blocked. Each panel
shows the next useful action and any blocking input or approval. Stage
actions run explicitly. Opening a project never calls a model.
Label this Preview as a silent source cut. If an approved Plan contains
stock or generated scenes, explain the Timeline restriction at build time.

### Revision and task behavior

- Selecting a revision for inspection only changes the screen. **Set Active**
  changes the Project selection. **Approve** targets that exact Active
  revision and requires freshness. **Save Version** writes a candidate.
  The first successful stage attempt may fill an empty Active slot through
  Runtime; later runs create candidates, including for Preview.
- Use stable IDs for operations. The server rechecks Project, stage,
  Artifact ownership, liveness, and approval at each write. Never infer
  identity from the latest revision, a row number, or displayed text.
  For Asset-owned Transcript and Understanding, verify the Family owner
  and payload schema against the project's exact source before selecting.
  Use the same Project-lock pattern as Plan and Timeline to approve only
  the exact fresh Active Understanding.
- Show activity and the most recent attempt outcome from Runtime. Disable
  duplicate UI runs in flight and use the existing Runtime task exclusion.
  Refresh on completion and offer an explicit rerun for recoverable failure.
  Refresh and switching projects are read-only. Use Runtime recovery
  only during controlled startup when this process owns the store and
  can establish that a previous execution is no longer running.
- Clear the displayed player on a selection change or loss of eligibility
  and resolve current playback again on refresh. The user may already have
  received bytes from a previous valid request. The UI does not promise to
  recall those bytes after an approval is revoked.

## Architecture and source scope

Use a separate local Gradio entry point, such as
`python -m workspace.app`, with the repository's existing Gradio
dependency. Keep the GUI as a thin caller of a Workspace application
facade. The facade composes existing Asset, Artifact, Runtime, workflow and
stage services. It returns view data and routes explicit commands to those
services. UI handlers never call FFmpeg, downloaders or AI providers
directly. Register all existing workflow pins for reopen. Create new staged
projects on the existing `video_grounded.editor@1.2` pin.

Keep the first usable browser flow narrow.

1. Create a labeled sample project through the normal Runtime APIs. Use a
   tiny generated MP4 and explicit injected demo transcription, analysis
   and planning. The user can review and approve each step. The Timeline
   and Preview use the production services and real local FFmpeg. Persist
   the demo project so it can be closed and reopened. Keep demo Projects in
   a separate persistent store and construct a separate Runtime for that
   store. A user-facing workspace selector or labeled project group makes
   the distinction visible. A stable reserved sample Asset ID can bind
   the bundled or generated fixture in the demo resolver; existing
   Source Asset records keep their current remote-only schema.
2. Open an existing real staged project from the configured storage root.
   Show actual revisions and use the existing review, build and Preview
   APIs. Accept a prepared local MP4 for the same registered source; the
   user must confirm its bytes and clock match the media analyzed. Expose
   analysis runs only when a real source resolver and the relevant provider
   are configured. Gate real Plan generation independently on its own
   provider configuration. Keep a visible unavailable status for each
   missing capability and check that condition on the server. Mount
   only Projects the configured repositories can reopen. The Understanding
   pin exposes Understanding stages, editor `@1.0` adds Director and Plan,
   `@1.1` adds Timeline, and `@1.2` adds Preview. Use the configured
   repository locations directly. Legacy launcher output folders do not
   contain staged Project records.
3. Add real source acquisition in a separate increment within the Workspace
   phase. Use one verified media handle for ASR, visual analysis and
   preparation. Start with a bounded local file, an explicit local-source
   identity contract, and a visual-analysis adapter that uses the verified
   local media. The legacy analyzer downloads by URL and caches by URL,
   so a separate local adapter must key its cache to the verified media
   identity. Design remote Bilibili acquisition separately. Browser cookies
   require separate authorization if ever needed. Synthetic results stay in
   the isolated demo store.

Use loopback binding and disable Gradio sharing. Use one explicitly
configured data root with isolated demo storage, and a dedicated temporary
UI media directory.
Mount the local UI alongside a narrow media route. Use a player URL that
identifies the configured store, Project and expected preview revision.
On each GET or byte-range request, verify it still identifies the Active
Preview and call `PreviewService.resolve_current` before serving the
checksummed MP4. Disable HTTP caching for the route and return no file
for ineligible or mismatched IDs. Never accept a file path from the client
or place Preview artifacts in Gradio's static cache. Never allowlist the
whole store, credentials, source directory, or working tree. See
[Gradio file access](https://gradio.app/guides/file-access).

## Coding and acceptance

1. **Facade and composition.** List, create, reopen, view stage state, and
   enumerate safe revision candidates. Verify with temporary stores and
   injected capabilities that inspection and explicit selection are distinct,
   upstream mutations block already stale playback, and opening a project
   makes no provider calls.
2. **Workspace UI.** Implement stage panels, version inspection, supported
   form edits, selection, approval, and the Preview player. Keep text and
   actions legible at desktop and narrow widths. Verify persistent reopen and
   clear errors when an action is blocked.
3. **Demo and real media path.** Run a browser acceptance check from
   new labeled demo to a real local MP4, reload the project, and verify that
   changing the selected Plan or media clears the current player. Then
   implement the bounded real-source composition from the accepted
   acquisition contract. Keep automated tests provider-free and record a
   separate live check only if the required source and providers are available.

Use the existing legacy test suite once after the UI integration. Keep
exports and publishing actions outside this Workspace release.
