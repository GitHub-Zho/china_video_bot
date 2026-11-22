"""Compile reviewed editorial targets into exact source cuts."""

from fractions import Fraction
from math import ceil, floor

from planning.models import EditPlanV1
from understanding import VideoUnderstandingV1, effective_segments

from .models import (
    FRAME_DURATION_US,
    FRAMES_PER_SECOND,
    MICROSECONDS_PER_SECOND,
    TimelineClip,
    TimelineV1,
)


def compile_timeline(
    plan: EditPlanV1,
    understanding: VideoUnderstandingV1,
    *,
    duration_us: int,
    container_duration_us: int,
) -> TimelineV1:
    """Build a source-only timeline, or fail without returning a partial cut."""
    if not isinstance(plan, EditPlanV1):
        raise ValueError("plan must be an EditPlanV1")
    if not isinstance(understanding, VideoUnderstandingV1):
        raise ValueError("understanding must be a VideoUnderstandingV1")
    for name, value in (
        ("duration_us", duration_us),
        ("container_duration_us", container_duration_us),
    ):
        if type(value) is not int or value <= 0:
            raise ValueError(f"{name} must be a positive integer")

    # Parsing the decimal text as a rational avoids binary-float error and
    # keeps rounding exact independently of the active Decimal context.
    understood_duration_us = (
        Fraction(str(understanding.source_duration_sec)) * MICROSECONDS_PER_SECOND
    )
    if abs(container_duration_us - understood_duration_us) > FRAME_DURATION_US:
        raise ValueError("container_duration_us differs from Understanding by more than one frame")

    segments = {segment.segment_id: segment for segment in effective_segments(understanding)}
    clips: list[TimelineClip] = []
    cumulative_frames = Fraction(0)
    start_frame = 0
    for scene in plan.effective_scenes():
        scene_label = f"scene {scene.scene_id}"
        if scene.media_strategy != "source":
            raise ValueError(f"{scene_label} uses unsupported {scene.media_strategy} media")
        cumulative_frames += Fraction(str(scene.target_duration_sec)) * FRAMES_PER_SECOND
        end_frame = floor(cumulative_frames + Fraction(1, 2))
        if end_frame == start_frame:
            raise ValueError(f"{scene_label} rounds to zero frames")

        for segment_id in scene.source_segment_ids:
            if segment_id not in segments:
                raise ValueError(f"{scene_label} references unresolved source segment {segment_id}")
        for segment_id in scene.source_segment_ids:
            if start_frame == end_frame:
                break
            segment = segments[segment_id]
            source_in_us = ceil(Fraction(str(segment.start_sec)) * MICROSECONDS_PER_SECOND)
            available_out_us = min(
                duration_us, floor(Fraction(str(segment.end_sec)) * MICROSECONDS_PER_SECOND)
            )
            available_frames = (available_out_us - source_in_us) // FRAME_DURATION_US
            count = min(available_frames, end_frame - start_frame)
            if count <= 0:
                continue
            clips.append(
                TimelineClip(
                    scene_id=scene.scene_id,
                    source_segment_id=segment_id,
                    start_frame=start_frame,
                    frame_count=count,
                    source_in_us=source_in_us,
                    source_out_us=source_in_us + count * FRAME_DURATION_US,
                )
            )
            start_frame += count
        if start_frame != end_frame:
            raise ValueError(
                f"{scene_label} has insufficient in-range source video "
                f"for {end_frame - start_frame} remaining frame(s)"
            )

    return TimelineV1(tuple(clips))
