"""Local Workspace view data and explicit commands over pinned workflow services."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import asdict, replace
from pathlib import Path
from urllib.parse import urlsplit

from artifacts import ArtifactInputRef, ArtifactOwner, ArtifactRevision, InputRefKind, ProducerKind, StorageMode
from planning.control import DirectorControlService, DirectorControlV1, is_supported_editor_pin, is_supported_timeline_pin
from planning.models import EDIT_PLAN_TYPE
from planning.service import PlanningService, load_edit_plan_revision
from planning.workflow import PLAN_EXECUTOR_ID
from preview.service import PREVIEW_SCHEMA_VERSION, PreviewService
from preview.workflow import PREVIEW_EXECUTOR_ID, PREVIEW_TYPE
from runtime import (
    ProjectArtifactBindings, ProjectLifecycleStatus, ProjectRuntimeV1, StageActivity,
    StageFreshness, StageNotRunnableError, StageReview, StageRunV1, TaskAttemptV1,
    TaskOperation, TaskStatus, WorkflowRuntime,
)
from source_assets import SourceAssetRepository
from timeline.models import FRAME_DURATION_US, TIMELINE_TYPE
from timeline.prepared import PreparedSourceService, load_prepared_video
from timeline.service import TimelineService
from timeline.workflow import PREPARED_VIDEO_TYPE, SOURCE_VIDEO_SLOT
from understanding import (
    PRIMARY_VIDEO_ROLE, TranscriptV1, UnderstandingService, VideoUnderstandingV1,
    effective_global_summary, effective_segments, transcript_output_adapter,
)
from understanding.workflow import WORKFLOW_ID, WORKFLOW_VERSION
from workflow import ExecutorNotFoundError


# UI key -> display label, artifact type, binding slot. Source and Director
# Control use Project inputs; the remaining panels use Stage outputs.
_PANELS = {
    "source": ("Source", PREPARED_VIDEO_TYPE, SOURCE_VIDEO_SLOT),
    "transcribe_source": ("Transcript", "transcript", "transcript"),
    "analyze_source": ("Understanding", "video_understanding", "understanding"),
    "director_control": ("Director Control", "director_control", "director_control"),
    "plan_source": ("Edit Plan", EDIT_PLAN_TYPE, "plan"),
    "build_timeline": ("Timeline", TIMELINE_TYPE, "timeline"),
    "render_preview": ("Preview", PREVIEW_TYPE, "preview"),
}
_ASSET_PANELS = frozenset({"source", "transcribe_source", "analyze_source"})
_INPUT_PANELS = frozenset({"source", "director_control"})
_REVIEW_PANELS = frozenset({"analyze_source", "plan_source", "build_timeline"})
_EDIT_PANELS = frozenset({"analyze_source", "director_control", "plan_source"})
_RECORD_ERRORS = (LookupError, OSError, RuntimeError, ValueError)


def _disabled_planner(_request):
    raise StageNotRunnableError("Edit Plan generation is unavailable without a configured planner")


def _id(binding: object) -> str | None:
    return binding if isinstance(binding, str) else None


def _mutable(project: ProjectRuntimeV1) -> bool:
    return project.deleted_at is None and project.lifecycle_status is ProjectLifecycleStatus.ACTIVE


def _source_id(project: ProjectRuntimeV1) -> str:
    asset_id = _id(project.source_bindings.get(PRIMARY_VIDEO_ROLE))
    if not asset_id or project.source_bindings.keys() != {PRIMARY_VIDEO_ROLE}:
        raise ValueError("Workspace requires exactly one primary source Asset")
    return asset_id


def _active(project: ProjectRuntimeV1, stage: str) -> str | None:
    slot = _PANELS[stage][2]
    if stage in _INPUT_PANELS:
        return _id(project.artifact_bindings.project_inputs.get(slot))
    return _id(project.artifact_bindings.stage_outputs.get(stage, {}).get(slot))


def _edit_rows(value: object, id_key: str, fields: set[str]) -> Iterator[tuple[str, dict]]:
    if not isinstance(value, list) or not value:
        raise ValueError("Edits must contain a nonempty list of exact revision items")
    seen: set[str] = set()
    for row in value:
        if not isinstance(row, dict) or set(row) - (fields | {id_key}):
            raise ValueError(f"Edit includes unsupported fields for {id_key}")
        item_id = row.get(id_key)
        changes = {name: row[name] for name in fields & row.keys()}
        if not isinstance(item_id, str) or not item_id or item_id in seen or not changes:
            raise ValueError(f"Each edit needs a distinct exact {id_key} and at least one changed field")
        seen.add(item_id)
        yield item_id, changes


class WorkspaceService:
    """Read without recovery; mutate only through explicit, project-scoped commands."""

    def __init__(
        self, runtime: WorkflowRuntime, *, sources: SourceAssetRepository | None = None,
        runnable_stages: Iterable[str] = (), synthetic_source_ids: Iterable[str] = (),
    ) -> None:
        self.runtime = runtime
        self.sources = sources
        self.synthetic_source_ids = frozenset(synthetic_source_ids)
        self.projects = runtime.projects
        self.artifacts = runtime.artifacts
        self.repository = runtime.repository
        self.prepared = PreparedSourceService(self.projects)
        self.controls = DirectorControlService(self.projects)
        self.understanding = UnderstandingService(runtime)
        configured = set(runnable_stages)
        try:
            planner_executor = runtime.executors.resolve(PLAN_EXECUTOR_ID)
        except ExecutorNotFoundError:
            self.planning = PlanningService(runtime, planner=_disabled_planner)
            configured.discard("plan_source")
        else:
            self.planning = PlanningService(runtime)
            if planner_executor.planner is _disabled_planner:
                configured.discard("plan_source")
        self.timeline = TimelineService(runtime)
        self.preview = PreviewService(runtime)
        self.runnable_stages = frozenset(configured)

    def list_projects(self) -> list[tuple[str, str]]:
        result = []
        for project in self.repository.list_projects():
            try:
                self._validate_project(project)
            except _RECORD_ERRORS:
                continue
            result.append((project.display_name, project.project_id))
        return result

    def stages(self, project_id: str) -> list[tuple[str, str]]:
        project = self._project(project_id)
        return [(_PANELS[stage][0], stage) for stage in self._available_panels(project)]

    def describe(self, project_id: str, stage: str, revision_id: str | None = None) -> dict:
        project = self._project(project_id, stage)
        active = _active(project, stage)
        candidates = self._candidates(project, stage)
        selected = revision_id if revision_id is not None else active
        if not isinstance(selected, str) or selected not in candidates:
            selected = None
        content = candidates[selected][1] if selected is not None else "No revision selected."
        approved = preview_id = None
        can_approve = can_run = can_import = False
        mutable = _mutable(project)

        if stage == "source":
            content = self._describe_source(project, content if selected is not None else None)
            can_import = (
                mutable and is_supported_timeline_pin(project.workflow)
                and "source_uri" in content and _source_id(project) not in self.synthetic_source_ids
            )
            if not is_supported_timeline_pin(project.workflow):
                status = "This workflow does not use prepared video."
            elif active in candidates:
                status = "Prepared video selected."
            elif not can_import:
                status = "No eligible prepared video is selected."
            else:
                status = "Import or select prepared video for the registered source."
        elif stage == "director_control":
            status = "Director Control selected." if active in candidates else "Save and select a Director Control version."
        else:
            view = self.runtime.states.get_view(project_id, stage)
            blocked = self._run_blocker(project, stage, view)
            can_run = blocked is None
            status = self._status(view, blocked, active in candidates)
            if stage in _REVIEW_PANELS:
                approval = self.repository.get_stage_run(project.stage_runs[stage]).approval
                approved = _id(approval.approved_outputs.get(_PANELS[stage][2])) if approval else None
                can_approve = (
                    mutable and active is not None and active == selected and active != approved
                    and view.freshness is StageFreshness.FRESH
                )
            if stage == "render_preview" and active is not None and mutable:
                try:
                    self.resolve_preview(project_id, active)
                except _RECORD_ERRORS:
                    status += " Current Preview is not eligible for playback."
                else:
                    preview_id = active
        if not mutable:
            status = f"Archived project (read-only). {status}"

        return {
            "project_title": project.display_name, "status": status, "content": content,
            "revisions": [
                (f"Version {revision.revision} · {revision.producer.kind.value} · {key[-8:]}", key)
                for key, (revision, _) in candidates.items()
            ],
            "selected": selected, "active": active, "approved": approved,
            "can_run": can_run, "can_select": mutable and selected is not None and selected != active,
            "can_approve": can_approve, "can_import": can_import,
            "can_save": mutable and stage in _EDIT_PANELS and (stage == "director_control" or selected is not None),
            "preview_id": preview_id,
        }

    def run(self, project_id: str, stage: str) -> TaskAttemptV1:
        project = self._project(project_id, stage, write=True)
        blocked = self._run_blocker(project, stage)
        if blocked:
            raise StageNotRunnableError(blocked)
        if stage == "transcribe_source":
            return self.runtime.execute_stage(project_id, stage, output_adapter=transcript_output_adapter)
        if stage == "analyze_source":
            return self.understanding.run_fresh_analysis(project_id)
        if stage == "plan_source":
            return self.planning.run_fresh_plan(project_id)
        if stage == "build_timeline":
            return self.timeline.build_timeline(project_id)
        if stage == "render_preview":
            return self.preview.render(project_id)
        raise StageNotRunnableError("This panel is not a runnable stage")

    def select(self, project_id: str, stage: str, artifact_id: str) -> ProjectRuntimeV1:
        project = self._project(project_id, stage, write=True)
        self._require_artifact_id(artifact_id)
        if stage == "source":
            return self.prepared.select(project_id, artifact_id)
        if stage == "director_control":
            self._control_payload(project, artifact_id)
            return self.controls.select(project_id, artifact_id)
        if stage == "plan_source":
            return self.planning.set_active_plan(project_id, artifact_id)
        if stage == "build_timeline":
            return self.timeline.set_active(project_id, artifact_id)
        if stage == "render_preview":
            return self.preview.set_active(project_id, artifact_id)

        def set_asset_active(current: ProjectRuntimeV1) -> ProjectRuntimeV1:
            self._require_mutable(current)
            self._asset_payload(current, stage, artifact_id)
            bindings = current.artifact_bindings
            outputs = {key: dict(value) for key, value in bindings.stage_outputs.items()}
            outputs[stage] = {**outputs.get(stage, {}), _PANELS[stage][2]: artifact_id}
            return replace(current, artifact_bindings=ProjectArtifactBindings(bindings.project_inputs, outputs))

        return self.repository.update_project(project_id, set_asset_active)

    def approve(self, project_id: str, stage: str, artifact_id: str) -> StageRunV1:
        self._project(project_id, stage, write=True)
        self._require_artifact_id(artifact_id)
        if stage == "plan_source":
            return self.planning.approve_plan(project_id, artifact_id)
        if stage == "build_timeline":
            return self.timeline.approve(project_id, artifact_id)
        if stage != "analyze_source":
            raise ValueError("This panel has no approval action")

        approved = None

        def approve_understanding(current: ProjectRuntimeV1) -> ProjectRuntimeV1:
            nonlocal approved
            self._require_mutable(current)
            if _active(current, stage) != artifact_id:
                raise ValueError("Only the exact Active Understanding can be approved")
            if self.runtime.states.get_view(project_id, stage).freshness is not StageFreshness.FRESH:
                raise ValueError("Approval requires fresh Active Understanding")
            self._asset_payload(current, stage, artifact_id)
            approved = self.projects.approve_stage(project_id, stage)
            return current

        self.repository.update_project(project_id, approve_understanding)
        assert approved is not None
        return approved

    def save(self, project_id: str, stage: str, revision_id: str | None, values: dict) -> ArtifactRevision:
        project = self._project(project_id, stage, write=True)
        if not isinstance(values, dict) or not values:
            raise ValueError("Provide at least one editable field")
        if stage == "director_control":
            base = self._control_payload(project, revision_id).to_dict() if revision_id is not None else {}
            merged = {**base, **values}
            if merged.pop("schema_version", DirectorControlV1.SCHEMA_VERSION) != DirectorControlV1.SCHEMA_VERSION:
                raise ValueError("Director Control schema_version is not supported")
            try:
                control = DirectorControlV1(**merged)
            except TypeError as error:
                raise ValueError("Check the required Director Control fields and field names") from error
            return self.controls.save_version(project_id, control, base_artifact_id=revision_id)
        self._require_artifact_id(revision_id)
        if stage == "analyze_source":
            if set(values) - {"global_summary", "segments"}:
                raise ValueError("Only the global summary and visual or semantic descriptions can be edited")
            self._asset_payload(project, stage, revision_id)
            draft = self.understanding.draft_from(revision_id)
            if "global_summary" in values:
                draft.set_global_summary(values["global_summary"])
            if "segments" in values:
                for segment_id, changes in _edit_rows(values["segments"], "segment_id", {"semantic_summary", "visual_description"}):
                    for field, value in changes.items():
                        draft.set_segment_field(segment_id, field, value)
            return self.understanding.save_review_version(revision_id, draft)
        if stage == "plan_source":
            rows = values["scenes"] if set(values) == {"scenes"} else [values]
            draft = self.planning.draft_from(project_id, revision_id)
            for scene_id, changes in _edit_rows(rows, "scene_id", {"narration", "visual_intent"}):
                draft.set_scene_fields(scene_id, **changes)
            return self.planning.save_review_version(project_id, revision_id, draft)
        raise ValueError("This panel has no editable content")

    def import_video(self, project_id: str, content: bytes, confirmed: bool) -> ArtifactRevision:
        self._project(project_id, "source", write=True)
        if confirmed is not True:
            raise ValueError("Please confirm these bytes and their timing match the registered source media")
        saved = None

        def import_into_source(current: ProjectRuntimeV1) -> ProjectRuntimeV1:
            nonlocal saved
            self._require_mutable(current)
            if not is_supported_timeline_pin(current.workflow):
                raise ValueError("This workflow does not use prepared video")
            asset_id = _source_id(current)
            if asset_id in self.synthetic_source_ids:
                raise ValueError("The synthetic sample uses its own prepared media and cannot accept uploads")
            if self.sources is None:
                raise ValueError("A registered source is required to import prepared video")
            self.sources.get(asset_id)
            saved = self.prepared.import_video(asset_id, content)
            return current

        self.repository.update_project(project_id, import_into_source)
        assert saved is not None
        return saved

    def resolve_preview(self, project_id: str, expected_id: str) -> Path:
        self._require_artifact_id(expected_id)
        project = self._project(project_id, "render_preview")
        if _active(project, "render_preview") != expected_id:
            raise StageNotRunnableError("The requested Preview is not Active")
        path = self.preview.resolve_current(project_id)
        current = self._project(project_id, "render_preview")
        if not _mutable(current) or current.updated_at != project.updated_at or _active(current, "render_preview") != expected_id:
            raise StageNotRunnableError("The Active Preview changed during playback resolution")
        return path

    def _project(
        self, project_id: str, stage: str | None = None, *, write: bool = False,
    ) -> ProjectRuntimeV1:
        project = self.projects.get_project(project_id)
        self._validate_project(project)
        if stage is not None and stage not in self._available_panels(project):
            raise ValueError("This panel is not part of the project's workflow")
        if write:
            self._require_mutable(project)
        return project

    def _validate_project(self, project: ProjectRuntimeV1) -> None:
        if project.deleted_at is not None:
            raise ValueError("Deleted projects cannot be opened")
        if not is_supported_editor_pin(project.workflow) and (
            project.workflow.workflow_id, project.workflow.workflow_version
        ) != (WORKFLOW_ID, WORKFLOW_VERSION):
            raise ValueError("This project does not use a supported staged workflow")
        workflow = self.projects.workflow_for(project)
        if set(project.stage_runs) != {stage.stage_id for stage in workflow.stages}:
            raise ValueError("Project stages do not match its pinned workflow")
        for stage_id, run_id in project.stage_runs.items():
            run = self.repository.get_stage_run(run_id)
            if run.project_id != project.project_id or run.stage_id != stage_id:
                raise ValueError("Project contains an incompatible stage record")
        _source_id(project)

    @staticmethod
    def _available_panels(project: ProjectRuntimeV1) -> tuple[str, ...]:
        editor = is_supported_editor_pin(project.workflow)
        return tuple(
            key for key in _PANELS
            if key == "source" or (editor and key == "director_control")
            or (key in project.stage_runs and (key != "plan_source" or editor))
        )

    @staticmethod
    def _require_mutable(project: ProjectRuntimeV1) -> None:
        if not _mutable(project):
            raise ValueError("Archived or deleted projects cannot be changed")

    @staticmethod
    def _require_artifact_id(artifact_id: object) -> None:
        if not isinstance(artifact_id, str) or not artifact_id:
            raise ValueError("Choose an exact artifact revision")

    def _run_blocker(self, project: ProjectRuntimeV1, stage: str, view=None) -> str | None:
        if stage not in self.runnable_stages or stage in _INPUT_PANELS:
            return "Stage run unavailable in this workspace."
        definition = next(item for item in self.projects.workflow_for(project).stages if item.stage_id == stage)
        try:
            self.runtime.executors.resolve(definition.executor)
        except ExecutorNotFoundError:
            return "Stage run unavailable: no execution capability is configured."
        view = view if view is not None else self.runtime.states.get_view(project.project_id, stage)
        if not view.runnable:
            reasons = {
                "project_inactive": "an active project",
                "task_active": "the current attempt to finish",
                "transcribe_source": "a fresh Active Transcript",
                "analyze_source": "fresh, approved Understanding",
                "plan_source": "a fresh, approved Edit Plan",
                "build_timeline": "a fresh, approved Timeline",
                f"input:{SOURCE_VIDEO_SLOT}": "selected prepared video",
                "input:director_control": "selected Director Control",
                "input:transcript": "selected Transcript",
                "input:understanding": "selected Understanding",
                "input:plan": "selected Edit Plan",
                "input:timeline": "selected Timeline",
            }
            return "Waiting for " + ", ".join(dict.fromkeys(reasons.get(item, "valid inputs") for item in view.blocked_by)) + "."
        if stage in {"transcribe_source", "analyze_source"}:
            source_id = _source_id(project)
            if source_id not in self.synthetic_source_ids:
                try:
                    if self.sources is None:
                        raise LookupError
                    self.sources.get(source_id)
                except _RECORD_ERRORS:
                    return "Stage run unavailable: the source is not registered."
        if stage == "analyze_source":
            try:
                self._asset_payload(project, "transcribe_source", _active(project, "transcribe_source"))
            except _RECORD_ERRORS:
                return "Select a valid Transcript for the project's exact source."
        if stage == "build_timeline":
            try:
                plan = self.planning.load_payload(project.project_id, _active(project, "plan_source"))
            except _RECORD_ERRORS:
                return "Select and approve a valid Edit Plan."
            if any(scene.media_strategy != "source" for scene in plan.effective_scenes()):
                return "Timeline v1 supports only source scenes; this Edit Plan includes stock or generated media."
        return None

    @staticmethod
    def _status(view, blocked: str | None, valid_active: bool) -> str:
        if view.activity is not StageActivity.IDLE:
            status = f"{view.activity.value.capitalize()}."
        elif view.freshness is StageFreshness.STALE or (view.freshness is StageFreshness.FRESH and not valid_active):
            status = "Active revision is stale or invalid."
        elif view.review is StageReview.APPROVED:
            status = "Approved."
        elif valid_active and view.review is StageReview.NEEDS_REVIEW:
            status = "Active revision needs approval."
        elif valid_active:
            status = "Active revision is ready."
        else:
            status = "Ready to run." if not blocked else "No Active revision."
        if view.latest_attempt_status is not None:
            status += f" Latest attempt: {view.latest_attempt_status}."
        return f"{status} {blocked}" if blocked else status

    def _describe_source(self, project: ProjectRuntimeV1, prepared: dict | None) -> dict:
        source_id = _source_id(project)
        content = {"source_asset_id": source_id}
        if self.sources is not None:
            try:
                source = self.sources.get(source_id)
                # Source records may contain signed query parameters. They are
                # never needed to identify the media in the Workspace panel.
                content["source_uri"] = urlsplit(source.source_uri)._replace(query="", fragment="").geturl()
                if source.display_name:
                    content["source_name"] = source.display_name
            except _RECORD_ERRORS:
                pass
        if prepared is not None:
            content["prepared"] = prepared
        return content

    def _candidates(self, project: ProjectRuntimeV1, stage: str) -> dict:
        if stage == "source" and not is_supported_timeline_pin(project.workflow):
            return {}
        owner = self._owner(project, stage)
        revisions = [
            revision
            for family in self.artifacts.list_families(owner)
            if family.artifact_type == _PANELS[stage][1]
            for revision in self.artifacts.list_revisions(family.family_id)
        ]
        result = {}
        for revision in sorted(revisions, key=lambda item: (item.created_at, item.artifact_id), reverse=True):
            try:
                view = self._revision_content(project, stage, revision.artifact_id)
            except _RECORD_ERRORS:
                continue
            result[revision.artifact_id] = (revision, view)
        return result

    @staticmethod
    def _owner(project: ProjectRuntimeV1, stage: str) -> ArtifactOwner:
        return ArtifactOwner.asset(_source_id(project)) if stage in _ASSET_PANELS else ArtifactOwner.project(project.project_id)

    def _revision(self, project: ProjectRuntimeV1, stage: str, artifact_id: str) -> ArtifactRevision:
        self._require_artifact_id(artifact_id)
        revision = self.artifacts.get_revision(artifact_id)
        family = self.artifacts.get_family(revision.family_id)
        if (
            family.owner != self._owner(project, stage)
            or family.artifact_type != _PANELS[stage][1] or revision.artifact_type != family.artifact_type
            or revision.deleted_at is not None or revision.purged_at is not None
        ):
            raise ValueError("Revision is not a live artifact from this panel's exact owner")
        return revision

    def _asset_payload(self, project: ProjectRuntimeV1, stage: str, artifact_id: str) -> TranscriptV1 | VideoUnderstandingV1:
        revision = self._revision(project, stage, artifact_id)
        source = ArtifactInputRef(PRIMARY_VIDEO_ROLE, InputRefKind.ASSET, _source_id(project))
        schema = TranscriptV1 if stage == "transcribe_source" else VideoUnderstandingV1
        if (
            revision.payload_schema_version != schema.SCHEMA_VERSION
            or revision.content_ref.media_type != "application/json"
            or self.artifacts.get_family(revision.family_id).variant_key is not None
        ):
            raise ValueError("Revision uses an unsupported source payload schema")
        if schema is TranscriptV1:
            if revision.input_refs != (source,):
                raise ValueError("Transcript must reference the exact Project source")
            return TranscriptV1.from_json_bytes(self.artifacts.resolve_content(artifact_id).read_bytes())
        refs = {ref.slot: ref for ref in revision.input_refs}
        if (
            len(revision.input_refs) != 2 or set(refs) != {PRIMARY_VIDEO_ROLE, "transcript"}
            or refs[PRIMARY_VIDEO_ROLE] != source or refs["transcript"].kind is not InputRefKind.ARTIFACT
        ):
            raise ValueError("Understanding needs the exact Project source and its recorded Transcript")
        transcript = self._asset_payload(project, "transcribe_source", refs["transcript"].id)
        payload = self.understanding.load_payload(artifact_id)
        if payload.source_duration_sec != transcript.source_duration_sec:
            raise ValueError("Understanding duration differs from the referenced Transcript")
        return payload

    def _control_payload(self, project: ProjectRuntimeV1, artifact_id: str) -> DirectorControlV1:
        revision = self._revision(project, "director_control", artifact_id)
        if (
            revision.payload_schema_version != DirectorControlV1.SCHEMA_VERSION
            or revision.content_ref.media_type != "application/json" or revision.input_refs
            or revision.producer.kind is not ProducerKind.HUMAN
            or self.artifacts.get_family(revision.family_id).variant_key is not None
        ):
            raise ValueError("Revision is not valid Director Control")
        return DirectorControlV1.from_json_bytes(self.artifacts.resolve_content(artifact_id).read_bytes())

    def _revision_content(self, project: ProjectRuntimeV1, stage: str, artifact_id: str) -> dict:
        if stage == "source":
            return asdict(load_prepared_video(self.artifacts, _source_id(project), artifact_id))
        if stage == "transcribe_source":
            return self._asset_payload(project, stage, artifact_id).to_dict()
        if stage == "analyze_source":
            payload = self._asset_payload(project, stage, artifact_id)
            return {
                "global_summary": effective_global_summary(payload),
                "source_duration_sec": payload.source_duration_sec,
                "segments": [segment.to_dict() for segment in effective_segments(payload)],
            }
        if stage == "director_control":
            return self._control_payload(project, artifact_id).to_dict()
        if stage == "plan_source":
            _, payload, inputs = load_edit_plan_revision(self.artifacts, project, artifact_id)
            scenes = payload.effective_scenes()
            cited = {segment_id for scene in scenes for segment_id in scene.source_segment_ids}
            return {
                "scenes": [scene.to_dict() for scene in scenes],
                "total_duration_sec": payload.total_duration_sec,
                "source_evidence": {
                    segment.segment_id: {
                        "start_sec": segment.start_sec, "end_sec": segment.end_sec,
                        "semantic_summary": segment.semantic_summary,
                    }
                    for segment in effective_segments(inputs.understanding) if segment.segment_id in cited
                },
            }
        if stage == "build_timeline":
            timeline = self.timeline.load_payload(project.project_id, artifact_id)
            return {**json.loads(timeline.to_json_bytes()), "total_duration_us": sum(
                clip.frame_count * FRAME_DURATION_US for clip in timeline.clips
            )}

        # Inspection only. The public Preview service performs complete
        # context and checksum validation again for selection and playback.
        revision = self._revision(project, stage, artifact_id)
        producer, content = revision.producer, revision.content_ref
        run_id = project.stage_runs[stage]
        if (
            revision.payload_schema_version != PREVIEW_SCHEMA_VERSION
            or content.media_type != "video/mp4" or content.storage is not StorageMode.FILE
            or producer.kind is not ProducerKind.EXECUTOR or producer.executor_id != PREVIEW_EXECUTOR_ID
            or producer.project_id != project.project_id or producer.stage_run_id != run_id
            or not any(
                attempt.status is TaskStatus.SUCCEEDED and attempt.operation is TaskOperation.EXECUTE
                and attempt.executor_id == PREVIEW_EXECUTOR_ID and attempt.output_bindings == {"preview": artifact_id}
                for attempt in self.repository.list_task_attempts(run_id)
            )
        ):
            raise ValueError("Preview was not rendered by this project's Preview stage")
        return {key: revision.metadata[key] for key in (
            "frame_count", "frames_per_second", "width", "height",
        ) if type(revision.metadata.get(key)) is int}
