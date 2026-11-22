import json
from dataclasses import replace

import pytest

from artifacts import ArtifactOwner, ArtifactRepository, ProducerKind
from planning.control import DirectorControlService, DirectorControlV1
from runtime import ProjectService, RuntimeRepository, WorkflowCatalog
from understanding.workflow import build_understanding_workflow
from workflow import StageDefinition, WorkflowDefinition


@pytest.fixture
def control():
    return DirectorControlV1(
        creative_goal="  Explain the technique  ",
        format_preset="info",
        target_duration_sec=30,
        narration_language="zh-Hans",
        tone_keywords=(" clear ", "warm"),
    )


@pytest.fixture
def services(tmp_path):
    # P1 exercises the service on an exact editor pin. P4 adds its real DAG.
    editor = WorkflowDefinition(
        "video_grounded.editor",
        "1.0",
        "video_grounded",
        (StageDefinition("plan_source", "plan", "video_grounded.editor.plan_source"),),
    )
    artifacts = ArtifactRepository(tmp_path / "artifacts")
    projects = ProjectService(
        RuntimeRepository(tmp_path / "runtime"),
        WorkflowCatalog((editor, build_understanding_workflow())),
        artifacts,
    )
    return projects, DirectorControlService(projects)


def create_project(projects, workflow_id="video_grounded.editor"):
    return projects.create_project(
        "Planning example",
        workflow_id=workflow_id,
        workflow_version="1.0",
        source_bindings={"primary_video": "asset_example"},
    ).project_id


def test_director_control_round_trips_canonical_json(control):
    encoded = control.to_json_bytes()
    data = json.loads(encoded)
    assert data == {
        "schema_version": "director_control.v1",
        "creative_goal": "Explain the technique",
        "topic_focus": None,
        "audience": None,
        "format_preset": "info",
        "target_duration_sec": 30,
        "narration_language": "zh-Hans",
        "tone_keywords": ["clear", "warm"],
        "pacing": None,
        "hook_direction": None,
        "key_message": None,
        "cta_direction": None,
        "must_include": [],
        "prefer_include": [],
        "avoid": [],
        "media_policy": "source_only",
        "notes": None,
    }
    reordered = dict(reversed(list(data.items())))
    assert DirectorControlV1.from_dict(reordered).to_json_bytes() == encoded
    assert DirectorControlV1.from_json_bytes(encoded) == control


@pytest.mark.parametrize("duration", [False, 0, -1, float("nan"), float("inf"), "30"])
def test_director_control_rejects_invalid_duration(control, duration):
    with pytest.raises(ValueError, match="target_duration_sec"):
        DirectorControlV1.from_dict({**control.to_dict(), "target_duration_sec": duration})


@pytest.mark.parametrize(
    "updates, message",
    [
        ({"schema_version": "director_control.v2"}, "schema_version"),
        ({"external": True}, "unknown"),
        ({"format_preset": "both"}, "format_preset"),
        ({"narration_language": "Chinese!"}, "narration_language"),
        ({"tone_keywords": "clear"}, "tone_keywords"),
        ({"tone_keywords": ["clear", " clear "]}, "tone_keywords"),
        ({"must_include": ["oven"], "avoid": [" oven "]}, "must_include"),
    ],
)
def test_director_control_rejects_invalid_fields(control, updates, message):
    with pytest.raises(ValueError, match=message):
        DirectorControlV1.from_dict({**control.to_dict(), **updates})


def test_nullable_fields_are_required_in_saved_payload(control):
    data = control.to_dict()
    del data["notes"]
    with pytest.raises(ValueError, match="notes"):
        DirectorControlV1.from_dict(data)


def test_saving_a_child_revision_preserves_the_selected_control(services, control):
    projects, service = services
    project_id = create_project(projects)
    first = service.save_version(project_id, control)
    assert "director_control" not in projects.get_project(project_id).artifact_bindings.project_inputs
    service.select(project_id, first.artifact_id)

    second = service.save_version(
        project_id,
        replace(control, creative_goal="Show the finished technique"),
        base_artifact_id=first.artifact_id,
    )
    repository = projects.artifacts
    family = repository.get_family(second.family_id)
    assert family.owner == ArtifactOwner.project(project_id)
    assert family.artifact_type == "director_control"
    assert family.variant_key is None
    assert family.preferred_artifact_id is None
    assert second.family_id == first.family_id
    assert second.parent_artifact_id == first.artifact_id
    assert second.producer.kind is ProducerKind.HUMAN
    assert second.input_refs == ()
    assert repository.resolve_content(first.artifact_id).read_bytes() == control.to_json_bytes()
    assert projects.open_project(project_id).artifact_bindings.project_inputs == {
        "director_control": first.artifact_id
    }
    assert service.select(project_id, None).artifact_bindings.project_inputs["director_control"] is None


def test_foreign_control_cannot_be_selected_or_used_as_a_parent(services, control):
    projects, service = services
    owner_id = create_project(projects)
    other_id = create_project(projects)
    first = service.save_version(owner_id, control)
    with pytest.raises(ValueError, match="Project"):
        service.select(other_id, first.artifact_id)
    with pytest.raises(ValueError, match="Project"):
        service.save_version(other_id, control, base_artifact_id=first.artifact_id)
    assert projects.get_project(other_id).artifact_bindings.project_inputs == {}
    assert projects.artifacts.list_families(ArtifactOwner.project(other_id)) == ()


def test_selection_validates_the_saved_payload(services, control):
    projects, service = services
    project_id = create_project(projects)
    first = service.save_version(project_id, control)
    draft = projects.artifacts.create_draft(first.family_id, first.artifact_id)
    draft.replace_content(b'{"schema_version":"director_control.v1"}')
    invalid = projects.artifacts.save_revision(draft)
    with pytest.raises(ValueError, match="missing"):
        service.select(project_id, invalid.artifact_id)
    assert projects.get_project(project_id).artifact_bindings.project_inputs == {}


def test_control_requires_an_active_editor_project(services, control):
    projects, service = services
    old_pin = create_project(projects, "video_grounded.understand")
    with pytest.raises(ValueError, match="video_grounded.editor"):
        service.save_version(old_pin, control)
    project_id = create_project(projects)
    first = service.save_version(project_id, control)
    projects.archive_project(project_id)
    with pytest.raises(ValueError, match="active Project"):
        service.save_version(project_id, control, base_artifact_id=first.artifact_id)
    with pytest.raises(ValueError, match="active Project"):
        service.select(project_id, first.artifact_id)
