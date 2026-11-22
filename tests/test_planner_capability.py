import json
import sys
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import pytest

from planning import capabilities
from planning.capabilities import PlannerRequest, plan_with_director
from planning.control import DirectorControlV1
from understanding.models import (
    AIBaseline,
    HumanReviewOverlay,
    SemanticSegment,
    VideoUnderstandingV1,
)


SEGMENT = "seg_850e876d-8a44-47ca-8e39-25385043c018"
REMOVED = "seg_20ded236-6aa1-4a40-9c75-9c13810b2cf0"
SELECTED_SCENE = "scene_bd511418-0d63-4466-9071-67460b518cf2"
CONTEXT_SCENE = "scene_e3a80236-f3ca-46c4-b9b1-dc5d8d49792a"


@pytest.fixture
def request_data():
    segment = SemanticSegment(
        segment_id=SEGMENT,
        start_sec=0,
        end_sec=5,
        semantic_summary="Initial segment summary",
        visual_description="A cook slices ginger",
        source_salience=0.8,
        confidence=0.9,
    )
    return PlannerRequest(
        control=DirectorControlV1(
            creative_goal="Explain the preparation",
            format_preset="growth",
            target_duration_sec=10,
            narration_language="zh-Hans",
            must_include=("ginger",),
        ),
        understanding=VideoUnderstandingV1(
            source_duration_sec=10,
            ai_baseline=AIBaseline(
                global_summary="Initial global summary",
                segments=(
                    segment,
                    replace(segment, segment_id=REMOVED, start_sec=5, end_sec=10),
                ),
            ),
            human_review=HumanReviewOverlay(
                global_overrides={"global_summary": "Reviewed global summary"},
                removed_segment_ids=(REMOVED,),
                segment_locks={SEGMENT: {"semantic_summary": "Reviewed segment summary"}},
            ),
        ),
    )


def scene_payload(**overrides):
    return {
        "role": "hook",
        "narration": "先切姜。",
        "target_duration_sec": 10,
        "source_segment_ids": [SEGMENT],
        "visual_intent": "Show the knife slicing ginger",
        "media_strategy": "source",
        "emotion": None,
        "pacing": None,
        "overlay_text": None,
        "stock_query": None,
        "generation_prompt": None,
        **overrides,
    }


def reply(*scenes):
    return json.dumps({"scenes": scenes})


def test_fresh_plan_uses_bound_control_and_effective_understanding(request_data):
    def chat(system, user):
        prompt = json.loads(user)
        assert prompt["mode"] == "fresh"
        assert prompt["director_control"] == request_data.control.to_dict()
        assert prompt["video_understanding"]["source_duration_sec"] == 10
        assert prompt["video_understanding"]["global_summary"] == "Reviewed global summary"
        segments = prompt["video_understanding"]["segments"]
        assert [segment["segment_id"] for segment in segments] == [SEGMENT]
        assert segments[0]["semantic_summary"] == "Reviewed segment summary"
        assert "Initial" not in user
        assert capabilities.PROMPT_TEMPLATE_VERSION in system
        return reply(scene_payload()), "fake-director", "fake-chat-v2"

    result = plan_with_director(request_data, chat=chat)
    scene, = result.scenes
    assert scene.scene_id.startswith("scene_")
    assert UUID(scene.scene_id[6:]).version == 4
    assert scene.source_segment_ids == (SEGMENT,)
    assert scene.narration == "先切姜。"
    assert (result.provider, result.model) == ("fake-director", "fake-chat-v2")
    assert plan_with_director(request_data, chat=chat).scenes[0].scene_id != scene.scene_id


@pytest.mark.parametrize(
    "raw, error",
    [
        ("```json\n{}\n```", "valid JSON"),
        ('{"scenes": [], "scenes": []}', "duplicate JSON"),
        ('{"scenes": [], "provider": "pretender"}', "only scenes"),
        (reply(), "nonempty"),
        (reply(2), "JSON object"),
        (reply(scene_payload(scene_id=SELECTED_SCENE)), "omit scene_id"),
        (reply(scene_payload(role="intro")), "role"),
        (reply(scene_payload(target_duration_sec=bool(1))), "target_duration_sec"),
        (reply(scene_payload(target_duration_sec=float("nan"))), "valid JSON"),
        (reply(scene_payload(source_segment_ids=[REMOVED])), "segment"),
        (reply(scene_payload(source_segment_ids=[SEGMENT, SEGMENT])), "source_segment_ids"),
        (
            reply(scene_payload(media_strategy="stock", stock_query="ginger knife")),
            "media_policy",
        ),
    ],
)
def test_fresh_plan_rejects_invalid_provider_output(request_data, raw, error):
    with pytest.raises(ValueError, match=error):
        plan_with_director(request_data, chat=lambda system, user: (raw, "fake", "v1"))


def test_fresh_plan_requires_source_footage_even_with_supplements(request_data):
    request_data = replace(
        request_data,
        control=replace(request_data.control, media_policy="source_with_supplement"),
    )
    stock = scene_payload(media_strategy="stock", stock_query="ginger knife")
    with pytest.raises(ValueError, match="source scene"):
        plan_with_director(request_data, chat=lambda system, user: (reply(stock), "fake", "v1"))


@pytest.fixture
def regeneration(request_data):
    from planning.models import EditPlanScene

    context = EditPlanScene.from_dict(scene_payload(scene_id=CONTEXT_SCENE, role="body"))
    selected = EditPlanScene.from_dict(scene_payload(scene_id=SELECTED_SCENE, overlay_text="姜"))
    return replace(
        request_data,
        control=replace(request_data.control, media_policy="source_with_supplement"),
        scenes_to_refresh=(selected,),
        reviewed_scenes=(selected, context),
    )


def test_regeneration_preserves_selected_id_and_sends_effective_context(regeneration):
    def chat(system, user):
        prompt = json.loads(user)
        assert prompt["mode"] == "regenerate"
        assert [scene["scene_id"] for scene in prompt["scenes_to_refresh"]] == [SELECTED_SCENE]
        assert [scene["scene_id"] for scene in prompt["reviewed_scenes"]] == [
            SELECTED_SCENE,
            CONTEXT_SCENE,
        ]
        assert prompt["reviewed_scenes"][0]["overlay_text"] == "姜"
        return reply(
            scene_payload(scene_id=SELECTED_SCENE, media_strategy="stock", stock_query="ginger"),
        ), "fake", "v1"

    scene, = plan_with_director(regeneration, chat=chat).scenes
    assert scene.scene_id == SELECTED_SCENE
    assert scene.stock_query == "ginger"


@pytest.mark.parametrize(
    "rows, error",
    [
        ([scene_payload()], "scene_id"),
        ([scene_payload(scene_id=CONTEXT_SCENE)], "selected scene"),
        ([scene_payload(scene_id=SELECTED_SCENE)] * 2, "duplicate scene"),
    ],
)
def test_regeneration_rejects_unrequested_or_duplicate_ids(regeneration, rows, error):
    with pytest.raises(ValueError, match=error):
        plan_with_director(
            regeneration, chat=lambda system, user: (reply(*rows), "fake", "v1")
        )


def test_default_dashscope_transport_uses_completion_model(request_data, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "example-test-key")
    monkeypatch.setitem(sys.modules, "dotenv", SimpleNamespace(load_dotenv=lambda: None))

    def post(url, *, headers, json, timeout):
        assert url == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
        assert json["model"] == "qwen-max"
        assert json["messages"][1]["role"] == "user"
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "model": "qwen-max-resolved-version",
                "choices": [{"message": {"content": reply(scene_payload())}}],
            },
        )

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=post))
    result = plan_with_director(request_data)
    assert (result.provider, result.model) == ("dashscope", "qwen-max-resolved-version")


def test_default_groq_transport_uses_completion_model(request_data, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "example-test-key")
    monkeypatch.setitem(sys.modules, "dotenv", SimpleNamespace(load_dotenv=lambda: None))

    def create(*, model, messages, **options):
        assert model == "llama-3.3-70b-versatile"
        assert messages[1]["role"] == "user"
        return SimpleNamespace(
            model="llama-resolved-version",
            choices=[SimpleNamespace(message=SimpleNamespace(content=reply(scene_payload())))],
        )

    groq = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "groq", SimpleNamespace(Groq=lambda **kwargs: groq))
    result = plan_with_director(request_data)
    assert (result.provider, result.model) == ("groq", "llama-resolved-version")


def test_provider_failure_is_sanitized_and_does_not_fall_back(request_data, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "example-test-key")
    monkeypatch.setenv("GROQ_API_KEY", "example-test-key")
    monkeypatch.setitem(sys.modules, "dotenv", SimpleNamespace(load_dotenv=lambda: None))

    def post(*args, **kwargs):
        raise RuntimeError("raw provider error with request details")

    def groq(*args, **kwargs):
        pytest.fail("The configured provider failed. No fallback should run.")

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=post))
    monkeypatch.setitem(sys.modules, "groq", SimpleNamespace(Groq=groq))
    with pytest.raises(RuntimeError, match="DashScope planner request failed") as error:
        plan_with_director(request_data)
    assert "raw provider error" not in str(error.value)
