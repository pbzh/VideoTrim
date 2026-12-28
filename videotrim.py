#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 pbzh
"""VideoTrim — a simple, fast video trimmer for macOS and Windows.

Minimal-quality-loss trimming built on ffmpeg:
  * Smart mode      — lossless stream-copy when the cut is on a keyframe,
                      otherwise a frame-accurate near-lossless re-encode.
  * Stream Copy     — instant, lossless, keyframe-aligned.
  * Hardware        — H.264 / HEVC / AV1 re-encode, frame-accurate, near-lossless.

Hardware encoders are auto-detected per machine: Apple VideoToolbox on macOS,
AMD AMF on Windows (software x264 is the fallback).

Extras:
  * Detect Start    — find the first real frame change (skip a frozen intro).
  * Overwrite source — replace the opened file with the trimmed result.
  * Folder Freeze Scan — check every video in a folder for a frozen intro,
                      show a table, and batch-trim the selected files in place.
  * ffmpeg log window (View menu) and a global Stop All button.

Cross-platform (macOS / Windows). Needs ffmpeg and ffprobe on PATH, or bundled
alongside the executable (see build-macos.sh / build-windows.ps1).
"""

from __future__ import annotations

import os
import re
import sys
import json
import time
import shlex
import shutil
import threading
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from concurrent.futures import ThreadPoolExecutor, as_completed

from PyQt6.QtCore import Qt, QUrl, QThread, pyqtSignal, QObject
from PyQt6.QtGui import QColor, QAction, QIcon
from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
from PyQt6.QtMultimediaWidgets import QVideoWidget
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QDialog, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QComboBox, QCheckBox,
    QSlider, QSpinBox, QFileDialog, QMessageBox, QPlainTextEdit, QFrame,
    QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView, QSizePolicy,
)

# --------------------------------------------------------------------------
# Tool resolution — cross-platform; prefer a bundled ffmpeg, else PATH.
# --------------------------------------------------------------------------

IS_WIN = os.name == "nt"
_EXE = ".exe" if IS_WIN else ""

# Suppress console-window flashes for every ffmpeg spawn on Windows.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WIN else 0

if IS_WIN:
    EXTRA_PATHS = [
        r"C:\ffmpeg\bin",
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "ffmpeg", "bin"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links"),
    ]
else:
    EXTRA_PATHS = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]

VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".ts", ".flv",
    ".wmv", ".webm", ".m4v", ".mpg", ".mpeg", ".3gp",
}
# Formats the Qt preview backend can usually decode; others still trim via ffmpeg.
PREVIEWABLE = {".mp4", ".m4v", ".mov"}


def _app_dir() -> Path:
    # PyInstaller onefile unpacks to _MEIPASS; onedir puts binaries beside exe.
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def icon_path() -> str:
    """Path to the bundled app icon, or "" when running from a bare checkout."""
    bases = [_app_dir(), Path(getattr(sys, "_MEIPASS", _app_dir()))]
    if not getattr(sys, "frozen", False):
        bases.append(Path(__file__).resolve().parent / "assets")
    else:
        bases.append(_app_dir() / "_internal")     # PyInstaller 6.x onedir
    for base in bases:
        for name in ("icon.png", "icon.ico"):
            cand = base / name
            if cand.is_file():
                return str(cand)
    return ""


def find_tool(base_name: str) -> str:
    name = base_name + _EXE
    bundle = Path(getattr(sys, "_MEIPASS", _app_dir()))
    for base in (_app_dir(), bundle, bundle / "ffmpeg-bin"):    # last: macOS app
        cand = base / name
        if cand.exists():
            return str(cand)
    which = shutil.which(name) or shutil.which(base_name)
    if which:
        return which
    for d in EXTRA_PATHS:
        if not d:
            continue
        cand = Path(d) / name
        if cand.exists():
            return str(cand)
    return name


FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


# --------------------------------------------------------------------------
# ffmpeg log bus — thread-safe; worker threads emit, the log window displays.
# --------------------------------------------------------------------------

class LogBus(QObject):
    line = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.enabled = False
        self._buf: list[str] = []
        self._lock = threading.Lock()

    def log(self, msg: str):
        if not self.enabled:
            return
        text = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self._lock:
            self._buf.append(text)
            if len(self._buf) > 5000:
                del self._buf[:1000]
        self.line.emit(text)

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self._buf)


LOGBUS: "LogBus | None" = None


def log(msg: str) -> None:
    if LOGBUS is not None:
        LOGBUS.log(msg)


def log_cmd(label: str, args: list[str]) -> None:
    if LOGBUS is None or not LOGBUS.enabled or not args:
        return
    cmd = os.path.basename(args[0]) + " " + " ".join(shlex.quote(a) for a in args[1:])
    log(f"$ [{label}] {cmd}")


def log_file(action: str, path: str) -> None:
    """Log a one-line summary of the file about to be processed."""
    if LOGBUS is None or not LOGBUS.enabled:
        return
    info = _probe(path)
    base = os.path.basename(path)
    if info.get("error"):
        log(f"• {action}: {base} — {info['error']}")
        return
    try:
        size_mb = os.path.getsize(path) / (1024 * 1024)
    except OSError:
        size_mb = 0.0
    log(f"• {action}: {base} — {info['vcodec'] or '?'} "
        f"{info['w']}x{info['h']} {info['fps']:.3g}fps "
        f"{seconds_to_time(info['duration_ms'] / 1000)} {size_mb:.1f}MB")


# --------------------------------------------------------------------------
# Process registry — lets a single Stop cancel every running ffmpeg.
# --------------------------------------------------------------------------

_PROCS: set[subprocess.Popen] = set()
_PROCS_LOCK = threading.Lock()
_WORKERS: set = set()               # QThreads exposing .cancel()
_WORKERS_LOCK = threading.Lock()


def spawn(args: list[str], **kw) -> subprocess.Popen:
    """Start a tracked subprocess so Stop All can kill it.

    ffmpeg prints UTF-8 plus raw metadata bytes, so never decode with the locale
    codec. stdin is closed because ffmpeg treats a typed "q" as "quit, success".
    """
    kw.setdefault("stdin", subprocess.DEVNULL)
    kw.setdefault("encoding", "utf-8")
    kw.setdefault("errors", "replace")
    if _NO_WINDOW:
        kw.setdefault("creationflags", _NO_WINDOW)
    p = subprocess.Popen(args, **kw)
    with _PROCS_LOCK:
        _PROCS.add(p)
    return p


def _release(p: subprocess.Popen) -> None:
    with _PROCS_LOCK:
        _PROCS.discard(p)


def register_worker(w) -> None:
    with _WORKERS_LOCK:
        _WORKERS.add(w)


def unregister_worker(w) -> None:
    with _WORKERS_LOCK:
        _WORKERS.discard(w)


def stop_all() -> int:
    """Cancel every tracked worker and kill every running ffmpeg. Returns kills."""
    with _PROCS_LOCK:
        procs = list(_PROCS)
    with _WORKERS_LOCK:
        workers = list(_WORKERS)
    for w in workers:
        try:
            w.cancel()
        except Exception:
            pass
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass
    if procs:
        log(f"■ Stop All — killed {len(procs)} ffmpeg process(es)")
    return len(procs)


def run(args: list[str], timeout: float | None = None,
        label: str = "cmd") -> subprocess.CompletedProcess:
    """Run a tracked command, capturing text output; failure is a non-zero returncode."""
    log_cmd(label, args)
    try:
        p = spawn(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:                # ffmpeg/ffprobe not installed
        return subprocess.CompletedProcess(args, 127, "", str(e))
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
    finally:
        _release(p)
    return subprocess.CompletedProcess(args, p.returncode or 0, out, err)


# --------------------------------------------------------------------------
# Time helpers (millisecond precision, HH:MM:SS.mmm)
# --------------------------------------------------------------------------

_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})(?:[.,](\d{1,3}))?$")


def ms_to_time(ms: int) -> str:
    ms = max(0, int(round(ms)))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, msec = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{msec:03d}"


def time_to_ms(text: str) -> int:
    m = _TIME_RE.match(text.strip())
    if not m:
        return -1
    msec = int((m.group(4) or "0").ljust(3, "0")) if m.group(4) else 0
    return int(m.group(1)) * 3_600_000 + int(m.group(2)) * 60_000 + int(m.group(3)) * 1000 + msec


def seconds_to_time(sec: float) -> str:
    return ms_to_time(int(round(max(0.0, sec) * 1000)))


def time_to_seconds(text: str) -> float | None:
    parts = text.strip().split(":")
    try:
        secs = 0.0
        for p in parts:
            secs = secs * 60 + float(p)
        return secs
    except ValueError:
        return None


# --------------------------------------------------------------------------
# ffprobe / encoder helpers
# --------------------------------------------------------------------------

def _probe(path: str) -> dict:
    cp = run([FFPROBE, "-v", "quiet", "-print_format", "json",
              "-show_streams", "-show_format", path], label="probe")
    if cp.returncode != 0 or not cp.stdout:
        return {"error": "ffprobe failed — is ffmpeg installed?"}
    try:
        data = json.loads(cp.stdout)
    except json.JSONDecodeError:
        return {"error": "could not parse ffprobe output"}

    fmt = data.get("format") or {}
    info: dict = {
        "format": fmt.get("format_name", ""),
        "vcodec": "", "acodec": "", "duration_ms": 0, "fps": 0.0, "w": 0, "h": 0,
    }
    try:
        info["duration_ms"] = int(float(fmt.get("duration", 0)) * 1000)
    except (TypeError, ValueError):
        pass

    for st in data.get("streams", []):
        kind = st.get("codec_type")
        if kind == "video" and not info["vcodec"]:
            info["vcodec"] = st.get("codec_name", "")
            info["w"] = st.get("width", 0) or 0
            info["h"] = st.get("height", 0) or 0
            r = st.get("r_frame_rate", "")
            if "/" in r:
                num, den = r.split("/", 1)
                try:
                    n, d = float(num), float(den)
                    if n > 0 and d > 0:
                        info["fps"] = n / d
                except ValueError:
                    pass
        elif kind == "audio" and not info["acodec"]:
            info["acodec"] = st.get("codec_name", "")

    if not info["vcodec"]:
        return {"error": "no video stream found"}
    return info


def get_video_info(path: str) -> dict:
    return _probe(path)


# (label, encoder, hint) — availability-filtered per machine at runtime.
_HW_ENCODERS = [
    ("H.264 (VideoToolbox)", "h264_videotoolbox",
     "Apple hardware H.264 — frame-accurate, fast"),
    ("HEVC (VideoToolbox)", "hevc_videotoolbox",
     "Apple hardware HEVC — smaller files"),
    ("H.264 (AMD AMF)", "h264_amf",
     "AMD hardware H.264 (Windows) — frame-accurate, fast"),
    ("HEVC (AMD AMF)", "hevc_amf",
     "AMD hardware HEVC (Windows) — smaller files"),
    ("AV1 (AMD AMF)", "av1_amf",
     "AMD hardware AV1 (RDNA3+, Windows) — best compression"),
]


def _encoder_works(encoder: str) -> bool:
    """Encode a few blank frames: the only reliable test for GPU and driver support."""
    cp = run([FFMPEG, "-hide_banner", "-v", "error",
              "-f", "lavfi", "-i", "color=s=640x480:r=30", "-frames:v", "5",
              "-c:v", encoder, *quality_args(encoder), "-f", "null", "-"],
             timeout=15, label="encoder test")
    return cp.returncode == 0


@lru_cache(maxsize=1)
def available_encoders() -> list[dict]:
    """Hardware encoders that work on this machine.

    `ffmpeg -encoders` lists what the build was compiled with, not what the GPU
    supports, so every listed encoder is also tried.
    """
    listed = run([FFMPEG, "-hide_banner", "-encoders"], label="encoders").stdout
    candidates = [e for e in _HW_ENCODERS if e[1] in listed]
    with ThreadPoolExecutor(max_workers=len(_HW_ENCODERS)) as ex:
        works = list(ex.map(_encoder_works, [enc for (_, enc, _) in candidates]))
    return [{"label": lbl, "encoder": enc, "hint": hint}
            for (lbl, enc, hint), ok in zip(candidates, works) if ok]


def quality_args(encoder: str) -> list[str]:
    if "videotoolbox" in encoder:
        return ["-q:v", "80"]           # 1-100, higher = better; ~visually lossless
    if "amf" in encoder:                # AMD: constant-QP, lower = better; no qp_b (av1)
        return ["-rc", "cqp", "-qp_i", "16", "-qp_p", "16", "-quality", "quality"]
    if "libx26" in encoder:
        return ["-crf", "16", "-preset", "medium"]
    if "libvpx" in encoder:             # constant quality, lower = better
        return ["-crf", "18", "-b:v", "0", "-row-mt", "1", "-cpu-used", "4"]
    return []


def audio_args(suffix: str) -> list[str]:
    """Audio encoder for a re-encode; WebM and MPEG-PS cannot hold AAC."""
    if suffix == ".webm":
        return ["-c:a", "libopus", "-b:a", "192k"]
    if suffix in (".mpg", ".mpeg"):
        return ["-c:a", "ac3", "-b:a", "448k"]
    return ["-c:a", "aac", "-b:a", "192k"]


def smart_fallback_encoder(suffix: str) -> str:
    """Best encoder on this machine for a frame-accurate re-encode into `suffix`."""
    if suffix == ".webm":               # WebM cannot hold H.264
        return "libvpx-vp9"
    for e in available_encoders():
        if e["encoder"].startswith("h264_"):
            return e["encoder"]
    return "libx264"


_TB_RE = re.compile(r"^#tb 0: (\d+)/(\d+)", re.M)
_PKT_RE = re.compile(r"^0,\s*-?\d+,\s*(-?\d+)", re.M)      # stream, dts, pts


def _copy_start(path: str, seek: float) -> float | None:
    """Time of the first video packet ffmpeg emits when stream-copying from `seek`."""
    cp = run([FFMPEG, "-hide_banner", "-v", "error", "-ss", f"{seek:.3f}", "-i", path,
              "-map", "0:v:0", "-c", "copy", "-frames:v", "1", "-f", "framecrc", "-"],
             label="keyframe")
    timebase = _TB_RE.search(cp.stdout)
    packet = _PKT_RE.search(cp.stdout)
    if not timebase or not packet:
        return None
    return seek + int(packet.group(1)) * int(timebase.group(1)) / int(timebase.group(2))


# A copy starts at the last keyframe before the seek point, so a seek aimed right at
# a keyframe can fall one GOP short: times are rounded to 1 ms, and ffmpeg seeks
# 130 ms early in containers that index by dts (MKV). Aim slightly past it as well.
_SEEK_NUDGES = (0.0, 0.010, 0.145)
_KEYFRAME_TOLERANCE = 0.010


def copy_seek_point(path: str, start_time: str) -> str | None:
    """The -ss value that makes a stream copy begin at start_time, else None."""
    start = time_to_seconds(start_time)
    if start is None:
        return None
    for nudge in _SEEK_NUDGES:
        first = _copy_start(path, start + nudge)
        if first is not None and abs(first - start) <= _KEYFRAME_TOLERANCE:
            return seconds_to_time(start + nudge)
    return None


# --------------------------------------------------------------------------
# Freeze detection
# --------------------------------------------------------------------------

_FS_RE = re.compile(r"freeze_start:\s*([\d.]+)")
_FE_RE = re.compile(r"freeze_end:\s*([\d.]+)")
_PTS_RE = re.compile(r"pts_time:\s*([\d.]+)")

_INTRO_LATEST_START = 0.5       # a freeze that begins later is not an intro
_FREEZE_MIN = 1.0               # seconds; shorter freezes are ignored


class IntroFreeze(NamedTuple):
    frozen: bool
    end: float | None           # None: still frozen where decoding stopped
    failed: bool                # ffmpeg could not read the file


def find_intro_freeze(path: str, worker: FfmpegThread, label: str,
                      window: float | None = None) -> IntroFreeze:
    """Look for a frozen intro, decoding no further than needed (at most `window` s).

    showinfo prints each frame's time after freezedetect has seen it, so once a frame
    past the last possible detection arrives without a freeze, there is no intro.
    """
    limit = ["-t", f"{window:.3f}"] if window else []
    args = [FFMPEG, "-hide_banner", "-i", path, *limit,
            "-vf", f"freezedetect=n=-40dB:d={_FREEZE_MIN},showinfo=checksum=0",
            "-map", "0:v:0", "-f", "null", "-"]
    log_cmd(label, args)
    proc = spawn(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    worker.track(proc)
    frozen = False
    try:
        for line in proc.stderr:
            if m := _FS_RE.search(line):
                frozen = frozen or float(m.group(1)) < _INTRO_LATEST_START
            elif frozen and (m := _FE_RE.search(line)):
                return IntroFreeze(True, float(m.group(1)), False)
            elif not frozen and (m := _PTS_RE.search(line)) \
                    and float(m.group(1)) >= _INTRO_LATEST_START + _FREEZE_MIN:
                return IntroFreeze(False, None, False)
        return IntroFreeze(frozen, None, proc.wait() != 0 and not frozen)
    finally:
        proc.kill()
        proc.wait()
        proc.stderr.close()
        _release(proc)


def detect_first_change(path: str, worker: FfmpegThread) -> str:
    """First real frame change as HH:MM:SS.mmm ('' if no ≥1s frozen intro)."""
    log_file("detect", path)
    freeze = find_intro_freeze(path, worker, "detect")
    result = seconds_to_time(freeze.end) if freeze.end is not None else ""
    log(f"→ detect {os.path.basename(path)}: {result or 'no frozen intro'}")
    return result


# --------------------------------------------------------------------------
# Trimming
# --------------------------------------------------------------------------

# Containers whose input seek keeps exact timestamps; TS and MPEG-PS drift by frames.
_FAST_SEEK_EXTS = VIDEO_EXTS - {".ts", ".mpg", ".mpeg"}
_SEEK_MARGIN = 30.0             # seconds decoded before an exact cut; > any sane GOP


def build_trim_args(input_path: str, out_path: str, start: str, end: str,
                    encoder_mode: str) -> tuple[list[str], str]:
    """Return (ffmpeg_args, resolved_mode). end may be '' to trim to EOF."""
    suffix = Path(out_path).suffix.lower()
    mode = encoder_mode
    seek = copy_seek_point(input_path, start) if mode in ("smart", "copy") else None
    if mode == "smart":
        mode = "copy" if seek else smart_fallback_encoder(suffix)

    if mode == "copy":
        args = ["-y", "-ss", seek or start]
        if end:
            args += ["-to", end]
        args += ["-i", input_path, "-map", "0", "-c", "copy"]
    else:
        # Jump close with a fast input seek, then cut exactly with an output seek.
        skip = 0.0
        if Path(input_path).suffix.lower() in _FAST_SEEK_EXTS:
            skip = max(0.0, time_to_seconds(start) - _SEEK_MARGIN)
        args = ["-y", "-ss", f"{skip:.3f}", "-i", input_path,
                "-ss", f"{time_to_seconds(start) - skip:.3f}"]
        if end:
            args += ["-to", f"{time_to_seconds(end) - skip:.3f}"]
        # Encode the first video stream only: cover art would fail as H.264.
        args += ["-map", "0", "-c", "copy", "-c:v:0", mode] + quality_args(mode)
        args += audio_args(suffix)
    # -dn: camera telemetry / timecode tracks cannot be muxed and abort the trim.
    args += ["-dn", "-avoid_negative_ts", "make_zero", out_path]
    return args, mode


def trim_video(input_path: str, output_path: str, start: str, end: str,
               encoder_mode: str, replace_source: bool,
               worker: FfmpegThread) -> tuple[bool, str]:
    """Run ffmpeg to trim. Returns (success, message).

    Always writes a temp file beside the target and swaps it in on success, so a
    failed trim never damages an existing file.
    """
    if not input_path or not os.path.exists(input_path):
        return False, "Input file not found"
    if not replace_source:
        if not output_path:
            return False, "No output path specified"
        if os.path.exists(output_path) and os.path.samefile(input_path, output_path):
            return False, 'Output equals input — enable "Overwrite source" to replace it'

    final = input_path if replace_source else output_path
    p = Path(final)
    tmp_path = str(p.with_name(p.stem + ".vt_tmp" + p.suffix))

    log_file("trim", input_path)
    args, mode = build_trim_args(input_path, tmp_path, start, end, encoder_mode)
    log(f"  start={start} end={end or 'EOF'} mode={mode} "
        f"replace={replace_source}")
    full = [FFMPEG, "-hide_banner"] + args
    log_cmd("trim", full)

    try:
        proc = spawn(full, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        return False, f"Could not start ffmpeg: {e}"
    worker.track(proc)
    try:
        out = proc.stdout.read() if proc.stdout else ""
        proc.wait()
    finally:
        _release(proc)

    if worker.cancelled:
        _silent_remove(tmp_path)
        log(f"→ trim {os.path.basename(input_path)}: stopped")
        return False, "Stopped"
    if proc.returncode != 0:
        _silent_remove(tmp_path)
        tail = out[-1500:] if len(out) > 1500 else out
        log(f"→ trim {os.path.basename(input_path)}: FAILED (exit {proc.returncode})")
        return False, f"ffmpeg error (exit {proc.returncode}):\n{tail}"

    try:
        size_mb = os.path.getsize(tmp_path) / (1024 * 1024)
        os.replace(tmp_path, final)            # atomic on same filesystem
    except OSError as e:
        _silent_remove(tmp_path)
        return False, f"Trim ok but could not write {final}: {e}"

    how = "lossless copy" if mode == "copy" else f"re-encoded ({mode})"
    verb = "Replaced source" if replace_source else "Saved"
    log(f"→ trim {os.path.basename(input_path)}: OK ({how}, {size_mb:.1f} MB)")
    return True, f"Done — {how}, {verb} ({size_mb:.1f} MB): {final}"


def _silent_remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# --------------------------------------------------------------------------
# Background workers (QThread)
# --------------------------------------------------------------------------

class FfmpegThread(QThread):
    """A cancellable worker: subclasses implement work() and track() what they spawn."""

    def __init__(self):
        super().__init__()
        self._cancel = threading.Event()
        self._procs: set[subprocess.Popen] = set()
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def track(self, proc: subprocess.Popen):
        """Let cancel() kill proc, even if cancel() ran while it was starting."""
        with self._lock:
            self._procs = {p for p in self._procs if p.poll() is None} | {proc}
            if self.cancelled:
                proc.kill()

    def cancel(self):
        self._cancel.set()
        with self._lock:
            for p in self._procs:
                p.kill()

    def run(self):
        register_worker(self)
        try:
            self.work()
        finally:
            unregister_worker(self)

    def work(self):
        raise NotImplementedError


class EncoderThread(FfmpegThread):
    done = pyqtSignal(list)

    def work(self):
        self.done.emit(available_encoders())


class DetectThread(FfmpegThread):
    done = pyqtSignal(str)

    def __init__(self, path: str):
        super().__init__()
        self.path = path

    def work(self):
        try:
            self.done.emit(detect_first_change(self.path, self))
        except Exception:
            self.done.emit("")


class TrimThread(FfmpegThread):
    done = pyqtSignal(bool, str)

    def __init__(self, **params):
        super().__init__()
        self.params = params

    def work(self):
        ok, msg = trim_video(**self.params, worker=self)
        self.done.emit(ok, msg)


class ScanThread(FfmpegThread):
    progress = pyqtSignal(dict)
    finished_rows = pyqtSignal(list)

    def __init__(self, folder: str, window: float):
        super().__init__()
        self.folder = folder
        self.window = window
        self._done = 0

    def _scan_one(self, path: str) -> dict:
        row = {"file": os.path.basename(path), "path": path,
               "frozen": False, "first_change": "", "freeze_sec": 0.0, "error": ""}
        if self.cancelled:
            row["error"] = "stopped"
            return row
        log_file("scan", path)
        freeze = find_intro_freeze(path, self, "scan", self.window)

        if self.cancelled:
            row["error"] = "stopped"
            return row
        if freeze.failed:
            row["error"] = "probe failed"
            return row

        if freeze.frozen:
            row["frozen"] = True
            if freeze.end is not None:
                row["freeze_sec"] = freeze.end
                row["first_change"] = seconds_to_time(freeze.end)
            else:
                row["freeze_sec"] = self.window
                row["first_change"] = ">" + seconds_to_time(self.window)
        log(f"→ scan {row['file']}: "
            + (row["error"] or (f"frozen {row['first_change']}" if row["frozen"] else "no freeze")))
        return row

    def work(self):
        try:
            names = os.listdir(self.folder)
        except OSError as e:            # share offline, no permission
            self.finished_rows.emit([{"file": self.folder, "path": self.folder,
                                      "error": e.strerror or str(e)}])
            return
        files = sorted(
            str(Path(self.folder) / e) for e in names
            if (Path(self.folder) / e).is_file()
            and Path(e).suffix.lower() in VIDEO_EXTS
        )
        total = len(files)
        rows: list[dict | None] = [None] * total
        if total == 0:
            self.finished_rows.emit([])
            return

        def scan(idx: int, path: str):
            row = self._scan_one(path)
            rows[idx] = row
            with self._lock:
                self._done += 1
                d = self._done
            self.progress.emit({"done": d, "total": total, **row})

        with ThreadPoolExecutor(max_workers=min(6, (os.cpu_count() or 2))) as ex:
            futures = []
            for i, path in enumerate(files):
                if self.cancelled:
                    break
                futures.append(ex.submit(scan, i, path))
            for _ in as_completed(futures):
                pass

        self.finished_rows.emit([r for r in rows if r])


class BatchThread(FfmpegThread):
    progress = pyqtSignal(dict)
    done = pyqtSignal(dict)

    def __init__(self, items: list[dict]):
        super().__init__()
        self.items = items

    def work(self):
        total = len(self.items)
        succeeded = failed = 0
        errors: list[str] = []
        for i, it in enumerate(self.items):
            if self.cancelled:
                break
            ok, msg = trim_video(
                input_path=it["path"], output_path="", start=it["start"],
                end="", encoder_mode="smart", replace_source=True, worker=self,
            )
            if self.cancelled and not ok:
                break
            if ok:
                succeeded += 1
            else:
                failed += 1
                errors.append(f"{os.path.basename(it['path'])}: {msg}")
            self.progress.emit({"done": i + 1, "total": total, "path": it["path"],
                                "file": os.path.basename(it["path"]), "success": ok})
        self.done.emit({"total": total, "succeeded": succeeded,
                        "failed": failed, "errors": errors})


# --------------------------------------------------------------------------
# Scan results dialog
# --------------------------------------------------------------------------

class ScanDialog(QDialog):
    """Table of scan results with per-file selection and batch trim."""

    load_file = pyqtSignal(str, str)   # (path, start_time)

    COLS = ["", "File", "Frozen intro", "First change", "Freeze (s)"]

    def __init__(self, rows: list[dict], window: float, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Folder Freeze Scan")
        self.resize(720, 460)
        self.rows = rows
        self.window = window
        self.batch: BatchThread | None = None
        self.trimmed: set[Path] = set()

        v = QVBoxLayout(self)

        head = QHBoxLayout()
        frozen_n = sum(1 for r in rows if r.get("frozen") and not r.get("error"))
        self.title = QLabel(f"{len(rows)} file(s) — {frozen_n} with a frozen intro "
                            f"(first {window:g}s)")
        self.title.setStyleSheet("font-weight: 600;")
        head.addWidget(self.title)
        head.addStretch(1)
        self.trim_btn = QPushButton("Trim Selected (replace source)")
        self.trim_btn.setObjectName("primary")
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.hide()
        self.close_btn = QPushButton("Close")
        head.addWidget(self.trim_btn)
        head.addWidget(self.stop_btn)
        head.addWidget(self.close_btn)
        v.addLayout(head)

        self.status = QLabel("")
        self.status.setStyleSheet("color: #888;")
        v.addWidget(self.status)

        self.table = QTableWidget(len(rows), len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for c in range(2, len(self.COLS)):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        v.addWidget(self.table, 1)

        self._fill()

        self.close_btn.clicked.connect(self.accept)
        self.trim_btn.clicked.connect(self._start_batch)
        self.stop_btn.clicked.connect(self._stop_batch)
        self.table.cellDoubleClicked.connect(self._on_double_click)
        self.table.itemChanged.connect(lambda _=None: self._update_trim_btn())
        self._update_trim_btn()

    def _fill(self):
        # Frozen first, longest freeze first.
        self.rows.sort(key=lambda r: (r.get("frozen", False), r.get("freeze_sec", 0.0)),
                       reverse=True)
        green, red = QColor("#4ec994"), QColor("#f14c4c")
        for i, r in enumerate(self.rows):
            trimmable = (r.get("frozen") and not r.get("error")
                         and r.get("first_change") and not r["first_change"].startswith(">"))

            chk = QTableWidgetItem()
            if trimmable:
                chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                chk.setCheckState(Qt.CheckState.Checked)
            else:
                chk.setFlags(Qt.ItemFlag.ItemIsEnabled)
            chk.setData(Qt.ItemDataRole.UserRole, i)
            self.table.setItem(i, 0, chk)

            self.table.setItem(i, 1, QTableWidgetItem(r["file"]))
            if r.get("error"):
                frozen_txt, change, secs = "—", r["error"], "—"
            elif r.get("frozen"):
                frozen_txt = "Yes"
                change = r["first_change"]
                secs = f"{r['freeze_sec']:.2f}"
            else:
                frozen_txt, change, secs = "No", "—", "0.00"
            self.table.setItem(i, 2, QTableWidgetItem(frozen_txt))
            self.table.setItem(i, 3, QTableWidgetItem(change))
            self.table.setItem(i, 4, QTableWidgetItem(secs))

            if r.get("error"):
                for c in range(1, 5):
                    self.table.item(i, c).setForeground(red)
            elif r.get("frozen"):
                self.table.item(i, 2).setForeground(green)

    def _selected(self) -> list[dict]:
        out = []
        for i in range(self.table.rowCount()):
            item = self.table.item(i, 0)
            if item and item.flags() & Qt.ItemFlag.ItemIsUserCheckable \
                    and item.checkState() == Qt.CheckState.Checked:
                r = self.rows[item.data(Qt.ItemDataRole.UserRole)]
                out.append(r)
        return out

    def _update_trim_btn(self):
        if self.batch:
            return
        n = len(self._selected())
        self.trim_btn.setEnabled(n > 0)
        self.trim_btn.setText(f"Trim {n} Selected (replace source)" if n
                              else "Trim Selected (replace source)")

    def _on_double_click(self, row: int, _col: int):
        if self.batch:
            return
        r = self.rows[row]
        start = r["first_change"] if (r.get("frozen") and r.get("first_change")
                                      and not r["first_change"].startswith(">")) else ""
        self.load_file.emit(r["path"], start)
        self.accept()

    def _start_batch(self):
        rows = self._selected()
        if not rows:
            return
        if QMessageBox.question(
                self, "Trim & replace",
                f"Trim {len(rows)} file(s) from their detected start to the end and "
                f"REPLACE each source file?\nThis cannot be undone.") \
                != QMessageBox.StandardButton.Yes:
            return
        items = [{"path": r["path"], "start": r["first_change"]} for r in rows]
        self.trim_btn.setEnabled(False)
        self.close_btn.setEnabled(False)
        self.stop_btn.show()
        self.stop_btn.setEnabled(True)
        self.status.setText(f"Trimming {len(items)} file(s)…")

        self.batch = BatchThread(items)
        self.batch.progress.connect(self._on_batch_progress)
        self.batch.done.connect(self._on_batch_done)
        self.batch.start()

    def _stop_batch(self):
        if self.batch:
            self.stop_btn.setEnabled(False)
            self.status.setText("Stopping…")
            self.batch.cancel()

    def _on_batch_progress(self, p: dict):
        mark = "✓" if p["success"] else "✗"
        self.status.setText(f"Trimming {p['done']}/{p['total']}… last: {p['file']} {mark}")
        if p["success"]:
            self._mark_trimmed(p["path"])

    def _mark_trimmed(self, path: str):
        """Take a trimmed file out of the selection: trimming it again would cut content."""
        self.trimmed.add(Path(path))
        i = next(i for i, r in enumerate(self.rows) if r["path"] == path)
        self.rows[i]["frozen"] = False
        chk = self.table.item(i, 0)
        chk.setCheckState(Qt.CheckState.Unchecked)
        chk.setFlags(Qt.ItemFlag.ItemIsEnabled)
        self.table.item(i, 2).setText("Trimmed ✓")

    def _on_batch_done(self, res: dict):
        self.batch = None
        self.stop_btn.hide()
        self.close_btn.setEnabled(True)
        msg = f"Done — {res['succeeded']} trimmed, {res['failed']} failed of {res['total']}."
        if res["errors"]:
            msg += "  First error: " + res["errors"][0]
        self.status.setText(msg)
        self._update_trim_btn()

    def reject(self):                   # Esc and the window's close button
        if self.batch:
            self._stop_batch()          # stay open until the batch has stopped
        else:
            super().reject()


# --------------------------------------------------------------------------
# ffmpeg log window
# --------------------------------------------------------------------------

class LogWindow(QDialog):
    closed = pyqtSignal()

    def __init__(self, bus: LogBus, parent=None):
        super().__init__(parent)
        self.setWindowTitle("ffmpeg Log")
        self.resize(780, 400)
        self.bus = bus

        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        lbl = QLabel("Every ffmpeg / ffprobe command and the file being processed.")
        lbl.setStyleSheet("color:#888;")
        bar.addWidget(lbl)
        bar.addStretch(1)
        clear = QPushButton("Clear"); clear.clicked.connect(lambda: self.text.clear())
        save = QPushButton("Save…"); save.clicked.connect(self._save)
        bar.addWidget(clear); bar.addWidget(save)
        v.addLayout(bar)

        self.text = QPlainTextEdit(); self.text.setReadOnly(True)
        self.text.setObjectName("log"); self.text.setMaximumBlockCount(5000)
        v.addWidget(self.text, 1)

        self.text.setPlainText("\n".join(bus.snapshot()))
        bus.line.connect(self.text.appendPlainText)

    def _save(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save log", "ffmpeg-log.txt",
                                              "Text (*.txt);;All Files (*)")
        if path:
            try:
                Path(path).write_text(self.text.toPlainText())
            except OSError as e:
                QMessageBox.warning(self, "Save failed", str(e))

    def closeEvent(self, e):
        self.closed.emit()
        super().closeEvent(e)


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

class VideoTrim(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("VideoTrim")
        self.resize(920, 720)

        self.duration_ms = 0
        self.frame_ms = 33
        self.encoders: list[dict] = []
        self.current_path = ""
        self.detect_thread: DetectThread | None = None
        self.trim_thread: TrimThread | None = None
        self.scan_thread: ScanThread | None = None
        self.encoder_thread: EncoderThread | None = None
        self.log_window: LogWindow | None = None

        self._build_ui()
        self._build_menu()
        self._setup_player()
        self._load_encoders()
        self._set_controls_enabled(False)

    def _build_menu(self):
        view = self.menuBar().addMenu("View")
        self.log_action = QAction("Show ffmpeg Log", self, checkable=True)
        self.log_action.setShortcut("Ctrl+L")
        self.log_action.toggled.connect(self._toggle_log_window)
        view.addAction(self.log_action)

    def _toggle_log_window(self, on: bool):
        if LOGBUS is None:
            return
        if on:
            if self.log_window is None:
                self.log_window = LogWindow(LOGBUS, self)
                self.log_window.closed.connect(lambda: self.log_action.setChecked(False))
            LOGBUS.enabled = True
            log("ffmpeg logging enabled")
            self.log_window.show()
            self.log_window.raise_()
        else:
            LOGBUS.enabled = False
            if self.log_window:
                self.log_window.hide()

    # ---- UI construction -------------------------------------------------

    def _group(self, title: str) -> tuple[QFrame, QVBoxLayout]:
        box = QFrame()
        box.setObjectName("group")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)
        lbl = QLabel(title)
        lbl.setObjectName("groupTitle")
        lay.addWidget(lbl)
        return box, lay

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # File
        fbox, flay = self._group("Video File")
        row = QHBoxLayout()
        self.file_path = QLineEdit(); self.file_path.setReadOnly(True)
        self.file_path.setPlaceholderText("No file selected")
        browse = QPushButton("Browse…"); browse.clicked.connect(self._browse_file)
        row.addWidget(self.file_path, 1); row.addWidget(browse)
        flay.addLayout(row)
        root.addWidget(fbox)

        self.info_label = QLabel(""); self.info_label.setObjectName("info")
        root.addWidget(self.info_label)

        # Preview
        self.video = QVideoWidget()
        self.video.setMinimumHeight(260)
        self.video.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        root.addWidget(self.video, 1)

        # Playback controls
        pc = QHBoxLayout()
        self.play_btn = QPushButton("▶"); self.play_btn.clicked.connect(self._toggle_play)
        self.back1 = QPushButton("-1s"); self.back1.clicked.connect(lambda: self._seek_by(-1000))
        self.backf = QPushButton("‹"); self.backf.clicked.connect(lambda: self._seek_by(-self.frame_ms))
        self.fwdf = QPushButton("›"); self.fwdf.clicked.connect(lambda: self._seek_by(self.frame_ms))
        self.fwd1 = QPushButton("+1s"); self.fwd1.clicked.connect(lambda: self._seek_by(1000))
        for b in (self.play_btn, self.back1, self.backf, self.fwdf, self.fwd1):
            b.setFixedWidth(46 if b is self.play_btn else 42)
            pc.addWidget(b)
        self.pos_label = QLabel("00:00:00.000"); self.pos_label.setObjectName("mono")
        pc.addWidget(self.pos_label)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_dragging", True))
        self.slider.sliderReleased.connect(self._slider_released)
        self.slider.sliderMoved.connect(self._slider_moved)
        self._dragging = False
        pc.addWidget(self.slider, 1)
        self.total_label = QLabel("00:00:00.000"); self.total_label.setObjectName("mono")
        pc.addWidget(self.total_label)
        root.addLayout(pc)

        # Trim range
        tbox, tlay = self._group("Trim Range")
        tr = QHBoxLayout()
        tr.addWidget(QLabel("Start:"))
        self.start_in = QLineEdit("00:00:00.000"); self.start_in.setFixedWidth(110)
        self.start_in.textChanged.connect(self._on_times_changed)
        tr.addWidget(self.start_in)
        self.set_start = QPushButton("Set Start"); self.set_start.clicked.connect(self._set_start)
        tr.addWidget(self.set_start)
        self.detect_btn = QPushButton("Detect Start"); self.detect_btn.clicked.connect(self._detect_start)
        self.detect_btn.setToolTip("Auto-detect the first frame change (skips a frozen intro)")
        tr.addWidget(self.detect_btn)
        tr.addSpacing(16)
        tr.addWidget(QLabel("End:"))
        self.end_in = QLineEdit("00:00:00.000"); self.end_in.setFixedWidth(110)
        self.end_in.textChanged.connect(self._on_times_changed)
        tr.addWidget(self.end_in)
        self.set_end = QPushButton("Set End"); self.set_end.clicked.connect(self._set_end)
        tr.addWidget(self.set_end)
        tr.addStretch(1)
        self.duration_label = QLabel(""); self.duration_label.setObjectName("info")
        tr.addWidget(self.duration_label)
        tlay.addLayout(tr)
        root.addWidget(tbox)

        # Encoding
        ebox, elay = self._group("Encoding")
        er = QHBoxLayout()
        er.addWidget(QLabel("Mode:"))
        self.combo = QComboBox(); self.combo.currentIndexChanged.connect(self._update_hint)
        er.addWidget(self.combo)
        self.hint = QLabel(""); self.hint.setObjectName("info")
        er.addWidget(self.hint, 1)
        elay.addLayout(er)
        root.addWidget(ebox)

        # Output
        obox, olay = self._group("Output")
        orow = QHBoxLayout()
        self.output_path = QLineEdit()
        self.output_path.setPlaceholderText("Auto-generated from input filename")
        self.output_browse = QPushButton("Browse…"); self.output_browse.clicked.connect(self._browse_output)
        orow.addWidget(self.output_path, 1); orow.addWidget(self.output_browse)
        olay.addLayout(orow)
        self.overwrite = QCheckBox("Overwrite source (replace the opened file with the trimmed result)")
        self.overwrite.toggled.connect(self._on_overwrite_toggled)
        olay.addWidget(self.overwrite)
        root.addWidget(obox)

        # Trim + global stop
        trow = QHBoxLayout()
        self.trim_btn = QPushButton("Trim Video"); self.trim_btn.setObjectName("primary")
        self.trim_btn.clicked.connect(self._trim)
        self.stop_all_btn = QPushButton("Stop All ffmpeg"); self.stop_all_btn.setObjectName("danger")
        self.stop_all_btn.setToolTip("Cancel every running ffmpeg process (trim, detect, scan, batch)")
        self.stop_all_btn.clicked.connect(self._stop_all)
        trow.addWidget(self.trim_btn, 1)
        trow.addWidget(self.stop_all_btn)
        root.addLayout(trow)

        # Folder freeze scan
        sbox, slay = self._group("Folder Freeze Scan")
        sr = QHBoxLayout()
        self.scan_btn = QPushButton("Scan Folder…"); self.scan_btn.clicked.connect(self._scan_folder)
        self.scan_stop = QPushButton("Stop"); self.scan_stop.setEnabled(False)
        self.scan_stop.clicked.connect(self._stop_scan)
        sr.addWidget(self.scan_btn); sr.addWidget(self.scan_stop)
        sr.addWidget(QLabel("First"))
        self.scan_window = QSpinBox(); self.scan_window.setRange(1, 120); self.scan_window.setValue(10)
        self.scan_window.setFixedWidth(60)
        sr.addWidget(self.scan_window); sr.addWidget(QLabel("sec"))
        self.log_toggle = QCheckBox("Log"); self.log_toggle.toggled.connect(self._toggle_log)
        sr.addWidget(self.log_toggle)
        self.scan_status = QLabel(""); self.scan_status.setObjectName("info")
        sr.addWidget(self.scan_status, 1)
        slay.addLayout(sr)
        self.scan_log = QPlainTextEdit(); self.scan_log.setReadOnly(True)
        self.scan_log.setObjectName("log"); self.scan_log.setFixedHeight(120)
        self.scan_log.hide()
        slay.addWidget(self.scan_log)
        root.addWidget(sbox)

        # Status
        self.status = QLabel(""); self.status.setObjectName("status")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

    # ---- Player ----------------------------------------------------------

    def _setup_player(self):
        self.player = QMediaPlayer()
        self.audio = QAudioOutput()
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.player.positionChanged.connect(self._on_position)
        self.player.durationChanged.connect(self._on_duration)
        self.player.playbackStateChanged.connect(self._on_playback_state)
        self.player.errorOccurred.connect(self._on_player_error)

    # ---- Encoders --------------------------------------------------------

    def _load_encoders(self):
        self.combo.addItem("Smart (recommended — lossless when possible)", "smart")
        self.combo.addItem("Stream Copy (fast, no re-encoding)", "copy")
        # Off until the encoder tests end: killing one would hide a working encoder.
        self.stop_all_btn.setEnabled(False)
        self.encoder_thread = EncoderThread()
        self.encoder_thread.done.connect(self._on_encoders)
        self.encoder_thread.start()

    def _on_encoders(self, encoders: list):
        self.encoders = encoders
        for e in encoders:
            self.combo.addItem(e["label"], e["encoder"])
        self.stop_all_btn.setEnabled(True)

    def _update_hint(self):
        val = self.combo.currentData()
        if val == "smart":
            self.hint.setText("Lossless copy when start is on a keyframe; else a near-lossless "
                              "hardware re-encode for a frame-accurate cut")
        elif val == "copy":
            self.hint.setText("Fastest — starts at the keyframe before Start, no quality loss")
        else:
            e = next((x for x in self.encoders if x["encoder"] == val), None)
            self.hint.setText(e["hint"] if e else "")

    # ---- Enable / disable ------------------------------------------------

    def _set_controls_enabled(self, on: bool):
        for w in (self.play_btn, self.back1, self.backf, self.fwdf, self.fwd1,
                  self.set_start, self.set_end, self.detect_btn, self.trim_btn, self.slider):
            w.setEnabled(on)

    # ---- File load -------------------------------------------------------

    def _browse_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Video", "",
            "Video Files (*.mp4 *.mkv *.avi *.mov *.ts *.flv *.wmv *.webm *.m4v *.mpg *.mpeg *.3gp);;All Files (*)")
        if path:
            self.load_video(path)

    def load_video(self, path: str, preset_start: str = ""):
        if self.detect_thread:
            self.detect_thread.cancel()     # its result belongs to the previous file
        self.current_path = path
        self.file_path.setText(path)
        self._show_status("", "")
        self.info_label.setText("Loading…")

        info = get_video_info(path)
        if info.get("error"):
            self.info_label.setText("Error: " + info["error"])
            self._set_controls_enabled(False)
            return

        audio = f" | Audio: {info['acodec']}" if info["acodec"] else " | No audio"
        self.info_label.setText(f"Format: {info['format']} | Video: {info['vcodec']}{audio}")
        if info["fps"] > 0:
            self.frame_ms = max(1, round(1000 / info["fps"]))
        self._set_duration(info["duration_ms"])     # preview may never report one

        self.player.setSource(QUrl.fromLocalFile(path))
        if Path(path).suffix.lower() not in PREVIEWABLE:
            self._show_status("Preview may not display this format; trimming still works.", "")

        self.output_path.setText(str(Path(path).with_name(Path(path).stem + "_trimmed" + Path(path).suffix)))
        self._set_controls_enabled(True)

        # Always reset the range: the previous file's end would cut this one short.
        self.start_in.setText(preset_start or ms_to_time(0))
        self.end_in.setText(ms_to_time(info["duration_ms"]))

    # ---- Player events ---------------------------------------------------

    def _on_duration(self, ms: int):
        if ms <= 0:                     # source cleared or not previewable
            return
        self._set_duration(ms)
        if time_to_ms(self.end_in.text()) <= 0:     # ffprobe knew no duration
            self.end_in.setText(ms_to_time(ms))

    def _set_duration(self, ms: int):
        self.duration_ms = ms
        self.slider.setRange(0, ms)
        self.total_label.setText(ms_to_time(ms))

    def _on_position(self, ms: int):
        if self._dragging:
            return
        self.pos_label.setText(ms_to_time(ms))
        self.slider.setValue(ms)

    def _on_playback_state(self, state):
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.play_btn.setText("⏸" if playing else "▶")

    def _on_player_error(self, _err, msg):
        if msg:
            self._show_status("Preview: " + msg + " (trimming still works)", "error")

    # ---- Playback --------------------------------------------------------

    def _toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _seek_by(self, delta_ms: int):
        self.player.pause()
        new = max(0, min(self.player.position() + delta_ms, self.duration_ms))
        self.player.setPosition(new)

    def _slider_released(self):
        self._dragging = False
        self.player.setPosition(self.slider.value())

    def _slider_moved(self, val: int):
        self.pos_label.setText(ms_to_time(val))

    # ---- Trim range ------------------------------------------------------

    def _set_start(self):
        self.start_in.setText(ms_to_time(self.player.position()))

    def _set_end(self):
        self.end_in.setText(ms_to_time(self.player.position()))

    def _on_times_changed(self):
        s, e = time_to_ms(self.start_in.text()), time_to_ms(self.end_in.text())
        self.start_in.setStyleSheet("" if s >= 0 else "border:1px solid #f14c4c;")
        self.end_in.setStyleSheet("" if e >= 0 else "border:1px solid #f14c4c;")
        if s < 0 or e < 0:
            self.duration_label.setText("Invalid time format")
        elif e - s > 0:
            self.duration_label.setText("Duration: " + ms_to_time(e - s))
        else:
            self.duration_label.setText("Invalid range")

    def _detect_start(self):
        if not self.current_path:
            return
        self.detect_btn.setEnabled(False)
        self.detect_btn.setText("Detecting…")
        self._show_status("Detecting first frame change…", "")
        self.detect_thread = DetectThread(self.current_path)
        self.detect_thread.done.connect(self._on_detect_done)
        self.detect_thread.start()

    def _on_detect_done(self, ts: str):
        self.detect_btn.setEnabled(True)
        self.detect_btn.setText("Detect Start")
        if self.detect_thread.cancelled:
            self._show_status("Detection stopped.", "")
        elif ts:
            self.start_in.setText(ts)
            self.player.setPosition(time_to_ms(ts))
            self._show_status("First frame change at " + ts + " — start set", "success")
        else:
            self._show_status("No frozen intro detected — start left unchanged.", "")

    # ---- Output ----------------------------------------------------------

    def _browse_output(self):
        start_dir = str(Path(self.output_path.text()).parent) if self.output_path.text() else ""
        path, _ = QFileDialog.getSaveFileName(self, "Save As", start_dir,
                                              "Video Files (*.mp4 *.mkv *.mov *.m4v);;All Files (*)")
        if path:
            self.output_path.setText(path)

    def _on_overwrite_toggled(self, on: bool):
        self.output_path.setDisabled(on)
        self.output_browse.setDisabled(on)

    # ---- Trim ------------------------------------------------------------

    def _trim(self):
        inp = self.current_path
        replace = self.overwrite.isChecked()
        out = self.output_path.text().strip()
        if self.trim_thread and self.trim_thread.isRunning():
            self._show_status("A trim is still running.", "error"); return
        if not inp:
            self._show_status("Select a valid input file.", "error"); return
        if not replace and not out:
            self._show_status("Specify an output file path.", "error"); return

        s, e = time_to_ms(self.start_in.text()), time_to_ms(self.end_in.text())
        if s < 0 or e < 0:
            self._show_status("Invalid time format.", "error"); return
        if s >= e:
            self._show_status("End time must be after start time.", "error"); return

        if replace:
            if QMessageBox.question(
                    self, "Overwrite source",
                    f'Overwrite the source file "{Path(inp).name}" with the trimmed result?\n'
                    "This cannot be undone.") != QMessageBox.StandardButton.Yes:
                return
        elif os.path.exists(out):
            if QMessageBox.question(self, "File exists",
                                    f'"{Path(out).name}" already exists. Overwrite?') \
                    != QMessageBox.StandardButton.Yes:
                return

        self.player.pause()
        if replace:
            self.player.setSource(QUrl())   # Windows cannot replace a file that is open
        self.trim_btn.setEnabled(False)
        self._show_status("Trimming…", "")
        self.trim_thread = TrimThread(
            input_path=inp, output_path="" if replace else out,
            start=ms_to_time(s), end=ms_to_time(e),
            encoder_mode=self.combo.currentData(), replace_source=replace,
        )
        self._replaced_path = inp if replace else ""
        self.trim_thread.done.connect(self._on_trim_done)
        self.trim_thread.start()

    def _on_trim_done(self, ok: bool, msg: str):
        self.trim_btn.setEnabled(True)
        if self.current_path == self._replaced_path:
            if ok:
                self.load_video(self.current_path)
            else:
                self.player.setSource(QUrl.fromLocalFile(self.current_path))
        self._show_status(msg, "success" if ok else "error")

    # ---- Global stop -----------------------------------------------------

    def _stop_all(self):
        # Each worker's done handler re-enables its own buttons once it has ended.
        n = stop_all()
        self._show_status(f"Stopped — killed {n} ffmpeg process(es).", "error")

    # ---- Folder scan -----------------------------------------------------

    def _toggle_log(self, on: bool):
        self.scan_log.setVisible(on)

    def _scan_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Folder to Scan")
        if not folder:
            return
        self.scan_btn.setEnabled(False)
        self.scan_stop.setEnabled(True)
        self.scan_log.clear()
        self.scan_status.setText("Scanning…")
        self.scan_thread = ScanThread(folder, float(self.scan_window.value()))
        self.scan_thread.progress.connect(self._on_scan_progress)
        self.scan_thread.finished_rows.connect(self._on_scan_done)
        self.scan_thread.start()

    def _stop_scan(self):
        if self.scan_thread:
            self.scan_stop.setEnabled(False)
            self.scan_status.setText("Stopping…")
            self.scan_thread.cancel()

    def _on_scan_progress(self, p: dict):
        self.scan_status.setText(f"Scanning… {p['done']}/{p['total']}")
        if p.get("error"):
            result = f"⚠ {p['error']}"
        elif p.get("frozen"):
            result = f"frozen → {p['first_change']} ({p['freeze_sec']:.2f}s)"
        else:
            result = "no freeze"
        self.scan_log.appendPlainText(f"[{p['done']}/{p['total']}] {p['file']} — {result}")

    def _on_scan_done(self, rows: list):
        self.scan_btn.setEnabled(True)
        self.scan_stop.setEnabled(False)
        self.scan_thread = None
        if not rows:
            self.scan_status.setText("No video files found (or scan stopped before any completed).")
            return
        frozen_n = sum(1 for r in rows if r.get("frozen") and not r.get("error"))
        win = self.scan_window.value()
        self.scan_status.setText(f"{len(rows)} file(s) — {frozen_n} with a frozen intro (first {win}s).")
        dlg = ScanDialog(rows, float(win), self)
        dlg.load_file.connect(self.load_video)
        self.player.setSource(QUrl())       # Windows cannot replace a file that is open
        dlg.exec()
        dlg.deleteLater()
        if self.current_path and self.player.source().isEmpty():
            if Path(self.current_path) in dlg.trimmed:
                self.load_video(self.current_path)
            else:
                self.player.setSource(QUrl.fromLocalFile(self.current_path))

    # ---- Status ----------------------------------------------------------

    def _show_status(self, msg: str, kind: str):
        color = {"success": "#4ec994", "error": "#f14c4c"}.get(kind, "#888")
        self.status.setStyleSheet(f"color: {color};")
        self.status.setText(msg)

    def closeEvent(self, e):
        stop_all()
        for t in (self.encoder_thread, self.scan_thread, self.trim_thread, self.detect_thread):
            if t:
                t.wait(5000)
        self.player.setSource(QUrl())   # Qt can deadlock destroying a loaded player
        super().closeEvent(e)


STYLE = """
* { font-size: 13px; }
QMainWindow, QWidget { background: #1e1e1e; color: #cccccc; }
QFrame#group { border: 1px solid #3f3f46; border-radius: 4px; background: #252526; }
QLabel#groupTitle { color: #cccccc; font-weight: 600; }
QLabel#info { color: #888888; font-size: 12px; }
QLabel#mono { color: #cccccc; font-family: Menlo, monospace; }
QLabel#status { color: #888888; font-size: 12px; }
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {
    background: #2d2d30; border: 1px solid #3f3f46; border-radius: 3px;
    padding: 4px 6px; color: #cccccc;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border-color: #0e7ad1; }
QPlainTextEdit#log { font-family: Menlo, monospace; font-size: 11px; color: #888; }
QPushButton {
    background: #3a3a3c; border: 1px solid #3f3f46; border-radius: 3px;
    padding: 5px 12px; color: #eee;
}
QPushButton:hover { background: #4a4a4e; }
QPushButton:disabled { color: #666; background: #303032; }
QPushButton#primary { background: #0e7ad1; border-color: #0e7ad1; color: white; font-weight: 600; }
QPushButton#primary:hover { background: #1589e4; }
QPushButton#primary:disabled { background: #2a4a63; color: #99b; }
QPushButton#danger { background: #7a2323; border-color: #a13030; color: #ffd7d7; font-weight: 600; }
QPushButton#danger:hover { background: #a13030; }
QMenuBar { background: #1e1e1e; color: #ccc; }
QMenuBar::item:selected { background: #3a3a3c; }
QMenu { background: #252526; color: #ccc; border: 1px solid #3f3f46; }
QMenu::item:selected { background: #0e7ad1; }
QTableWidget { background: #252526; gridline-color: #3f3f46; }
QHeaderView::section { background: #2d2d30; color: #888; border: none; padding: 5px 8px; }
QSlider::groove:horizontal { height: 4px; background: #3f3f46; border-radius: 2px; }
QSlider::handle:horizontal { width: 12px; background: #0e7ad1; border-radius: 6px; margin: -5px 0; }
"""


def main():
    global LOGBUS
    app = QApplication(sys.argv)
    LOGBUS = LogBus()          # created after QApplication for cross-thread signals
    app.setStyleSheet(STYLE)
    ico = icon_path()
    if ico:
        app.setWindowIcon(QIcon(ico))
    win = VideoTrim()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
