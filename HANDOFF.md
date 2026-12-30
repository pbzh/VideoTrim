# VideoTrim — Session Handoff

Where the project stands and what is still open, so a new session can continue.
How the code works is in [CLAUDE.md](CLAUDE.md); how to use and build it is in
[README.md](README.md). Last updated 2026-12-28.

## State

- `videotrim.py` is the whole app (PyQt6, macOS + Windows). The old Go/Wails
  version is gone, and the parallel AMD work on `main` has been merged.
- [Pull request 2](https://github.com/pbzh/VideoTrim/pull/2) holds the code review
  fixes, the faster scan and exact cuts, the removal of Intel Quick Sync, the
  pytest suite and the macOS workflow.
- Available for manual checks: a MacBook Air. There is no Windows PC with an AMD GPU
  any more (2026-12-30), so AMF stays untested unless someone with one tries it.

## Verified

- Linux, ffmpeg 6.1, software encoding: the full test suite.
- macOS, before pull request 2: encoder detection, trims, scan and batch by hand.
- macOS, since then: the test suite in GitHub Actions, which forces software
  encoding. See the pull request for the latest result.

## Not verified yet — needs Windows, item 2 also an AMD GPU

1. `python -m pytest`.
2. AMF: open the log (Ctrl+L), run a Smart trim that starts between keyframes, and
   check that the command uses `h264_amf` and the output plays. If AMF is missing
   from the Mode list, the startup test failed: update the driver, then run the
   `encoder test` command by hand to see the error. It runs before the log window
   can be opened, so build it from `_encoder_works()` in `videotrim.py`.
3. "Overwrite source" on a file that is open in the preview. The preview is
   released first because Windows is expected to lock the file.
4. The installer: no console windows flash. (GitHub Actions already checks that the
   installed app starts and that its bundled ffmpeg encodes.)

## Open ideas

- Progress bar for long re-encodes (`-progress`, or the `time=` output).
- NVIDIA NVENC, if someone needs it: a row in `_HW_ENCODERS` plus `quality_args()`.
- Split `videotrim.py` into engine, workers and GUI.
- Checkboxes are hard to see in the dark theme.
- License: GPL v3 or later, because the apps bundle PyQt6 (GPL v3) and a GPL build of
  ffmpeg. Moving to PySide6 would be needed for a more permissive one.
