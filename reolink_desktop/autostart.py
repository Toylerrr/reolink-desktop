"""Starts the app at login, hidden in the tray, so alerts work without opening it.

Windows: a value under the user's Run registry key. Linux: a .desktop file in the user's
autostart folder. The system entry is the only record of the setting, so switching it off in
Task Manager or the desktop's own start-up settings is respected and shown in the app.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from reolink_desktop.config import atomic_write_text

_LOG = logging.getLogger(__name__)

HIDDEN_FLAG = "--hidden"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# Task Manager records here whether it switched an entry off: an odd first byte means off.
_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
_VALUE = "ReolinkDesktop"
_DESKTOP_FILE = "reolink-desktop.desktop"
_TRAY_SERVICE = "org.kde.StatusNotifierWatcher"


def supported() -> bool:
    return sys.platform == "win32" or sys.platform.startswith("linux")


def command() -> list[str]:
    """The command that starts this copy of the app hidden."""
    if getattr(sys, "frozen", False):
        return [sys.executable, HIDDEN_FLAG]
    python = Path(sys.executable)
    if sys.platform == "win32" and python.with_name("pythonw.exe").exists():
        python = python.with_name("pythonw.exe")  # no console window
    return [str(python), str(Path(__file__).resolve().parent.parent / "run_app.py"), HIDDEN_FLAG]


def is_enabled() -> bool:
    if sys.platform == "win32":
        return _win_read(_RUN_KEY) is not None and not _win_switched_off()
    entry = _linux_read()
    return (
        bool(entry)
        and entry.get("Hidden", "").lower() != "true"
        and entry.get("X-GNOME-Autostart-enabled", "").lower() != "false"
    )


def set_enabled(on: bool) -> None:
    """Raises OSError if the system entry can't be changed."""
    if sys.platform == "win32":
        _win_write(on)
    elif on:
        path = _linux_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, _desktop_entry(command()))
    else:
        _linux_path().unlink(missing_ok=True)


def repair() -> None:
    """Point the entry at this copy if the one it starts is gone, for example after moving the app folder."""
    try:
        if not supported() or not is_enabled():
            return
        program = _registered_program()
        if program and not os.path.exists(program):
            set_enabled(True)
            _LOG.info("Start at login pointed to missing %s; updated it", program)
    except OSError as exc:
        _LOG.warning("Could not check the start at login entry: %s", exc)


def _registered_program() -> str:
    if sys.platform == "win32":
        value = str(_win_read(_RUN_KEY) or "")
        return value[1:].split('"', 1)[0] if value.startswith('"') else value.split(" ", 1)[0]
    return _linux_read().get("TryExec", "").replace("\\\\", "\\")


# ---- Windows ---------------------------------------------------------------------------
def _win_read(key: str):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return winreg.QueryValueEx(k, _VALUE)[0]
    except FileNotFoundError:
        return None


def _win_switched_off() -> bool:
    state = _win_read(_APPROVED_KEY)
    return isinstance(state, bytes) and bool(state) and state[0] % 2 == 1


def _win_write(on: bool) -> None:
    import winreg

    if on:
        # Always quote the program: an unquoted path with spaces is ambiguous.
        program, *args = command()
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            winreg.SetValueEx(k, _VALUE, 0, winreg.REG_SZ, f'"{program}" {subprocess.list2cmdline(args)}')
    # Clear Task Manager's note too, or an entry it switched off would stay off.
    for key in (_APPROVED_KEY,) if on else (_RUN_KEY, _APPROVED_KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, _VALUE)
        except FileNotFoundError:
            pass


# ---- Linux -----------------------------------------------------------------------------
def _linux_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or ""
    root = Path(base) if os.path.isabs(base) else Path.home() / ".config"
    return root / "autostart" / _DESKTOP_FILE


def _linux_read() -> dict[str, str]:
    try:
        text = _linux_path().read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {}
    pairs = (line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))
    return {k.strip(): v.strip() for k, v in pairs}


def _exec_quote(arg: str) -> str:
    """Quote one Exec argument as the Desktop Entry spec asks: shell-like quoting, then string escaping."""
    for ch in '\\"`$':
        arg = arg.replace(ch, "\\" + ch)
    return '"' + arg.replace("\\", "\\\\").replace("%", "%%") + '"'


def _desktop_entry(cmd: list[str]) -> str:
    program = cmd[0].replace("\\", "\\\\")
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Reolink Desktop\n"
        "Comment=Camera alerts in the system tray\n"
        f"TryExec={program}\n"
        f"Exec={' '.join(_exec_quote(a) for a in cmd)}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def wait_for_tray(cancelled: Callable[[], bool], seconds: float = 20) -> None:
    """At login the app can start before the Linux desktop's tray does. Give the tray time to appear.

    Call before anything asks Qt about the tray, because Qt looks for it once and remembers the answer.
    """
    if not sys.platform.startswith("linux"):
        return
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtDBus import QDBusConnection

    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return
    deadline = time.monotonic() + seconds
    loop = QEventLoop()
    timer = QTimer(interval=250)

    def ready() -> bool:
        return cancelled() or time.monotonic() > deadline or bus.interface().isServiceRegistered(_TRAY_SERVICE).value()

    timer.timeout.connect(lambda: ready() and loop.quit())
    if not ready():
        timer.start()
        loop.exec()
        timer.stop()
