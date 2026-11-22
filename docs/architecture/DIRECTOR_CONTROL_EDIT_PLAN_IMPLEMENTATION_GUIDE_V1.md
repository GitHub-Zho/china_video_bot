# Director Control and Edit Plan v1 Implementation Guide

Status: Proposed. Review and approve the design before implementation.

Baseline: `525ab48a33c95c46f7aba6ead5aa0d55c1a60fca`.
See the [design](../superpowers/specs/2026-10-03-director-control-edit-plan-v1-design.md)
for scope and rationale.

## 1. Required reading and existing contracts

Read `AGENTS.md`, the architecture handoff, Artifact Schema V1, Runtime
and Understanding guides, and all three implementation-status notes.
Inspect `runtime/bindings.py`, `runtime/views.py`, `runtime/execution.py`,
`runtime/services.py`, `artifacts/repository.py`, `understanding/`, the
Director, and the legacy CLI/orchestrator call sites before implementing.

- Preserve the layering from Mode through Workflow, Phase, Stage, Executor
  and Capability. Register definitions by exact ID and version.
- Use public Artifact and Runtime interfaces. Save immutable revisions with
  exact input references. Preferred belongs to the Family, Active to the
  Project, and Approved to the StageRun.
- Preserve existing workflow pins, legacy CLI and launcher defaults,
  generated outputs, and learning logs. Keep credentials local and ignored.
  Automated verification uses injected capabilities and temporary storage.

## 2. Proposed Director Control payload

Artifact type `director_control`, schema `director_control.v1`, owner
`project/<project_id>`, variant null. Human-produced revisions have empty
`input_refs`; their optional parent is a live revision in the same Family.
The service validates the owning editor Project and its lifecycle before
save or selection. Family Preferred has no effect on planning selection.

Every field is required in persisted JSON. Nullable fields use explicit
null. A draft may initialize the optional values as shown here.

```json
{
  "schema_version": "director_control.v1",
  "creative_goal": "Explain how the technique works.",
  "topic_focus": null,
  "audience": null,
  "format_preset": "info",
  "target_duration_sec": 30,
  "narration_language": "en",
  "tone_keywords": [],
  "pacing": null,
  "hook_direction": null,
  "key_message": null,
  "cta_direction": null,
  "must_include": [],
  "prefer_include": [],
  "avoid": [],
  "media_policy": "source_only",
  "notes": null
}
```

- `creative_goal` is nonempty text. `topic_focus`, `audience`,
  `hook_direction`, `key_message`, `cta_direction` and `notes` are
  nullable nonempty text. They express preferences and constraints.
- `format_preset` is `growth` or `info`. `target_duration_sec` is a
  positive finite number. `narration_language` is a nonempty
  BCP-47-style tag using the same syntax as the transcript codec.
- `pacing` is null, `slow`, `steady`, or `fast`. The four text arrays
  contain trimmed nonempty unique strings in author order. Reject an exact
  normalized item appearing in both `must_include` and `avoid`. Free-text
  intent is passed to the Planner for review, with no claim of automated
  enforcement of natural-language constraints.
- `media_policy` is `source_only` or `source_with_supplement`. It constrains
  the plan's allowed media strategy. It authorizes no external acquisition.
- Save creates a new version. Select validates schema, Family, owner,
  variant and lifecycle and delegates to `ProjectService.set_project_input`.
  Setting or clearing the selected input does not alter saved plans.

## 3. Proposed Edit Plan payload

Artifact type `edit_plan`, schema `edit_plan.v1`, owner
`project/<project_id>`, variant from Director Control. Content has exactly
`schema_version`, `ai_baseline` and `human_review`. The baseline has one
required field, `scenes`, a nonempty array in editorial order.

Each scene has exactly these fields:

| Field | Required value |
| --- | --- |
| `scene_id` | Opaque `scene_<UUIDv4>`, unique across baseline and additions |
| `role` | `hook`, `body`, `close`, or `cta` |
| `narration` | Trimmed nonempty text or null for an intentionally silent scene |
| `target_duration_sec` | Positive finite editorial duration |
| `source_segment_ids` | Ordered unique IDs from effective segments of the bound Understanding |
| `visual_intent` | Trimmed nonempty description |
| `media_strategy` | `source`, `stock`, or `generated` |
| `emotion` | Trimmed nonempty text or null |
| `pacing` | `slow`, `steady`, `fast`, or null |
| `overlay_text` | Trimmed nonempty text or null |
| `stock_query` | Trimmed nonempty text for stock scenes, otherwise null |
| `generation_prompt` | Trimmed nonempty text for generated scenes, otherwise null |

Source scenes require at least one segment reference. Supplementary scenes
may cite source evidence and require the supplemental media policy. At
least one scene uses source footage in both baseline and effective plans.
The same source segment may appear in separate scenes. Scene order is
editorial and can differ from source chronology. The sum of effective
scene durations is derived. The Planner aims for the exact Director
Control target, while review can inspect and adjust the total. It does
not represent measured narration or render timing.

Both codecs use deterministic compact UTF-8 JSON with sorted object keys,
stable array order and non-finite values rejected. Validate required and
unknown keys, types (including boolean versus number), identifiers and
whitespace. Validate plan grounding and policy separately against the
same exact revisions on generation, save, selection, approval and reuse.
The plan does not duplicate transcript text, project state, source paths,
publishing metadata, or the underlying Understanding payload. Provider and
prompt-version provenance belong in revision metadata.

## 4. Review and regeneration

`human_review` has exactly these fields. The empty overlay uses empty
arrays/maps and a null `scene_order`.

| Field | Representation |
| --- | --- |
| `removed_scene_ids` | Unique baseline IDs suppressed in the effective plan |
| `added_scenes` | Complete human-authored scenes in addition order |
| `scene_overrides` | Scene ID to sparse map of reviewed field values |
| `scene_locks` | Scene ID to sparse map of confirmed field value snapshots |
| `scene_order` | Null or complete permutation of effective scene IDs |

Editable and lockable fields are the scene fields except `scene_id`.
Derive retained baseline scenes followed by additions, apply overrides
then lock snapshots, and apply `scene_order` if present. Reject dangling
references, duplicate IDs and conflicting override/lock values. A human
edit to a locked field updates both values. A removed baseline scene can
retain overlay entries for a future restore. Deleting a human addition
removes its overlay entries. Validate the resulting plan as a whole.
Persist only the AI baseline and overlay.

Expose typed edit, clear override, lock, unlock, add, remove, restore,
reorder, split and merge operations. Split replaces one effective scene
with two new human scenes in position. Merge replaces consecutive effective
scenes with one new human scene in position. Require explicit complete
replacement content and new IDs. Suppress prior baseline scenes and keep
their history. Any structural operation updates a custom order to cover
exactly the effective IDs. Working drafts may hold intermediate edits;
Save Version validates the complete result.

- **Human save** writes a HUMAN child revision in the same Family, retaining
  the exact input refs and original AI baseline. It leaves both pointers
  alone. A historical review save can retain its historical context.
- **Normal regeneration** refreshes the AI fields of every visible
  baseline scene by ID. **Partial regeneration** refreshes only specified
  visible baseline IDs. Reject empty, duplicate, missing, removed or
  human-added IDs in a partial request. Require the base and current
  contexts to match exactly. Keep baseline IDs, order, untouched scenes,
  and all overlay values. Validate the resulting baseline and effective
  plan and save a full child revision.
- **Fresh Plan** generates new scene IDs with an empty overlay against the
  current inputs. A lineage parent is optional and must be in the same
  Family. Later generation and regeneration leave Active and Approved
  unchanged. The first successful execution or reuse may fill an empty
  Active slot through Runtime and always awaits separate approval.
- Record regeneration mode, base revision and selected IDs as durable
  provenance using existing revision metadata and lineage. Record execute
  attempts in Runtime. Keep the actual Artifact dependencies equal to the
  Workflow-bound inputs. Regeneration takes an explicit base, and a retry
  of a regeneration operation should resubmit that same base and selection.

## 5. Proposed Workflow and execution

Register `video_grounded.editor@1.0` alongside Understand. Use the same
transcription and analysis stage definitions, copied from the public
Understand definition. Declare exactly one Project source role,
`primary_video`. The editor's `plan_source` uses:

| Property | Value |
| --- | --- |
| Phase | `plan` |
| Executor | `video_grounded.editor.plan_source` |
| Dependency | `analyze_source` |
| Input | `understanding: video_understanding / one` |
| Input | `director_control: director_control / one` |
| Output | `plan: edit_plan / one` |
| Approval | Required |
| UI component identifier | `edit_plan_editor` |

Leave the existing Understand gate and its executor identifier untouched.
An editor Project selects Director Control through Project inputs and
Understanding through the upstream stage Active output. The application
service rejects an `understanding` Project input that could shadow that
output. Use `StageStateResolver` to require fresh upstream Understanding
and exact approval, then validate the bound Artifact schemas, ownership
and scope. Resolve the source from `primary_video`. Compare the checked
IDs to the execution context before calling the capability. The saved
plan's exact input refs are `primary_video` (Asset), `understanding`
(Artifact), and `director_control` (Artifact).

Construct the staged prompt from the effective Understanding (including
stable segment IDs) and the bound control, using a versioned template.
Reuse the legacy Director's provider interface where practical. Avoid
`create_brief()` as the formal execution entry point because it may switch
format, populate unrelated defaults, and return a generic brief on failure.
Do not use mutable legacy analytics or learning logs as hidden planning
inputs. Pass injected capabilities only the validated bound inputs for
initial/fresh generation and the explicitly selected base/scene IDs for
regeneration. Provider/model, template version and declared planner
profile are execution provenance. No planning cache is needed for V1.

The adapter validates its full result before returning one
`ArtifactOutputSpec`. Failures produce a failed attempt with a sanitized
error, no formal output and no pointer change. Use existing Runtime retry
and open/recovery semantics. A successful attempt is associated with the
exact inputs it consumed. An input change during a run must not label an
old-context result as fresh. Check this boundary with an injected executor
before considering any Runtime change.

Use the planning service for user-facing Save, Select, Approve and Reuse.
Selection validates plan ownership, Family variant and the plan's saved
context. Approval additionally requires a currently fresh plan, a
currently fresh and exactly approved Understanding, and the exact Active
plan. Reuse delegates to Runtime after checking the live revision, Project,
variant, schema, compatible planner profile and all exact input refs. Reuse
does not create a new revision or copy approval. Neither Family Preferred
nor newest revision is a substitute for these checks.

## 6. Implementation units and verification

After approval, use the following order. Keep model calls injected for
focused tests. Run the full legacy suite once after integration.

| Unit | Files and deliverable | Focused acceptance |
| --- | --- | --- |
| P1 | `planning/control.py`, `tests/test_director_control.py`. Strict control codec and Project-owned save/select service methods. | Unknown fields and non-finite durations fail. Child save keeps the selection. Foreign Project revisions fail. |
| P2 | `planning/models.py`, `tests/test_edit_plan_models.py`. Strict plan codec and standalone context validation. | Round-trip canonical bytes. Reject nonexistent or removed segment IDs and policy violations, including in the effective plan. |
| P3 | `planning/review.py`, `tests/test_edit_plan_review.py`. Derived projection, typed review draft and immutable human save. | Reorder, split and merge preserve baseline history. Locks survive human edits. Save keeps Active and Approved. |
| P4 | `planning/workflow.py`, `planning/service.py`, `tests/test_planning_workflow.py`. Editor pin, catalog registration, Project composition and exact input gate. | Old pins reopen. Missing control and stale or unapproved Understanding block execution. Switching an input back restores plan freshness. |
| P5 | `planning/executors.py`, `planning/capabilities.py`, `tests/test_planning_execution.py`. Grounded planner and Runtime output adapter. | Fake provider sees the exact effective input revisions and format. Invalid output, provider failure and input races leave no false-fresh plan. First success fills Active and awaits approval. |
| P6 | `planning/service.py`, `tests/test_planning_service.py`. Regeneration, selection, approval and exact same-Project reuse. | Normal and partial preserve IDs, order and overlay. Changed context requires fresh generation. Fresh/reuse and review saves preserve existing pointers. Reuse adds an attempt only. |
| P7 | Add `docs/architecture/DIRECTOR_CONTROL_EDIT_PLAN_IMPLEMENTED.md`. Record verification and the Timeline boundary. | Focused acceptance plus one full regression run. Record commits, deviations and any deferred live check. |

Stop after Plan Review. Describe the future Timeline input as an exact
fresh and approved `edit_plan.v1` revision. Timeline schema, concrete
media resolution, frame placement, preview, rendering, and UI remain
separate work. Keep the design record and product implementation in
separate commits.
