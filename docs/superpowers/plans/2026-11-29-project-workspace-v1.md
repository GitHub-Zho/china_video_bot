# Project Workspace v1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement the work in bounded tasks.

**Goal:** Use the staged editor in a local browser, from review and approval to Preview playback.

**Architecture:** Compose separate demo and real stores behind a Workspace facade. Bind Gradio controls to that facade and serve eligible Preview revisions through a guarded local route.

**Tech stack:** Python, existing Runtime repositories, Gradio, FastAPI, FFmpeg, pytest.

**Spec:** [Workspace design](../specs/2026-11-29-project-workspace-v1-design.md).

## Constraints and review focus

- Keep the legacy launcher and all pinned Workflow definitions.
- Isolate demo capabilities and data. Opening a real project never calls a provider.
- Distinguish revision inspection, saving, Active selection, and approval.
- Guard Preview delivery on every request. Resolve only exact current IDs, with no client-specified file path.
- Run one full regression after focused checks and verify the browser workflow end to end.

## Tasks

1. **Facade.** Implement `workspace/service.py` to list projects, describe
   stages, enumerate eligible revisions, and route explicit actions to existing
   services. Use a focused test for foreign artifacts and stale approval.
2. **Composition.** Implement `WorkspaceStores` in `workspace/composition.py`.
   Compose all existing pins, isolate the demo runtime with deterministic
   test capabilities, and use real local Timeline and Preview services.
   Verify independent stores and demo reopen.
3. **Interface.** Implement `build_workspace(stores)` in `workspace/ui.py`.
   Use a stage rail, content viewer, and revision controls. Check the workflow
   in a browser, including selection and an actual decoded preview.
4. **Serving and handoff.** Implement `python -m workspace.app` and the
   guarded MP4 route. Cover normal, ranged, and ineligible requests, document
   the startup command, and run the final regression. Defer creating a new
   production source from raw footage to the source acquisition increment.
