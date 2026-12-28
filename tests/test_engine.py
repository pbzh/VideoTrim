"""Trimming and freeze detection, checked against real ffmpeg output."""

import os
from pathlib import Path

import pytest

import videotrim
from conftest import (FPS, KEYFRAME_FPS, KEYFRAME_GOP, codecs, duration, ffmpeg,
                      frame_hashes)

ALL_FORMATS = ["mp4", "mkv", "mov", "m4v", "3gp", "ts", "webm", "avi", "wmv", "flv", "mpg"]


def trim(src, dst, start, end, worker, mode="smart"):
    return videotrim.trim_video(str(src), str(dst), start, end, mode, False, worker=worker)


# ---- Times ---------------------------------------------------------------

@pytest.mark.parametrize("text, ms", [
    ("00:00:00.000", 0), ("01:02:03.456", 3_723_456), ("00:00:01.5", 1500),
    ("00:00:01,25", 1250), ("1:2:3", -1), ("", -1), ("abc", -1),
])
def test_time_to_ms(text, ms):
    assert videotrim.time_to_ms(text) == ms


def test_ms_to_time_round_trip():
    assert videotrim.time_to_ms(videotrim.ms_to_time(3_723_456)) == 3_723_456


# ---- Smart mode ----------------------------------------------------------

@pytest.mark.parametrize("ext", ["mp4", "mkv", "ts"])
@pytest.mark.parametrize("n", [1, 2, 3, 5])
def test_smart_copy_starts_on_the_requested_keyframe(media, tmp_path, worker, ext, n):
    src, dst = media / f"keyframes.{ext}", tmp_path / f"out.{ext}"
    start = videotrim.seconds_to_time(n * KEYFRAME_GOP / KEYFRAME_FPS)

    ok, msg = trim(src, dst, start, "", worker)

    assert ok and "lossless copy" in msg
    assert frame_hashes(src).index(frame_hashes(dst)[0]) == n * KEYFRAME_GOP


@pytest.mark.parametrize("ext", ALL_FORMATS)
def test_smart_reencodes_between_keyframes_in_every_format(media, tmp_path, worker, ext):
    dst = tmp_path / f"out.{ext}"

    ok, msg = trim(media / f"plain.{ext}", dst, "00:00:03.100", "00:00:05.000", worker)

    assert ok, msg
    assert "re-encoded" in msg
    assert duration(dst) == pytest.approx(1.9, abs=0.15)


@pytest.mark.parametrize("ext, start", [("mp4", 4.52), ("mkv", 6.2), ("ts", 4.52), ("mpg", 6.2)])
def test_exact_cut_with_coarse_seek_keeps_the_same_frames(
        media, tmp_path, monkeypatch, ext, start):
    monkeypatch.setattr(videotrim, "_SEEK_MARGIN", 2.5)     # so an 8 s clip uses the seek
    src = str(media / f"plain.{ext}")
    args, _ = videotrim.build_trim_args(
        src, "out.mp4", videotrim.seconds_to_time(start), "", "libx264")
    before, after = args[1:args.index("-i")], args[args.index("-i") + 2:args.index("-map")]

    assert (float(before[1]) > 0) == (ext in ("mp4", "mkv"))
    cut, reference = tmp_path / "cut.nut", tmp_path / "reference.nut"
    ffmpeg(*before, "-i", src, *after, "-map", "0:v:0", "-fps_mode", "passthrough",
           "-c:v", "ffv1", cut)
    ffmpeg("-i", src, "-ss", start, "-map", "0:v:0", "-fps_mode", "passthrough",
           "-c:v", "ffv1", reference)
    assert frame_hashes(cut) == frame_hashes(reference)
    assert len(frame_hashes(cut)) >= (8 - start) * FPS - 2


# ---- Encoders ------------------------------------------------------------

def test_encoder_listed_but_not_working_is_hidden(monkeypatch):
    monkeypatch.undo()          # the real available_encoders
    monkeypatch.setattr(videotrim, "_HW_ENCODERS",
                        [("Works", "libx264", ""), ("Broken", "mpeg4", "")])
    monkeypatch.setattr(videotrim, "quality_args",
                        lambda enc: ["-no_such_option", "1"] if enc == "mpeg4" else [])
    videotrim.available_encoders.cache_clear()
    try:
        assert [e["encoder"] for e in videotrim.available_encoders()] == ["libx264"]
    finally:
        videotrim.available_encoders.cache_clear()


def test_smart_prefers_a_working_h264_hardware_encoder(monkeypatch):
    monkeypatch.setattr(videotrim, "available_encoders",
                        lambda: [{"encoder": "hevc_amf"}, {"encoder": "h264_amf"}])
    assert videotrim.smart_fallback_encoder(".mp4") == "h264_amf"
    assert videotrim.smart_fallback_encoder(".webm") == "libvpx-vp9"


def test_smart_falls_back_to_software():
    assert videotrim.smart_fallback_encoder(".mp4") == "libx264"


# ---- Awkward inputs ------------------------------------------------------

def test_cover_art_does_not_break_a_reencode(media, tmp_path, worker):
    src, cover = tmp_path / "cover.mp4", tmp_path / "cover.jpg"
    ffmpeg("-i", media / "plain.mp4", "-frames:v", "1", cover)
    ffmpeg("-i", media / "plain.mp4", "-i", cover, "-map", "0", "-map", "1",
           "-c", "copy", "-disposition:v:1", "attached_pic", src)
    ok, msg = trim(src, tmp_path / "out.mp4", "00:00:02.100", "00:00:04.000", worker)
    assert ok, msg


def test_timecode_track_does_not_break_a_copy_to_mp4(media, tmp_path, worker):
    src = tmp_path / "timecode.mov"
    ffmpeg("-i", media / "plain.mp4", "-c", "copy", "-timecode", "01:00:00:00", src)
    ok, msg = trim(src, tmp_path / "out.mp4", "00:00:02.000", "00:00:04.000", worker, "copy")
    assert ok, msg


def test_subtitles_are_copied_not_converted(media, tmp_path, worker):
    srt, src, dst = tmp_path / "s.srt", tmp_path / "subs.mkv", tmp_path / "out.mkv"
    srt.write_text("1\n00:00:03,000 --> 00:00:04,000\nhello\n")
    ffmpeg("-i", media / "plain.mkv", "-i", srt, "-map", "0", "-map", "1", "-c", "copy", src)
    ok, msg = trim(src, dst, "00:00:02.100", "00:00:05.000", worker)
    assert ok, msg
    assert "subrip" in codecs(dst)


def test_metadata_that_is_not_utf8(media, tmp_path, worker):
    src = tmp_path / "latin1.avi"
    ffmpeg("-i", media / "plain.avi", "-c", "copy", "-metadata", "title=cafX", src)
    src.write_bytes(src.read_bytes().replace(b"cafX", b"caf\xe9"))
    ok, msg = trim(src, tmp_path / "out.avi", "00:00:02.100", "00:00:04.000", worker)
    assert ok, msg


# ---- Never damage an existing file --------------------------------------

def test_failed_trim_keeps_the_existing_output(media, tmp_path, worker):
    dst = tmp_path / "out.mp4"
    dst.write_text("precious")
    ok, _ = trim(media / "plain.mp4", dst, "00:00:01.000", "", worker, "no_such_encoder")
    assert not ok
    assert dst.read_text() == "precious"
    assert os.listdir(tmp_path) == ["out.mp4"]


def test_output_that_is_the_input_under_another_name_is_refused(clip, tmp_path, worker):
    src = clip("plain.mp4")
    alias = tmp_path / "alias.mp4"
    os.link(src, alias)
    ok, msg = trim(src, alias, "00:00:01.000", "", worker, "copy")
    assert not ok and "Output equals input" in msg


@pytest.mark.parametrize("when", ["before ffmpeg starts", "while ffmpeg runs"])
def test_cancelled_trim_leaves_the_source_alone(clip, tmp_path, worker, monkeypatch, when):
    src = clip("plain.mp4")
    if when == "before ffmpeg starts":
        monkeypatch.setattr(videotrim, "copy_seek_point", lambda *_: worker.cancel())
    else:
        track = worker.track
        monkeypatch.setattr(worker, "track", lambda p: (track(p), worker.cancel()))

    ok, msg = videotrim.trim_video(str(src), "", "00:00:03.100", "", "smart", True, worker)

    assert (ok, msg) == (False, "Stopped")
    assert all(p.returncode != 0 for p in worker._procs)    # killed, not run to the end
    assert duration(src) == pytest.approx(8, abs=0.1)
    assert os.listdir(tmp_path) == ["plain.mp4"]


# ---- Processes -----------------------------------------------------------

def test_missing_ffmpeg_is_reported_not_raised(media, monkeypatch):
    monkeypatch.setattr(videotrim, "FFPROBE", "no-such-ffprobe")
    assert "ffprobe failed" in videotrim.get_video_info(str(media / "plain.mp4"))["error"]


def test_child_processes_cannot_read_our_stdin(monkeypatch):
    seen = {}
    monkeypatch.setattr(videotrim.subprocess, "Popen",
                        lambda args, **kw: seen.update(kw) or object())
    videotrim._release(videotrim.spawn(["ffmpeg"]))
    assert seen["stdin"] == videotrim.subprocess.DEVNULL


# ---- Freeze detection ----------------------------------------------------

def test_detect_finds_the_end_of_a_frozen_intro(media, worker):
    found = videotrim.detect_first_change(str(media / "frozen.mp4"), worker)
    assert videotrim.time_to_seconds(found) == pytest.approx(2, abs=0.15)


def test_no_intro_is_decided_without_decoding_the_whole_file(media, worker, monkeypatch):
    pts, frames = videotrim._PTS_RE, []

    class RecordingRegex:
        def search(self, line):
            if m := pts.search(line):
                frames.append(m)
            return m

    monkeypatch.setattr(videotrim, "_PTS_RE", RecordingRegex())
    freeze = videotrim.find_intro_freeze(str(media / "plain.mp4"), worker, "test")
    assert freeze == (False, None, False)
    assert 0 < len(frames) <= 2 * FPS            # stopped by 2 s of an 8 s clip


def test_freeze_shorter_than_a_second_is_ignored(media, tmp_path, worker):
    src = tmp_path / "blink.mp4"
    ffmpeg("-i", media / "plain.mp4", "-vf", "tpad=start_duration=0.6:start_mode=clone",
           "-an", src)
    assert videotrim.detect_first_change(str(src), worker) == ""


def test_still_frozen_at_the_end_of_the_window(media, worker):
    freeze = videotrim.find_intro_freeze(str(media / "frozen.mp4"), worker, "test", 1.5)
    assert freeze == (True, None, False)


def test_unreadable_file_is_a_failure_not_no_freeze(tmp_path, worker):
    bad = tmp_path / "freeze.mp4"
    bad.write_text("not a video")
    assert videotrim.find_intro_freeze(str(bad), worker, "test").failed


@pytest.mark.parametrize("folder", [".", "ffmpeg-bin"], ids=["windows", "macos"])
def test_bundled_ffmpeg_wins_over_path(tmp_path, monkeypatch, folder):
    tool = tmp_path / folder / ("ffmpeg" + videotrim._EXE)
    tool.parent.mkdir(exist_ok=True)
    tool.touch()
    monkeypatch.setattr(videotrim.sys, "_MEIPASS", str(tmp_path), raising=False)
    assert Path(videotrim.find_tool("ffmpeg")) == tool
