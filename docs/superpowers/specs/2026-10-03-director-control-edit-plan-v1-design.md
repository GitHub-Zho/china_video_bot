# Director Control and Edit Plan v1 Design

Status: Proposed for review. Updated 2026-11-21 from the October design
discussion. Implementation requires approval of this design.

## Starting point

Local `main` and the architecture worktree match GitHub `main` at
`525ab48a33c95c46f7aba6ead5aa0d55c1a60fca`. Workflow and Artifact,
Project and Stage Runtime, and Understanding U1–U9 are implemented.
The current `video_grounded.understand@1.0` definition declares
`plan_source` to exercise the approval gate. It has no production plan
executor or formal planning payloads. Its `primary_video` binding spelling
is authoritative for this slice. Older handoff references to implementing
Runtime or Understanding next describe the state before those releases.

## Scope and approach

The editor needs to turn reviewed source facts and a person's creative
intent into an editable, source-grounded plan. Director Control records
intent. Edit Plan records editorial decisions, their semantic source
references, and what the editor intends to show or say.

The proposed approach is a new pinned `video_grounded.editor@1.0` workflow.
It includes the existing transcription and analysis stages, followed by a
real planning stage. This retains one Project and one dependency chain.
Versioning the Understand workflow would put editor behavior under the
Understand name. A separate planning Project would require a new bridge
for Project-specific approval. Existing Understand projects keep their pin.
Users can reuse compatible Asset-owned transcript and Understanding
revisions in a new editor Project, then approve Understanding there.

## Proposed contracts

- **Director Control** is a human-authored, strict `director_control.v1`
  revision in a Project-owned Family with a null variant. Saving a version
  and selecting it as `project_inputs["director_control"]` are separate.
  It is a Project input, so it has no StageRun approval.
- **Edit Plan** is a strict `edit_plan.v1` revision in a Project-owned
  Family with variant `growth` or `info`, taken from the exact Director
  Control. Each execution produces one plan. Scenes have stable
  `scene_<UUIDv4>` IDs, editorial durations, narration, visual intent, and
  references to semantic segment IDs in the exact effective Understanding.
- **Planning** requires the primary Asset, fresh and exactly approved
  Active Understanding, and the exact selected Director Control. Output
  dependencies record all three. An input switch can make an Active plan
  stale. Switching back can restore freshness without rewriting history.
- **Plan Review** derives the effective plan from an immutable AI baseline
  and a sparse human overlay. Include scene editing, reordering, add/remove,
  split/merge, field locks, and independent Save Version, Set Active, and
  Approve operations. A failed attempt never selects a new output.
- **Regeneration** preserves reviewed topology and locks in normal and
  partial mode. The proposal limits those modes to the base plan's exact
  input context so copied scenes keep valid grounding and provenance.
  A changed input context calls for Fresh Plan, which starts with new
  scene IDs and an empty overlay. Any later generation is a candidate.
  Formal reuse is within the owning Project and records a Runtime attempt.

The legacy Director can share its provider call and general prompting
patterns with a staged adapter. Its `create_brief()` can change the format
and return a fallback. The staged executor needs strict grounded output
with explicit segment IDs and fails the attempt if generation or validation
fails. Keep Mode 1, Mode 2, the launcher, and legacy output behavior intact.

## Boundary with Timeline

A future Timeline stage consumes the exact fresh, approved plan. It will
resolve concrete source ranges, generated and stock media, measured audio
timing, track positions, transitions, and effects. This slice ends at Plan
Review and excludes Timeline, media resolution, preview, rendering, the
Project Workspace UI, and publishing changes.

The [implementation guide](../../architecture/DIRECTOR_CONTROL_EDIT_PLAN_IMPLEMENTATION_GUIDE_V1.md)
defines the proposed schemas, validation, and acceptance tests.
