#!/usr/bin/env bash
# Creates a virtual environment on first run, keeps packages up to date, then starts the app.
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
    python3 -m venv .venv
    .venv/bin/pip install --upgrade pip
fi
.venv/bin/pip install --disable-pip-version-check -q -r requirements.txt
exec .venv/bin/python run_app.py "$@"
