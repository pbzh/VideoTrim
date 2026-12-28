"""The main window and scan dialog, driven headless."""

import time

import pytest
from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QFileDialog

import videotrim
from conftest import duration, wait_until


@pytest.fixture
def scan_dialog(window):
    """Open a results dialog that lists the given files as having a 2 s frozen intro."""
    def make(*paths):
        rows = [{"file": p.name, "path": str(p), "frozen": True, "error": "",
                 "first_change": "00:00:02.000", "freeze_sec": 2.0} for p in paths]
        dialog = videotrim.ScanDialog(rows, 10.0, window)
        dialog.show()
        return dialog
    return make


def run_batch(dialog):
    dialog._start_batch()
    wait_until(lambda: dialog.batch is None)


# ---- Loading -------------------------------------------------------------

def test_loading_another_file_resets_the_range(window, media):
    window.load_video(str(media / "short.mp4"))
    window.start_in.setText("00:00:01.000")
    window.load_video(str(media / "plain.mp4"))
    QTest.qWait(200)            # let the player report its own duration
    assert window.start_in.text() == "00:00:00.000"
    assert videotrim.time_to_ms(window.end_in.text()) == pytest.approx(8000, abs=100)


def test_end_is_set_when_the_preview_cannot_play_the_file(window, media, monkeypatch):
    monkeypatch.setattr(window.player, "setSource", lambda _url: None)
    window.load_video(str(media / "plain.mkv"))
    assert videotrim.time_to_ms(window.end_in.text()) == pytest.approx(8000, abs=100)


def test_window_opens_without_ffmpeg(window, monkeypatch):
    monkeypatch.undo()
    videotrim.available_encoders.cache_clear()
    monkeypatch.setattr(videotrim, "FFMPEG", "no-such-ffmpeg")
    w = videotrim.VideoTrim()
    wait_until(w.stop_all_btn.isEnabled)
    assert w.combo.count() == 2             # Smart and Stream Copy
    w.close()
    videotrim.available_encoders.cache_clear()


# ---- Trim ----------------------------------------------------------------

def test_overwrite_releases_the_preview_then_reloads_the_result(window, clip):
    src = clip("plain.mp4")
    window.load_video(str(src))
    window.start_in.setText("00:00:04.000")
    window.overwrite.setChecked(True)
    window._trim()
    assert window.player.source().isEmpty()
    wait_until(window.trim_btn.isEnabled)
    assert "Replaced source" in window.status.text()
    assert window.player.source() == QUrl.fromLocalFile(str(src))
    assert window.start_in.text() == "00:00:00.000"
    assert videotrim.time_to_ms(window.end_in.text()) == pytest.approx(4000, abs=150)


def test_stop_all_during_the_keyframe_check_keeps_the_source(window, clip, monkeypatch):
    src = clip("plain.mp4")
    window.load_video(str(src))
    window.start_in.setText("00:00:04.000")
    window.overwrite.setChecked(True)
    probe = videotrim.copy_seek_point
    monkeypatch.setattr(videotrim, "copy_seek_point",
                        lambda *a: (time.sleep(0.3), probe(*a))[1])
    window._trim()
    QTest.qWait(100)
    window._stop_all()
    assert not window.trim_btn.isEnabled()      # still winding down
    wait_until(window.trim_btn.isEnabled)
    assert window.status.text() == "Stopped"
    assert duration(src) == pytest.approx(8, abs=0.1)


def test_closing_the_window_ends_a_running_trim(window, media, tmp_path, monkeypatch):
    monkeypatch.setattr(videotrim, "quality_args",
                        lambda _enc: ["-preset", "placebo", "-vf", "scale=3840:2160"])
    window.load_video(str(media / "plain.mp4"))
    window.output_path.setText(str(tmp_path / "out.mp4"))
    window.start_in.setText("00:00:00.100")
    window._trim()
    wait_until(lambda: window.trim_thread._procs)
    window.close()
    assert not window.trim_thread.isRunning()
    assert list(tmp_path.iterdir()) == []


# ---- Detect --------------------------------------------------------------

def test_detect_sets_the_start(window, media):
    window.load_video(str(media / "frozen.mp4"))
    window._detect_start()
    wait_until(window.detect_btn.isEnabled)
    assert videotrim.time_to_ms(window.start_in.text()) == pytest.approx(2000, abs=150)


def test_detect_result_is_not_applied_to_a_file_opened_meanwhile(window, media, monkeypatch):
    detect = videotrim.detect_first_change
    monkeypatch.setattr(videotrim, "detect_first_change",
                        lambda *a: (detect(*a), time.sleep(0.3))[0])
    window.load_video(str(media / "frozen.mp4"))
    window._detect_start()
    window.load_video(str(media / "plain.mp4"))
    wait_until(lambda: window.detect_btn.text() == "Detect Start")
    assert window.start_in.text() == "00:00:00.000"


# ---- Folder scan and batch ----------------------------------------------

def test_trimmed_file_cannot_be_trimmed_twice(scan_dialog, clip):
    src = clip("frozen.mp4")
    dialog = scan_dialog(src)
    run_batch(dialog)
    after_first = duration(src)
    assert after_first == pytest.approx(8, abs=0.1)
    assert not dialog.trim_btn.isEnabled()
    run_batch(dialog)
    assert duration(src) == after_first


def test_escape_stops_the_batch_and_keeps_the_dialog_open(scan_dialog, clip):
    files = [clip("frozen.mp4", f"{i}.mp4") for i in range(4)]
    dialog = scan_dialog(*files)
    dialog._start_batch()
    wait_until(lambda: dialog.trimmed)
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert dialog.isVisible()
    wait_until(lambda: dialog.batch is None)
    untouched = [f for f in files if duration(f) == pytest.approx(10, abs=0.1)]
    assert len(untouched) == 4 - len(dialog.trimmed) > 0
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible()


def test_scan_classifies_files_and_batch_reloads_the_open_one(
        window, clip, tmp_path, monkeypatch):
    src = clip("frozen.mp4")
    clip("plain.mp4")
    (tmp_path / "broken.mp4").write_text("not a video")
    (tmp_path / "notes.txt").write_text("ignored")
    window.load_video(str(src))
    seen = {}

    def use_dialog(dialog):
        seen["released"] = window.player.source().isEmpty()
        seen["rows"] = {r["file"]: (r["frozen"], r["error"]) for r in dialog.rows}
        run_batch(dialog)

    monkeypatch.setattr(videotrim.ScanDialog, "exec", use_dialog)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(tmp_path))
    window._scan_folder()
    wait_until(lambda: "rows" in seen and window.player.source().isValid())

    assert seen["released"]
    assert seen["rows"] == {"frozen.mp4": (True, ""), "plain.mp4": (False, ""),
                            "broken.mp4": (False, "probe failed")}
    assert videotrim.time_to_ms(window.end_in.text()) == pytest.approx(8000, abs=150)


def test_unreadable_folder_is_shown_as_an_error(window, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(videotrim.ScanDialog, "exec", lambda d: seen.extend(d.rows))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                        lambda *_: str(tmp_path / "gone"))
    window._scan_folder()
    wait_until(lambda: seen)
    assert seen[0]["error"]
