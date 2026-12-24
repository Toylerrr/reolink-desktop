"""Keeps only one copy of the app running per user.

The first copy takes a lock file in the config folder and listens on a local socket
(a named pipe on Windows). A second copy finds the lock taken, asks the first copy
over the socket to show its window, and exits. The lock file holds the owner's PID,
so a lock left behind by a crash is detected and taken over.
"""
from __future__ import annotations

import getpass
import hashlib
import logging
import sys
import time
from typing import Callable

from PySide6.QtCore import QLockFile, QObject
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from reolink_desktop.config import config_dir

_LOG = logging.getLogger(__name__)
SHOW = b"show\n"


def _server_name() -> str:
    # Local server names are machine-wide (named pipes on Windows, /tmp sockets on Linux),
    # so make the name per user and per config folder.
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = ""
    key = f"{user}|{config_dir()}".encode("utf-8", "replace")
    return "ReolinkDesktop-" + hashlib.sha1(key).hexdigest()[:16]


class SingleInstance(QObject):
    """Create after QApplication. Call acquire(); if it returns False, exit."""

    def __init__(self, on_activate: Callable[[], None] | None = None) -> None:
        super().__init__()
        self.name = _server_name()
        self.on_activate = on_activate
        self._lock = QLockFile(str(config_dir() / "instance.lock"))
        # Never time out a live owner; a dead owner's PID still makes the lock stale.
        self._lock.setStaleLockTime(0)
        self._server: QLocalServer | None = None

    def acquire(self, show_other: bool = True) -> bool:
        """True if this is the only copy. False if another copy is running (it was asked to show itself).

        With show_other=False (a hidden start at login) a running copy is left as it is.
        """
        if self._lock.tryLock(200):
            self._listen()
            return True
        if not show_other:
            _LOG.info("Reolink Desktop is already running")
            return False
        _LOG.info("Reolink Desktop is already running; showing the existing window")
        # The other copy may still be starting up and not listening yet, so retry for a few seconds.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self._send_show():
                return False
            if self._lock.tryLock(0):  # the other copy quit in the meantime
                self._listen()
                return True
            time.sleep(0.25)
        _LOG.warning("Another copy holds %s but did not answer", self._lock.fileName())
        return False

    def release(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        self._lock.unlock()

    # ---- first copy -----------------------------------------------------------
    def _listen(self) -> None:
        # We hold the lock, so any existing socket file is left over from a crash.
        QLocalServer.removeServer(self.name)
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        server.newConnection.connect(self._accept)
        if not server.listen(self.name):
            _LOG.warning("Single-instance listener failed: %s", server.errorString())
            return
        self._server = server

    def _accept(self) -> None:
        while self._server is not None and self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(sock.deleteLater)

    def _read(self, sock: QLocalSocket) -> None:
        data = bytes(sock.readAll().data())
        if SHOW.strip() in data:
            self.activate()
        sock.disconnectFromServer()

    def activate(self) -> None:
        if self.on_activate is not None:
            self.on_activate()

    # ---- second copy -----------------------------------------------------------
    def _send_show(self) -> bool:
        if sys.platform == "win32":
            # Windows only lets the app that has the focus hand it over; let the running copy take it.
            try:
                import ctypes

                ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
            except Exception:  # noqa: BLE001
                pass
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        if not sock.waitForConnected(500):
            return False
        sock.write(SHOW)
        ok = sock.waitForBytesWritten(1000)
        sock.disconnectFromServer()
        if sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            sock.waitForDisconnected(500)
        return ok
