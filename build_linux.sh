#!/usr/bin/env bash
# Builds a standalone app in dist/ReolinkDesktop/ReolinkDesktop
set -e
cd "$(dirname "$0")"
[ -d .venv-build ] || python3 -m venv .venv-build
.venv-build/bin/pip install --upgrade pip
.venv-build/bin/pip install -r requirements-build.txt
.venv-build/bin/pyinstaller --noconfirm --clean reolink_desktop.spec
echo "Done: dist/ReolinkDesktop/ReolinkDesktop"
