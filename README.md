# VideoTrim

A simple, fast desktop video trimmer built with **Python + PyQt6** (`videotrim.py`). Uses ffmpeg under the hood.

## Features

- **Video preview** with built-in player, scrub bar, and frame-stepping controls
- **Millisecond-precision** trim range with manual entry or set-from-playhead buttons
- **Smart mode** (default) — lossless stream-copy when the start is on a keyframe, otherwise a frame-accurate near-lossless re-encode, in hardware when available
- **Stream copy mode** — instant, lossless trimming with no re-encoding (starts at the keyframe before Start)
- **Hardware-accelerated encoding** — frame-accurate trimming using Apple VideoToolbox (H.264, HEVC) or AMD AMF (H.264, HEVC, AV1)
- **Cross-platform** — runs on macOS (ARM and Intel) and Windows
- **Detect Start** — finds the end of a frozen intro (1 s or longer) and sets it as the start
- **Folder Freeze Scan** — checks every video in a folder for a frozen intro and batch-trims the ones you select
- **ffmpeg log** (View menu, Ctrl+L) and **Stop All ffmpeg**
- Displays video format, codec, and audio information
- Auto-generates output filename (`_trimmed` suffix)
- Overwrite confirmation for existing files
- Graceful preview error handling — unsupported formats show a warning but trimming still works via ffmpeg

## Download

Get the [latest release](https://github.com/pbzh/VideoTrim/releases/latest): the files are under *Assets*.
ffmpeg is included.

- **Windows 10/11:** run `VideoTrim-Setup-<version>.exe`. If SmartScreen warns, choose *More info*, then *Run anyway*.
- **macOS 15 or newer, Apple Silicon:** unpack `VideoTrim-<version>-macOS-AppleSilicon.zip` and move VideoTrim to Applications. If macOS
  blocks it, use *System Settings > Privacy & Security > Open Anyway*.

> **The Windows version is not tested.** An automated check only confirms that it installs, starts
> and can encode a short clip. Trimming in the app, *Overwrite source* and AMD hardware encoding
> have not been tried on Windows. Work on copies of your videos.

The apps are not signed, which is why both systems warn. On an Intel Mac, run from source as below.

## The app (`videotrim.py`)

Runs on macOS (Apple Silicon and Intel) and Windows: Smart / Stream-Copy /
hardware-encode trimming, Detect Start, Overwrite source, and the Folder Freeze
Scan (table + batch-trim selected files in place, with a live log and Stop).
Hardware encoding is Apple VideoToolbox on macOS and AMD AMF on
Windows; software x264 is the fallback.

### Requirements

- **Python** 3.10+
- **PyQt6** (with multimedia modules)
- **ffmpeg** and **ffprobe** on your system PATH

### Install dependencies

```bash
pip install PyQt6 PyQt6-Qt6 PyQt6-sip
```

### Run

```bash
python videotrim.py
```

### Run the tests

```bash
pip install pytest
python -m pytest
```

The suite also runs on macOS in GitHub Actions for every pull request. It always uses
software encoding, so hardware encoders need a manual check.

---

## Building a standalone executable (PyInstaller)

Both scripts bundle ffmpeg/ffprobe into the output directory so the app runs
self-contained — no Python or ffmpeg installation required on the target machine.

### Windows — `build-windows.ps1`

**Requirements:** Python 3.10+, PyInstaller, ffmpeg on PATH

```powershell
pip install PyQt6 pyinstaller
winget install ffmpeg   # or drop ffmpeg.exe / ffprobe.exe onto your PATH manually
```

Run the build script from a PowerShell prompt:

```powershell
.\build-windows.ps1
```

Output: `build\windows-python\dist\VideoTrim\VideoTrim.exe`

To run on another machine, copy the entire `VideoTrim\` folder — the exe and
the `_internal\` directory alongside it must stay together.

### macOS — `build-macos.sh`

**Requirements:** Python 3.10+, PyInstaller, ffmpeg via Homebrew

```bash
pip3 install PyQt6 pyinstaller delocate
brew install ffmpeg
```

```bash
chmod +x build-macos.sh
./build-macos.sh
```

Output: `build/macos-python/dist/VideoTrim.app`

---

## Building a Windows installer (Inno Setup)

Wraps the PyInstaller output in a standard Windows 11 setup `.exe` with Start
Menu / optional desktop shortcuts and an uninstaller.

**Requirements:** the Windows build prerequisites above, plus Inno Setup 6:

```powershell
winget install JRSoftware.InnoSetup
```

Run the one-shot wrapper — it runs `build-windows.ps1`, then compiles the installer:

```powershell
.\build-installer.ps1 -Version 1.0.0
```

Output: `build\installer\VideoTrim-Setup-1.0.0.exe`

The installer layout is defined in [`installer.iss`](installer.iss). The icons are
committed; to change them, edit `assets/icon.svg` and run
[`assets/make_icon.py`](assets/make_icon.py) (`icon.ico` / `icon.png` /
`icon.icns`).

---

## Publishing a release

1. Push a new version tag from `main`, for example `git tag v1.1.0`, then `git push origin v1.1.0`
2. GitHub Actions builds and checks the Windows installer and the macOS app, then
   creates a **draft** release with both. If no Mac was free, open the run and click
   **Re-run failed jobs**
3. On the Releases page, open that draft with its pencil icon, try the files, edit the
   notes and click **Publish release**. Do not use *Draft a new release*: that makes a
   second, empty one

---

## Usage

1. Click **Browse** to select a video file
2. Use the player controls to find your trim points:
   - Play/pause
   - `-1s` / `+1s` to step by one second
   - `<` / `>` to step by one frame
   - Drag the scrub bar to seek
3. Click **Set Start** / **Set End** to capture trim points from the current playhead position, or type times directly in the `HH:MM:SS.mmm` fields
   - **Detect Start** skips a frozen intro
4. Choose an encoding mode:
   - **Smart** — lossless when the start is on a keyframe, otherwise an exact re-encode
   - **Stream Copy** — fastest, no quality loss, but starts at the keyframe before Start
   - **H.264 / HEVC (VideoToolbox)** — hardware-accelerated, frame-accurate *(macOS)*
   - **H.264 / HEVC / AV1 (AMD AMF)** — hardware-accelerated, frame-accurate *(AMD GPU)*

   Hardware encoding options are auto-detected at startup and only shown when your system supports them.
5. Optionally change the output path, or tick **Overwrite source** to replace the opened file
6. Click **Trim Video**

The result is written to a temporary file first, so a failed or stopped trim leaves
existing files untouched.

### Folder Freeze Scan

1. Set how many seconds of each video to check, then click **Scan Folder…**
2. Files with a frozen intro are listed first and ticked. A time like `>00:00:10.000`
   means still frozen where the check stopped: scan again with more seconds
3. **Trim Selected** cuts each ticked file from the detected start to its end and
   **replaces the original**. This cannot be undone.

Double-click a row to open that file in the main window instead.

> **Note:** If the built-in preview shows an error (e.g. HEVC on Windows without
> the HEVC Video Extensions codec pack), the status bar will say so but trimming
> still works — ffmpeg handles all formats regardless of what the OS decoder supports.

## Supported formats

MP4, MKV, AVI, MOV, TS, FLV, WMV, WebM, M4V, MPG, MPEG, 3GP — any format supported by your ffmpeg installation.

## Encoding modes

| Mode | Speed | Accuracy | Quality | Requires |
|------|-------|----------|---------|----------|
| Smart (default) | Instant / Fast | Frame-accurate | Lossless copy, else near-lossless | Any system |
| Stream Copy | Instant | Keyframe-aligned | Lossless | Any system |
| H.264 / HEVC (VideoToolbox) | Fast | Frame-accurate | Near-lossless (q 80) | macOS |
| H.264 / HEVC / AV1 (AMD AMF) | Fast | Frame-accurate | Near-lossless (cqp 16) | Windows + AMD GPU |

**Stream copy** places `-ss` before `-i` (input seeking) for maximum speed. **Re-encode modes** jump to 30 s before the start, then place `-ss` after `-i` (output seeking) for frame-accurate cuts.

Hardware encoders are auto-detected at startup: each one your ffmpeg build lists is test-run on a few blank frames, and only those that work on your GPU are shown. Smart mode falls back to software x264 (VP9 for WebM) when none does.

What a re-encode keeps:

- **Audio** is re-encoded to AAC (Opus for WebM, AC-3 for MPG/MPEG)
- **Subtitles** are copied
- **Cover art** is lost when the cut starts after 0
- **Data tracks** such as camera telemetry are dropped, also in stream copy

### AMD AMF requirements (Windows)

- Install the latest AMD Adrenalin graphics driver. AMF H.264/HEVC is supported on most modern Radeon GPUs and Ryzen APUs.
- AV1 hardware encoding requires an RDNA3 GPU (Radeon RX 7000 series) or newer.
- Your ffmpeg must be built with `--enable-amf` (standard Windows ffmpeg builds are).

## License

Copyright (C) 2026 pbzh

VideoTrim is free software under the [GNU General Public License v3.0](LICENSE) or, at your
option, any later version. It comes without any warranty.

The downloadable apps include [FFmpeg](https://ffmpeg.org/) (GPL build),
[PyQt6](https://www.riverbankcomputing.com/software/pyqt/) (GPL v3) and
[Qt](https://www.qt.io/) (LGPL v3).
