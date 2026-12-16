@echo off
REM Builds a standalone app in dist\ReolinkDesktop\ReolinkDesktop.exe
cd /d "%~dp0"
if not exist .venv-build (
    py -3 -m venv .venv-build || python -m venv .venv-build
)
.venv-build\Scripts\python -m pip install --upgrade pip
.venv-build\Scripts\python -m pip install -r requirements-build.txt
.venv-build\Scripts\pyinstaller --noconfirm --clean reolink_desktop.spec
echo.
echo Done: dist\ReolinkDesktop\ReolinkDesktop.exe
