@echo off
REM Creates a virtual environment on first run, keeps packages up to date, then starts the app.
cd /d "%~dp0"
if not exist .venv (
    py -3 -m venv .venv || python -m venv .venv
    .venv\Scripts\python -m pip install --upgrade pip
)
.venv\Scripts\python -m pip install --disable-pip-version-check -q -r requirements.txt
start "" .venv\Scripts\pythonw run_app.py %*
