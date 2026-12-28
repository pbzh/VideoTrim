"""Shared fixtures: tiny clips made with ffmpeg, and a headless Qt application."""

import os
import shutil
import subprocess
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

import videotrim

FPS = 25
GOP = 50                        # a keyframe every 2 s
KEYFRAME_FPS = 24000 / 1001     # keyframes on times that do not fit in whole ms
KEYFRAME_GOP = 10


def ffmpeg(*args):
    subprocess.run([videotrim.FFMPEG, "-y", "-v", "error", *map(str, args)],
                   check=True, stdin=subprocess.DEVNULL)


def frame_hashes(path):
    """One hash per decoded video frame: equal hashes mean the same picture."""
    out = subprocess.run(
        [videotrim.FFMPEG, "-v", "error", "-i", str(path), "-map", "0:v:0",
         "-fps_mode", "passthrough", "-f", "framemd5", "-"],
        capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL).stdout
    return [line.split()[-1] for line in out.splitlines() if not line.startswith("#")]


def codecs(path):
    out = subprocess.run(
        [videotrim.FFPROBE, "-v", "error", "-show_entries", "stream=codec_name",
         "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout
    return out.split()


def duration(path):
    return videotrim.get_video_info(str(path))["duration_ms"] / 1000


def wait_until(condition, timeout=20):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        QTest.qWait(10)


@pytest.fixture(scope="session")
def media(tmp_path_factory) -> Path:
    """Folder of source clips. Tests that replace a source must copy it first."""
    d = tmp_path_factory.mktemp("media")
    x264 = ["-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-sc_threshold", "0"]
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=s=320x180:r={FPS}:d=8",
           "-f", "lavfi", "-i", "sine=d=8", *x264, "-g", GOP, "-c:a", "aac", d / "plain.mp4")
    ffmpeg("-i", d / "plain.mp4", "-vf", "tpad=start_duration=2:start_mode=clone",
           "-an", *x264, "-g", GOP, d / "frozen.mp4")
    ffmpeg("-t", "3", "-i", d / "plain.mp4", "-c", "copy", d / "short.mp4")

    for ext in ("mkv", "mov", "m4v", "3gp", "ts"):
        ffmpeg("-i", d / "plain.mp4", "-c", "copy", d / f"plain.{ext}")
    for ext, video, audio in (("webm", "libvpx", "libopus"), ("avi", "mpeg4", "mp3"),
                              ("wmv", "wmv2", "wmav2"), ("flv", "flv", "mp3"),
                              ("mpg", "mpeg2video", "mp2")):
        ffmpeg("-i", d / "plain.mp4", "-c:v", video, "-c:a", audio, "-ar",
               "48000" if ext == "webm" else "44100", d / f"plain.{ext}")

    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x180:r=24000/1001:d=4",
           *x264, "-g", KEYFRAME_GOP, d / "keyframes.mp4")
    for ext in ("mkv", "ts"):
        ffmpeg("-i", d / "keyframes.mp4", "-c", "copy", d / f"keyframes.{ext}")
    return d


@pytest.fixture(autouse=True)
def software_encoding(monkeypatch):
    """Same encoder on every machine, whatever GPU it has."""
    monkeypatch.setattr(videotrim, "available_encoders", list)


@pytest.fixture
def worker():
    return videotrim.FfmpegThread()


@pytest.fixture
def clip(media, tmp_path):
    """Copy a source clip somewhere it may be overwritten."""
    def copy(name, to=None):
        return Path(shutil.copy(media / name, tmp_path / (to or name)))
    return copy


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp, monkeypatch):
    """The main window, with every confirmation answered Yes."""
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *_: QMessageBox.StandardButton.Yes)
    w = videotrim.VideoTrim()
    wait_until(w.stop_all_btn.isEnabled)        # encoder tests finished
    yield w
    w.close()
