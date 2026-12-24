"""A camera in its own window, for example on a second monitor."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QByteArray, QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import QMenu, QVBoxLayout, QWidget

from reolink_desktop.camera import LENS_OFFSET
from reolink_desktop.config import prefs
from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import icons
from reolink_desktop.ui.liveview import LiveTile, offline_text, save_image

DEFAULT_SIZE = (960, 540)
QUALITIES = [("main", "Clear (main)"), ("sub", "Fluent (sub)")]


class PopoutWindow(QWidget):
    closed = Signal(object)  # the slot it was opened for

    def __init__(self, manager: DeviceManager, slot: tuple[str, int], main_window: Optional[QWidget] = None) -> None:
        super().__init__(None, Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.manager = manager
        self.slot = slot
        self.key = f"{slot[0]}:{slot[1]}"  # which window this is in the saved preferences
        self.setMinimumSize(240, 135)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.tile = LiveTile(manager)
        self.tile.show_border = False
        self.tile.double_clicked.connect(self.toggle_fullscreen)
        self.tile.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tile.customContextMenuRequested.connect(lambda pos: self.build_menu().exec(self.tile.mapToGlobal(pos)))
        lay.addWidget(self.tile)
        QShortcut(QKeySequence(Qt.Key.Key_F11), self, activated=self.toggle_fullscreen)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self._exit_fullscreen)

        saved = prefs().get("popouts", {}).get(self.key, {})
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(saved.get("on_top")))
        if not (saved.get("geometry") and self.restoreGeometry(QByteArray.fromBase64(saved["geometry"].encode()))):
            self._place(main_window)
        self.show_slot(slot, saved.get("stream", "main"))

    def _place(self, main_window: Optional[QWidget]) -> None:
        """First time: in the middle of another monitor, if there is one."""
        here = main_window.screen() if main_window else QGuiApplication.primaryScreen()
        area = next((s for s in QGuiApplication.screens() if s != here), here).availableGeometry()
        self.resize(min(DEFAULT_SIZE[0], area.width()), min(DEFAULT_SIZE[1], area.height()))
        self.move(area.center() - self.rect().center())

    def show_slot(self, slot: tuple[str, int], stream: str) -> None:
        self.tile.assign(slot, stream)
        self.refresh()

    def _info(self) -> Optional[dict]:
        dev = self.manager.get(self.tile.slot[0])
        return dev.channel(self.tile.slot[1]) if dev else None

    def refresh(self) -> None:
        dev, info = self.manager.get(self.tile.slot[0]), self._info()
        if dev and info:
            self.setWindowTitle(f"{info['name']} · {dev.title}")
        self.tile.refresh_overlay()

    def device_updated(self) -> None:
        dev = self.manager.get(self.tile.slot[0])
        if dev is None:
            return
        if dev.status != "connected":
            self.tile.stop()
            self.tile.clear(offline_text(dev))
        elif self.tile.mode == "idle":
            self.tile.start()
        self.refresh()

    # ---- menu ------------------------------------------------------------------
    def build_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        full = self.isFullScreen()
        menu.addAction(icons.icon("fullscreen"), "Leave full screen" if full else "Full screen (double-click)", self.toggle_fullscreen)
        top = menu.addAction("Always on top")
        top.setCheckable(True)
        top.setChecked(self._on_top())
        top.toggled.connect(self.set_on_top)
        audio = menu.addAction("Audio")
        audio.setCheckable(True)
        audio.setChecked(self.tile.want_audio)
        audio.toggled.connect(self.set_audio)
        quality = menu.addMenu("Stream quality")
        for stream, label in QUALITIES:
            act = quality.addAction(label, lambda s=stream: self.show_slot(self.tile.slot, s))
            act.setCheckable(True)
            act.setChecked(self.tile.stream == stream)
        menu.addSeparator()
        info = self._info()
        if info and info.get("lens"):
            wide = info["lens"] == "wide"
            other = info["channel"] + LENS_OFFSET if wide else info["base"]
            menu.addAction(icons.icon("camera"), "Switch to tracking lens" if wide else "Switch to wide lens",
                           lambda: self.show_slot((self.tile.slot[0], other), self.tile.stream))
        menu.addAction(icons.icon("camera"), "Save snapshot", self.save_snapshot)
        menu.addAction(icons.icon("refresh"), "Reconnect stream", self.tile.start)
        if self.tile.zoom > 1:
            menu.addAction(icons.icon("zoom-out"), "Reset zoom (middle-click)", self.tile.reset_zoom)
        menu.addSeparator()
        menu.addAction(icons.icon("x"), "Close window", self.close)
        return menu

    def _on_top(self) -> bool:
        return bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)

    def set_on_top(self, on: bool) -> None:
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, on)
        self.show()  # changing the flag hides the window

    def set_audio(self, on: bool) -> None:
        self.tile.want_audio = on
        self.tile.pipe.set_muted(not on)
        if self.tile.mode == "stream":
            self.tile.start()

    def save_snapshot(self) -> None:
        img = self.tile.current_image()
        if img is None:
            self.manager.message.emit("No image to save yet", True)
        else:
            save_image(self.manager, img, self.tile.title)

    # ---- window ----------------------------------------------------------------
    def toggle_fullscreen(self) -> None:
        self.setWindowState(self.windowState() ^ Qt.WindowState.WindowFullScreen)

    def _exit_fullscreen(self) -> None:
        if self.isFullScreen():
            self.toggle_fullscreen()

    def closeEvent(self, e) -> None:  # noqa: N802
        self.tile.stop()
        saved = dict(prefs().get("popouts", {}))
        saved[self.key] = {
            "geometry": bytes(self.saveGeometry().toBase64()).decode(),
            "on_top": self._on_top(),
            "stream": self.tile.stream,
        }
        prefs().set("popouts", saved)
        self.closed.emit(self.slot)
        super().closeEvent(e)


class Popouts(QObject):
    """The open camera windows, at most one per camera."""

    def __init__(self, manager: DeviceManager, main_window: QWidget) -> None:
        super().__init__(main_window)
        self.manager = manager
        self.main_window = main_window
        self.windows: dict[tuple[str, int], PopoutWindow] = {}
        manager.device_updated.connect(self._device_updated)
        manager.devices_changed.connect(self._devices_changed)

    def open(self, dev_id: str, ch: int) -> None:
        slot = (dev_id, ch)
        win = self.windows.get(slot)
        if win is None:
            win = self.windows[slot] = PopoutWindow(self.manager, slot, self.main_window)
            win.closed.connect(lambda s: self.windows.pop(s, None))
            win.show()
        elif win.isMinimized():
            win.setWindowState(win.windowState() & ~Qt.WindowState.WindowMinimized)
        win.raise_()
        win.activateWindow()

    def restart_streams(self) -> None:
        for win in self.windows.values():
            win.tile.start()

    def close_all(self) -> None:
        for win in list(self.windows.values()):
            win.close()

    def _device_updated(self, dev_id: str) -> None:
        for slot, win in self.windows.items():
            if slot[0] == dev_id:
                win.device_updated()

    def _devices_changed(self) -> None:
        for slot, win in list(self.windows.items()):
            if slot[0] not in self.manager.devices:
                win.close()
