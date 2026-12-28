# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-file desktop video trimmer that wraps `ffmpeg`/`ffprobe`:

- `videotrim.py` — Python + PyQt6 (~1600 lines), macOS + Windows
- `tests/` — pytest suite
- `HANDOFF.md` — current state, open checks and ideas

## Commands

```bash
pip install PyQt6 PyQt6-Qt6 PyQt6-sip
python videotrim.py
```

### Standalone executables (PyInstaller, bundles ffmpeg/ffprobe)
```bash
./build-windows.ps1     # -> build\windows-python\dist\VideoTrim\VideoTrim.exe
./build-macos.sh        # -> build/macos-python/dist/VideoTrim.app
.\build-installer.ps1   # -> build\installer\VideoTrim-Setup-<version>.exe (Inno Setup, installer.iss; -Version, default 1.0.0)
```
Both build scripts require `ffmpeg`/`ffprobe` on PATH; they locate them via `Get-Command`/`command -v` and bundle them. Windows: at the bundle root (`_internal\`) with `--add-binary`. macOS: in `Contents/Frameworks/ffmpeg-bin`, with their own libraries (collected by `delocate`), because PyQt6 ships ffmpeg libraries with the same names and mixing them crashes ffmpeg. `find_tool()` and the checks in `release.yml` depend on these locations — change them together. On Windows, PATH must lead to the real `ffmpeg.exe`, not a Chocolatey launcher stub.

**Releases** — `.github/workflows/release.yml` runs both scripts, starts the built apps, and for a `v*` tag creates a draft release. The macOS job uses the oldest runner on purpose: Homebrew's ffmpeg sets the minimum macOS version.

### Tests
```bash
pip install pytest
python -m pytest                     # ~20-30 s, needs ffmpeg/ffprobe on PATH
python -m pytest tests/test_engine.py -k smart
```
`tests/test_engine.py` checks trims and freeze detection frame by frame against real ffmpeg output; `tests/test_gui.py` drives the window headless. Clips are generated per run in `tests/conftest.py`. Tests force software encoding, so AMF/VideoToolbox still need a manual check on real hardware. GitHub Actions runs the suite on macOS for every pull request (`.github/workflows/tests.yml`). No linter is configured.

## Core behavior

**Encoder detection** — `available_encoders()` takes the fixed `_HW_ENCODERS` table (`h264/hevc_videotoolbox` on macOS, `h264/hevc/av1_amf` for AMD AMF), keeps those listed by `ffmpeg -encoders`, then test-encodes a few blank frames with each one. The listing only shows what ffmpeg was compiled with, so the test is what proves GPU/driver support. Cached per run. "Smart" and "Stream Copy" are always present.

**Quality flags** — centralized in `quality_args(encoder)`; each vendor uses a different rate-control knob: videotoolbox `-q:v 80`, amf `-rc cqp -qp_i 16 -qp_p 16 -quality quality` (no `qp_b` — av1_amf rejects it), libx26x `-crf 16 -preset medium`, libvpx `-crf 18 -b:v 0`. `audio_args(suffix)` picks AAC, or Opus/AC-3 for WebM/MPEG-PS, which cannot hold AAC. Single source of truth — keep it that way when adding encoders.

**Smart mode** — `build_trim_args()` resolves `smart` to `copy` when `copy_seek_point()` finds a `-ss` value whose stream copy really begins at the requested start (±10 ms). It asks ffmpeg itself (one-packet `framecrc` copy) and tries a few seek points slightly past the start, because ffmpeg otherwise lands one GOP early (ms rounding; dts-indexed containers like MKV). Otherwise `smart_fallback_encoder(suffix)`: first working H.264 hardware encoder, else `libx264`; `libvpx-vp9` for WebM.

**Trim ffmpeg args** — two distinct paths in `build_trim_args()`:
- **Copy mode**: `-ss`/`-to` *before* `-i` (input seeking) → fast, starts at the keyframe before the start time unless `copy_seek_point()` found an exact one.
- **Re-encode mode**: a fast input seek to 30 s before the start, then `-ss`/`-to` *after* `-i` (output seeking) → frame-accurate without decoding from 0. TS and MPEG-PS skip the input seek (`_FAST_SEEK_EXTS`): it shifts their cut by a few frames. Audio re-encoded, see `audio_args()`.
- Both use `-map 0 -c copy -dn` and `-avoid_negative_ts make_zero`; re-encode overrides only `-c:v:0` and the audio codec, so subtitles are copied and data tracks (telemetry) are dropped. `end` may be `''` to trim to EOF.

**Freeze detection ("Detect" button + Folder Freeze Scan)** — both use `find_intro_freeze()`, which streams `ffmpeg -vf freezedetect,showinfo` and kills it as soon as the answer is known: at `freeze_end`, or at the first frame past 1.5 s with no freeze (no intro). Only a freeze that begins before 0.5 s counts as an intro; the matching `freeze_end` becomes the suggested start time. Freezes shorter than 1 s are ignored.

## Architecture notes

- ffmpeg/ffprobe resolution (`find_tool`) checks the app dir and `sys._MEIPASS`, then PATH, then `EXTRA_PATHS` (Homebrew dirs on macOS; `C:\ffmpeg\bin`, Program Files, WinGet Links on Windows). Edit this when changing bundling.
- App icon via `icon_path()` — bundled `icon.png`/`icon.ico`, else `assets/` in a bare checkout. Icons are generated by [`assets/make_icon.py`](assets/make_icon.py).
- Long-running ffmpeg work runs in subclasses of `FfmpegThread` (`EncoderThread`, `DetectThread`, `TrimThread`, `ScanThread`, `BatchThread`): implement `work()`, pass every process from `spawn()` to `track()`, and check `cancelled` before anything irreversible. The base registers the thread so `stop_all()` (global Stop All) reaches it. Buttons are re-enabled by each thread's done handler, not by the Stop click. On Windows `CREATE_NO_WINDOW` suppresses console flashes.
- `LogBus` is a thread-safe signal bus: workers call `log()`/`log_cmd()`/`log_file()`, `LogWindow` displays. Created *after* `QApplication` for cross-thread signals.
- `ScanDialog` drives the folder freeze scan: table of results → batch-trim selected files in place, with live log and Stop. A trimmed row leaves the selection, since trimming it twice would cut real content.
- `VideoTrim` (QMainWindow) is the main window; preview via `QMediaPlayer` + `QVideoWidget`. Preview failure is non-fatal (ffmpeg still trims formats the OS can't decode) — `PREVIEWABLE` lists what Qt usually decodes. Before replacing a file, clear the player source: Windows cannot replace a file that is open.

## Conventions
- `.gitattributes` enforces **LF line endings repo-wide** — do not introduce CRLF.
- Times in the UI/params are `HH:MM:SS.mmm` (millisecond precision), passed to ffmpeg `-ss`/`-to`; exact cuts convert them to seconds relative to the coarse seek.
- Output filename auto-derived with `_trimmed` suffix; existing-file overwrite is confirmed in the UI. Every trim writes a `.vt_tmp` file beside the target first, then swaps it in on success.
