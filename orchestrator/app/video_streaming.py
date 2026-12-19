"""Opt-in video profiles for one HLS playback session."""

from typing import Literal, NamedTuple

from app.media_probe import select_usable_video_stream
from fastapi import HTTPException

ADAPTIVE_VIDEO_PROFILE = "video-adaptive-v1"
VideoStreamingProfile = Literal["video-480p-v1", "video-720p-v1"]
MobileStreamingProfile = Literal["audio-96k-v1", "video-adaptive-v1"]


class VideoProfile(NamedTuple):
    long_edge: int
    short_edge: int
    target_bitrate: int
    max_bitrate: int
    audio_bitrate: int

    def scale_filter(self, width_limit: int, height_limit: int) -> str:
        # FFmpeg applies source rotation first. Compare display orientation,
        # not just coded orientation, and let scale preserve DAR via output SAR.
        wide = f"if(gte(dar,1),{self.long_edge},{self.short_edge})"
        tall = f"if(gte(dar,1),{self.short_edge},{self.long_edge})"
        return (
            f"scale=w='min(min(iw,{width_limit}),{wide})'"
            f":h='min(min(ih,{height_limit}),{tall})'"
            ":force_original_aspect_ratio=decrease:force_divisible_by=2"
        )


VIDEO_STREAMING_PROFILES: dict[str, VideoProfile] = {
    "video-480p-v1": VideoProfile(854, 480, 1_000_000, 1_250_000, 128_000),
    "video-720p-v1": VideoProfile(1280, 720, 2_000_000, 2_500_000, 128_000),
}
VIDEO_STREAMING_PROFILES[ADAPTIVE_VIDEO_PROFILE] = VIDEO_STREAMING_PROFILES[
    "video-720p-v1"
]
LOW_ADAPTIVE_RENDITION = VideoProfile(640, 360, 500_000, 625_000, 128_000)
ADAPTIVE_PLAYLIST = "adaptive.m3u8"
LOW_RENDITION_PREFIX = "low-"


def video_profile_error(code: str, message: str, status: int = 409) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def video_stream_index(source: dict) -> int:
    stream = (
        select_usable_video_stream(
            source.get("streams", []), source.get("durationSeconds")
        )
        or {}
    )
    index = stream.get("index")
    if (
        type(index) is not int
        or index < 0
        or any(
            type(stream.get(dimension)) is not int or stream[dimension] < 2
            for dimension in ("width", "height")
        )
    ):
        raise video_profile_error(
            "VIDEO_STREAMING_PROFILE_UNSUPPORTED_SOURCE",
            "This video profile requires a verified moving video stream.",
        )
    side_data = {
        str(value.get("side_data_type") or "").lower()
        for value in (stream.get("side_data_list") or [])
        if isinstance(value, dict)
    }
    if (
        stream.get("color_transfer") in {"smpte2084", "arib-std-b67"}
        or stream.get("codec_tag_string") in {"dvhe", "dvh1", "dvav", "dva1"}
        or any(
            name.startswith(("dovi", "dolby vision", "mastering display", "hdr"))
            for name in side_data
        )
    ):
        raise video_profile_error(
            "VIDEO_STREAMING_PROFILE_UNSUPPORTED_SOURCE",
            "This profile supports SDR video only. Choose Original for HDR.",
        )
    return index
