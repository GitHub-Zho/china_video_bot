import json
from decimal import localcontext

import pytest

from planning.models import EditPlanBaseline, EditPlanScene, EditPlanV1, PlanReviewOverlay
from timeline.compiler import compile_timeline
from timeline.models import TimelineClip, TimelineV1
from understanding import AIBaseline, HumanReviewOverlay, SemanticSegment, VideoUnderstandingV1


HOOK = "scene_0b404087-954d-4841-bc7b-aea72d429cd3"
BODY = "scene_d747c585-57d2-4660-bdf3-2c50abe87b0c"
CLOSE = "scene_53465907-4e6c-43c7-bc2a-5f06bd85126d"
FIRST = "seg_2d6ce0d4-2d18-4fb1-bc81-a826df031572"
SECOND = "seg_9cc18bba-42d8-4fe1-a7db-bfe640f04b65"
THIRD = "seg_e89826f9-6fc9-4817-b460-a78424f349b9"


def _scene(scene_id, seconds, *segments, strategy="source"):
    return EditPlanScene(
        scene_id=scene_id,
        role="body",
        narration=None,
        target_duration_sec=seconds,
        source_segment_ids=segments,
        visual_intent="Source action.",
        media_strategy=strategy,
        emotion=None,
        pacing=None,
        overlay_text=None,
        stock_query="Source action" if strategy == "stock" else None,
        generation_prompt="Show an action" if strategy == "generated" else None,
    )


def _plan(*scenes, review=None):
    return EditPlanV1(EditPlanBaseline(scenes), review or PlanReviewOverlay())


def _understanding(*ranges, review=None, duration=1):
    return VideoUnderstandingV1(
        duration,
        AIBaseline(
            "The clips show an action.",
            tuple(
                SemanticSegment(segment_id, start, end, "Action.", "Action.", None, None)
                for segment_id, start, end in ranges
            ),
        ),
        review or HumanReviewOverlay(),
    )


def _compile(plan, understanding, duration_us=1_000_000, container_duration_us=1_000_000):
    return compile_timeline(
        plan,
        understanding,
        duration_us=duration_us,
        container_duration_us=container_duration_us,
    )


def test_one_range_uses_inward_microsecond_rounding_and_stable_json():
    plan = _plan(_scene(HOOK, 0.08, FIRST))
    understanding = _understanding((FIRST, 0.0100001, 0.0900019))

    timeline = _compile(plan, understanding)

    assert timeline.clips == (TimelineClip(HOOK, FIRST, 0, 2, 10_001, 90_001),)
    expected = (
        b'{"clips":[{"frame_count":2,"scene_id":"scene_0b404087-954d-4841-bc7b-aea72d429cd3",'
        b'"source_in_us":10001,"source_out_us":90001,'
        b'"source_segment_id":"seg_2d6ce0d4-2d18-4fb1-bc81-a826df031572","start_frame":0}],'
        b'"frames_per_second":25,"schema_version":"timeline.v1"}\n'
    )
    assert timeline.to_json_bytes() == expected
    assert TimelineV1.from_json_bytes(expected) == timeline
    assert _compile(plan, understanding).to_json_bytes() == expected


def test_compiler_respects_reviewed_scene_and_declared_segment_order():
    plan = _plan(
        _scene(HOOK, 0.04, FIRST),
        _scene(BODY, 0.04, FIRST),
        review=PlanReviewOverlay(
            scene_order=(BODY, HOOK),
            scene_overrides={
                BODY: {
                    "target_duration_sec": 0.12,
                    "source_segment_ids": (THIRD, SECOND, FIRST),
                },
            },
        ),
    )
    understanding = _understanding(
        (FIRST, 0, 0.12), (SECOND, 0.3, 0.4), (THIRD, 0.6, 0.62),
        review=HumanReviewOverlay(segment_locks={SECOND: {"start_sec": 0.35}}),
    )

    timeline = _compile(plan, understanding)

    assert timeline.clips == (
        TimelineClip(BODY, SECOND, 0, 1, 350_000, 390_000),
        TimelineClip(BODY, FIRST, 1, 2, 0, 80_000),
        TimelineClip(HOOK, FIRST, 3, 1, 0, 40_000),
    )


def test_frame_budgets_use_cumulative_half_up_without_ambient_decimal_precision():
    plan = _plan(*(_scene(scene_id, 0.06, FIRST) for scene_id in (HOOK, BODY, CLOSE)))
    understanding = _understanding((FIRST, 0, 1))

    with localcontext() as context:
        context.prec = 1
        timeline = _compile(plan, understanding)

    assert [(clip.start_frame, clip.frame_count) for clip in timeline.clips] == [
        (0, 2), (2, 1), (3, 2),
    ]


def test_compiler_bounds_cut_by_video_stream_and_excludes_audio_only_tail():
    plan = _plan(_scene(HOOK, 0.08, FIRST))
    understanding = _understanding((FIRST, 0.76, 1))

    assert _compile(plan, understanding, 840_000).clips == (
        TimelineClip(HOOK, FIRST, 0, 2, 760_000, 840_000),
    )
    with pytest.raises(ValueError, match=f"{HOOK}.*insufficient"):
        _compile(plan, understanding, 839_999)


def test_compiler_does_not_round_source_bounds_out_to_manufacture_a_frame():
    plan = _plan(_scene(HOOK, 0.04, FIRST))
    understanding = _understanding((FIRST, 0.0100001, 0.0500009))

    with pytest.raises(ValueError, match=f"{HOOK}.*insufficient"):
        _compile(plan, understanding)


def test_container_duration_can_differ_by_exactly_one_frame_but_not_more():
    plan = _plan(_scene(HOOK, 0.04, FIRST))
    understanding = _understanding((FIRST, 0, 1))

    assert _compile(plan, understanding, 950_000, 960_000).clips[0].frame_count == 1
    with pytest.raises(ValueError, match="container_duration_us"):
        _compile(plan, understanding, 950_000, 959_999)


@pytest.mark.parametrize(
    "duration_us,container_duration_us",
    [(True, 1_000_000), (0, 1_000_000), (1_000_000, 1e6)],
)
def test_compiler_rejects_invalid_media_metadata(duration_us, container_duration_us):
    with pytest.raises(ValueError, match="duration_us"):
        _compile(
            _plan(_scene(HOOK, 0.04, FIRST)), _understanding((FIRST, 0, 1)),
            duration_us, container_duration_us,
        )


def test_compiler_rejects_zero_frame_scene():
    plan = _plan(_scene(HOOK, 0.04, FIRST), _scene(BODY, 0.01, FIRST))

    with pytest.raises(ValueError, match=f"{BODY}.*zero frames"):
        _compile(plan, _understanding((FIRST, 0, 1)))


def test_compiler_rejects_hidden_segment_even_when_other_material_is_sufficient():
    plan = _plan(_scene(HOOK, 0.04, FIRST, SECOND))
    understanding = _understanding(
        (FIRST, 0, 0.5), (SECOND, 0.5, 1),
        review=HumanReviewOverlay(removed_segment_ids=(SECOND,)),
    )

    with pytest.raises(ValueError, match=f"{HOOK}.*{SECOND}"):
        _compile(plan, understanding)


@pytest.mark.parametrize("strategy", ["stock", "generated"])
def test_compiler_rejects_unsupported_media_without_dropping_scene(strategy):
    plan = _plan(_scene(HOOK, 0.04, FIRST), _scene(BODY, 0.04, strategy=strategy))

    with pytest.raises(ValueError, match=f"{BODY}.*{strategy}"):
        _compile(plan, _understanding((FIRST, 0, 1)))


@pytest.mark.parametrize("changes", [
    {"scene_id": HOOK.upper()},
    {"source_segment_id": FIRST.replace("4fb1", "1fb1")},
    {"start_frame": True},
    {"frame_count": 0},
    {"source_in_us": -1},
    {"source_out_us": 40_001},
    {"extra": "filename.mp4"},
])
def test_decoder_rejects_invalid_clip_fields(changes):
    clip = {
        "scene_id": HOOK, "source_segment_id": FIRST, "start_frame": 0,
        "frame_count": 1, "source_in_us": 0, "source_out_us": 40_000,
    }
    envelope = {"schema_version": "timeline.v1", "frames_per_second": 25, "clips": [clip | changes]}

    with pytest.raises(ValueError):
        TimelineV1.from_json_bytes(json.dumps(envelope).encode())


@pytest.mark.parametrize("changes", [
    {"frames_per_second": 25.0}, {"frames_per_second": 24},
    {"schema_version": "timeline.v2"}, {"clips": []}, {"extra": "filename.mp4"},
])
def test_decoder_rejects_invalid_envelopes(changes):
    timeline = TimelineV1([TimelineClip(HOOK, FIRST, 0, 1, 0, 40_000)])
    envelope = json.loads(timeline.to_json_bytes()) | changes

    with pytest.raises(ValueError):
        TimelineV1.from_json_bytes(json.dumps(envelope).encode())


@pytest.mark.parametrize("start_frame", [0, 2])
def test_model_rejects_overlaps_and_gaps(start_frame):
    with pytest.raises(ValueError, match="contiguous"):
        TimelineV1((
            TimelineClip(HOOK, FIRST, 0, 1, 0, 40_000),
            TimelineClip(BODY, FIRST, start_frame, 1, 0, 40_000),
        ))


def test_decoder_rejects_duplicate_json_fields():
    encoded = TimelineV1([TimelineClip(HOOK, FIRST, 0, 1, 0, 40_000)]).to_json_bytes()

    with pytest.raises(ValueError, match="duplicate"):
        TimelineV1.from_json_bytes(
            encoded.replace(b'"frame_count":1', b'"frame_count":2,"frame_count":1')
        )
