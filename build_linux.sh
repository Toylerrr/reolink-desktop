#!/usr/bin/env bash
# Builds a standalone app in dist/ReolinkDesktop/ReolinkDesktop
set -e
cd "$(dirname "$0")"
# QtMultimedia needs libva at runtime; it must be installed here so it gets bundled.
if ! ldconfig -p | grep -q 'libva-drm.so.2'; then
  echo "Missing libva. Install it first: sudo apt install libva2 libva-drm2" >&2
  exit 1
fi
[ -d .venv-build ] || python3 -m venv .venv-build
.venv-build/bin/pip install --upgrade pip
.venv-build/bin/pip install -r requirements-build.txt
.venv-build/bin/pyinstaller --noconfirm --clean reolink_desktop.spec
echo "Done: dist/ReolinkDesktop/ReolinkDesktop"
