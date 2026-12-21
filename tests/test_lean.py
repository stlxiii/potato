"""Skip lean videos: a video whose bitrate is already low for its size is left alone before it's
copied to the work folder."""
import pytest

import media
import worker
from conftest import digest


def info(width=1920, height=1080, video_rate=None, tags=None, total=None, size=None, seconds=100.0, audio=()):
    video = {"index": 0, "codec_type": "video", "codec_name": "h264", "width": width, "height": height}
    if video_rate is not None:
        video["bit_rate"] = str(video_rate)
    if tags:
        video["tags"] = tags
    streams = [video] + [{"index": i + 1, "codec_type": "audio", "bit_rate": str(rate)} for i, rate in enumerate(audio)]
    form = {"duration": str(seconds)}
    if total is not None:
        form["bit_rate"] = str(total)
    if size is not None:
        form["size"] = str(size)
    return {"streams": streams, "format": form}


X265 = {"codec": "x265", "height": 0, "skip_same": True}


def test_bitrate_from_the_stream_from_mkv_tags_or_from_the_file():
    assert media.video_bitrate(info(video_rate=2_000_000)) == 2_000_000
    assert media.video_bitrate(info(tags={"BPS": "1500000"})) == 1_500_000
    assert media.video_bitrate(info(tags={"BPS-eng": "1200000"})) == 1_200_000
    # The whole file less the audio.
    assert media.video_bitrate(info(total=3_000_000, audio=[640_000])) == 2_360_000
    # Only a size: 25 MB over 100 s is 2 Mb/s.
    assert media.video_bitrate(info(size=25_000_000)) == 2_000_000
    assert media.video_bitrate(info()) == 0


@pytest.mark.parametrize("width, height, floor", [(1920, 1080, 1.5e6), (3840, 2160, 6e6), (1280, 720, 1.5e6 * 4 / 9)])
def test_the_floor_scales_with_the_size(width, height, floor):
    assert media.lean_floor({"width": width, "height": height}, 1.5) == pytest.approx(floor)


def test_lean_video_is_skipped_and_others_are_not():
    assert "already lean" in media.skip_reason(info(video_rate=1_000_000), X265, 1.5)
    assert media.skip_reason(info(video_rate=2_000_000), X265, 1.5) is None
    assert "already lean" in media.skip_reason(info(3840, 2160, video_rate=5_000_000), X265, 1.5)
    assert media.skip_reason(info(3840, 2160, video_rate=7_000_000), X265, 1.5) is None


def test_off_or_unknown_bitrate_never_skips():
    assert media.skip_reason(info(video_rate=1), X265, 0) is None
    assert media.skip_reason(info(), X265, 50) is None


def test_a_preset_that_lowers_the_resolution_still_shrinks_lean_videos():
    to_720p = {**X265, "height": 720}
    assert media.skip_reason(info(video_rate=1_000_000), to_720p, 1.5) is None
    # Already at 720p or below: nothing is scaled down, so the skip applies.
    assert "already lean" in media.skip_reason(info(1280, 720, video_rate=300_000), to_720p, 1.5)


def test_lean_video_is_left_alone_without_being_copied(potato, clips, monkeypatch):
    monkeypatch.setenv("POTATO_SHRINK_LEAN_MBPS", "50")

    def no_copy(*args, **kwargs):
        raise AssertionError("a lean video must not be copied to the work folder")

    monkeypatch.setattr(worker, "copy_file", no_copy)
    src = potato.add(clips.lean, "Lean.mkv")
    before = digest(src)

    row = potato.shrink("Lean.mkv")

    assert row["status"] == "skipped"
    assert "already lean" in row["note"]
    assert digest(src) == before
    assert potato.leftovers() == []


def test_with_the_skip_off_the_same_video_is_tried(potato, clips):
    potato.add(clips.lean, "Lean.mkv")
    row = potato.shrink("Lean.mkv")
    assert "already lean" not in (row["note"] or "")
