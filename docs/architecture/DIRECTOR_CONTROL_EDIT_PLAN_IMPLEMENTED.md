# Director Control and Edit Plan v1

`video_grounded.editor@1.0` adds a staged Python workflow from source
transcription and Understanding through Edit Plan review. Existing Projects
reopen with their original `video_grounded.understand@1.0` pin. The staged API
coexists with the legacy one-shot pipeline.

## Compose an editor Project

Register both pins in the same `WorkflowCatalog` when opening a store with
both kinds of Project. The editor uses the existing `transcribe_source` and
`analyze_source` definitions, then adds its own `plan_source` executor and
approval gate.

```python
from pathlib import Path

from artifacts import ArtifactRepository
from planning.control import DirectorControlService
from planning.service import PlanningService
from planning.workflow import create_editor_project, register_editor_workflow
from runtime import RuntimeRepository, WorkflowCatalog, WorkflowRuntime
from understanding import register_understanding_executors, register_understanding_workflow
from workflow import ExecutorRegistry


def compose_editor(storage_root: Path, asset_resolver, transcriber, analyzer):
    artifacts = ArtifactRepository(storage_root / "artifacts")
    catalog = WorkflowCatalog()
    register_understanding_workflow(catalog)
    register_editor_workflow(catalog)
    executors = ExecutorRegistry()
    register_understanding_executors(
        executors,
        asset_resolver=asset_resolver,
        transcriber=transcriber,
        analyzer=analyzer,
        artifacts=artifacts,
    )
    runtime = WorkflowRuntime(
        RuntimeRepository(storage_root / "runtime"), catalog, artifacts, executors
    )
    return runtime, DirectorControlService(runtime.projects), PlanningService(runtime)
```

Supply the source ID to `create_editor_project(runtime.projects, name,
source_asset_id)`. The upstream adapters pass the resolver's result to both
capabilities. The legacy `agents.video_analyst_agent.analyze_video` expects
a downloadable URL. `FasterWhisperSourceTranscriber` needs a media handle
supported by ffprobe and faster-whisper. When resolving to a page URL, supply
a transcriber wrapper that acquires approved media and passes the local
media handle to `FasterWhisperSourceTranscriber`. The live acquisition
composition is caller-supplied and remains unverified.

To run the two stages, call `runtime.execute_stage` with
`transcript_output_adapter` and `analysis_output_adapter` respectively.
Review the result with `UnderstandingService` as needed, then approve the
Active Understanding through `runtime.projects.approve_stage(project_id,
"analyze_source")`. Tests can inject a `PlannerRequest` → `PlannerResult`
callable into `PlanningService(runtime, planner=...)`. Services attached to
the same Runtime share one planner and planner profile across plan operations.

## Save, plan, and review

- `DirectorControlService.save_version` writes a human-authored,
  Project-owned `director_control.v1` revision with empty `input_refs` and
  an optional parent in the same Family. `select` chooses the exact revision
  in `project_inputs["director_control"]`. `select(project_id, None)` clears it.
- `PlanningService.run_fresh_plan` creates an `edit_plan.v1` revision with new
  scene IDs and an empty review overlay. An optional `base_artifact_id` records
  lineage in the same Family. The first successful plan or reuse can fill an
  empty Active slot. Approval is a separate action.
- `load_payload` reads a revision and `draft_from` creates an `EditPlanDraft`.
  Drafts support field edits, clearing overrides, locks, adding and removing
  scenes, restoring baseline scenes, reordering, splitting, and merging.
  Effective scenes apply overrides and then lock snapshots to the baseline
  and human additions, with editorial order applied last. `save_review_version`
  writes a human child with the original baseline and exact input references.
  A historical review save uses the base revision's saved context.
- `regenerate_plan` refreshes every visible baseline scene.
  `regenerate_scenes` refreshes the requested unique IDs of visible baseline
  scenes. Both require the base's exact context to be current. They preserve
  scene IDs, order, untouched scenes, and the full review overlay. Regeneration
  records a Runtime execute attempt and saves a complete child revision with
  the mode, base ID, and selected scene IDs in its provenance.
- `set_active_plan` validates the saved revision and context before selecting
  it. `approve_plan` requires the exact Active plan to be fresh and the exact
  Active Understanding to be fresh and approved. Review saves, regeneration,
  and later Fresh Plans produce candidates while existing Active and Approved
  pointers stay in place.
- `reuse_plan` checks a live revision in the same Project for exact current
  inputs and a compatible `planner_profile`. Runtime records a reuse attempt
  that points to the existing revision. Approval remains tied to its existing
  Stage snapshot.

## Exact input and payload rules

Each plan stores three direct `input_refs`. They are the `primary_video`
Asset, the Active `video_understanding.v1` Artifact in the `understanding`
slot, and the selected `director_control.v1` Artifact. Understanding must
come from `analyze_source`. The planning API rejects a Project input that
would shadow it. The bound Understanding and its exact Transcript both
belong to the source Asset. The plan belongs to the Project and its Family
variant is the bound control's `format_preset`. Freshness follows revision
identity and can return when the original input selections are restored.

Both payloads use strict, canonical UTF-8 JSON. The plan persists its AI
baseline and human overlay. Validation checks both baseline and effective
scenes against effective Understanding segment IDs and the Director Control
media policy. Editorial duration is derived from scene targets. Free-text
intent and the requested duration guide the planner and remain review items.

The Planner uses the `grounded_edit_plan.v1` prompt with the bound control and
effective Understanding. Revision metadata records the successful transport's
provider, the model reported by the completion, the prompt version, and the
planner profile. Invalid output, provider failure, or a detected input
change during generation produces a sanitized failed attempt without a plan
output.

## Verification and scope

The full regression run (`python -m pytest -q`) passed 264 tests in 3.87s.
Focused acceptance checks cover schemas, review projection, pinned workflow
reopen, reversible freshness, generation and its input-change checks,
regeneration, approval, and reuse. The tests use temporary storage and
injected capabilities or mocked provider calls.

Live media and paid-provider smoke tests remain deferred. Timeline work begins
with an exact, fresh, approved `edit_plan.v1` revision. Its schema, media
resolution, frame placement, preview, rendering, and Project Workspace UI are
outside this implementation.

See the [implementation guide](DIRECTOR_CONTROL_EDIT_PLAN_IMPLEMENTATION_GUIDE_V1.md)
and [Understanding implementation notes](VIDEO_UNDERSTANDING_IMPLEMENTED.md).
