#!/usr/bin/env bash
# Build VideoTrim.app on macOS using PyInstaller.
#
# Requires:
#   python3 -m pip install PyQt6 pyinstaller delocate
#   brew install ffmpeg
#
# Produces: build/macos-python/dist/VideoTrim.app

set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(pwd)"

# "|| true": without it, set -e ends the script before the message below.
FFMPEG="$(command -v ffmpeg || true)"
FFPROBE="$(command -v ffprobe || true)"

if [[ -z "$FFMPEG" || -z "$FFPROBE" ]]; then
  echo "ffmpeg:  ${FFMPEG:-not found on PATH}" >&2
  echo "ffprobe: ${FFPROBE:-not found on PATH}" >&2
  echo "Install both with: brew install ffmpeg" >&2
  exit 1
fi

if ! python3 -c "import PyInstaller, PyQt6, delocate"; then
  echo "Install the build tools with: python3 -m pip install PyQt6 pyinstaller delocate" >&2
  exit 1
fi

rm -rf build/macos-python/dist build/macos-python/work build/macos-python/ffmpeg-bin

# PyQt6 brings its own ffmpeg libraries, with the same file names as Homebrew's but
# fewer features. PyInstaller would keep only one of each and break ffmpeg, so ffmpeg
# gets its own folder with its own copies, and is added after PyInstaller is done.
TOOLS="build/macos-python/ffmpeg-bin"
mkdir -p "$TOOLS"
cp -L "$FFMPEG" "$FFPROBE" "$TOOLS/"
chmod u+w "$TOOLS"/*
python3 -m delocate.cmd.delocate_path -L lib "$TOOLS"

python3 -m PyInstaller --noconfirm --windowed --onedir --name VideoTrim \
  --distpath build/macos-python/dist \
  --workpath build/macos-python/work \
  --specpath build/macos-python \
  --icon "$ROOT/assets/icon.icns" \
  --add-data "$ROOT/assets/icon.png:." \
  --add-data "$ROOT/LICENSE:." \
  --osx-bundle-identifier com.pblab.videotrim \
  videotrim.py

APP="build/macos-python/dist/VideoTrim.app"
BUNDLED="$APP/Contents/Frameworks/ffmpeg-bin"
ditto "$TOOLS" "$BUNDLED"
codesign --force --deep --sign - "$APP"      # adding files broke PyInstaller's signature

# A clean environment, so that nothing outside the app can help.
env -i "$BUNDLED/ffmpeg" -version >/dev/null
env -i "$BUNDLED/ffprobe" -version >/dev/null

echo
echo "Built: build/macos-python/dist/VideoTrim.app"
