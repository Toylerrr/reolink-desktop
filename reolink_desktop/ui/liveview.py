"""Live View: multi-camera grid with per-tile RTSP streams (snapshot fallback)."""
from __future__ import annotations

import datetime as dt
import logging
import math
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSize, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QImage
from PySide6.QtWidgets import QComboBox, QGridLayout, QHBoxLayout, QLabel, QMenu, QVBoxLayout, QWidget

from reolink_desktop.camera import LENS_OFFSET
from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import icons
from reolink_desktop.ui.common import tool_button
from reolink_desktop.ui.controls import ControlPanel
from reolink_desktop.ui.avstream import AV_AVAILABLE, AvStream
from reolink_desktop.ui.video import MediaPipe, VideoSurface

_LOG = logging.getLogger(__name__)

LAYOUTS = [1, 4, 9, 16]
SNAPSHOT_MS = 1000
FIRST_FRAME_TIMEOUT_MS = 30000

Slot_ = Optional[tuple[str, int]]
EMPTY_TEXT = "Select this tile, then click a camera on the left"


class LiveTile(VideoSurface):
    """One grid cell. Streams RTSP via Qt Multimedia, or polls snapshots as a fallback."""

    def __init__(self, manager: DeviceManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.show_border = True
        self.slot: Slot_ = None
        self.stream = "sub"
        self.mode = "idle"  # idle | stream | snapshot
        self._gen = 0
        self._snap_busy = False
        self.pipe = MediaPipe(self)
        self.pipe.frame.connect(self.set_frame)
        self.pipe.failed.connect(self._stream_failed)
        self.pipe.first_frame.connect(self._watchdog_stop)
        self.want_audio = False  # audio needs Qt's player; PyAV is used for video-only live view
        self.av: Optional[AvStream] = None
        if AV_AVAILABLE:
            self.av = AvStream(self)
            self.av.frame.connect(self._av_frame)
            self.av.first_frame.connect(self._watchdog_stop)
            self.av.status.connect(self._av_status)
        self._watchdog = QTimer(self, singleShot=True, interval=FIRST_FRAME_TIMEOUT_MS)
        self._watchdog.timeout.connect(lambda: self._stream_failed("no video received"))
        self._snap_timer = QTimer(self, interval=SNAPSHOT_MS)
        self._snap_timer.timeout.connect(self._snapshot_tick)
        self.clear(EMPTY_TEXT)
        self.zoom_changed.connect(lambda _z: self._update_target())

    # ---- lifecycle -----------------------------------------------------------
    def assign(self, slot: Slot_, stream: str) -> None:
        if slot == self.slot and stream == self.stream and self.mode != "idle":
            return
        self.stop()
        if slot != self.slot:
            self.reset_zoom()
        self.slot, self.stream = slot, stream
        if slot is None:
            self.set_overlay(title="", badges=[])
            self.clear(EMPTY_TEXT)
            return
        self.start()

    def start(self) -> None:
        self.stop()
        if self.slot is None:
            return
        dev = self.manager.get(self.slot[0])
        ch_info = dev.channel(self.slot[1]) if dev else None
        title = ch_info["name"] if ch_info else ""
        self.set_overlay(title=title)
        if dev is None or dev.status != "connected":
            self.clear("Device offline" if dev else "Removed device")
            self.mode = "idle"
            return
        if ch_info is not None and not ch_info.get("online", True):
            self.clear(f"{title}\nCamera offline")
            self.mode = "idle"
            return
        self._gen += 1
        gen = self._gen
        self.mode = "stream"
        self.clear("Connecting…")
        ch, stream = self.slot[1], self.stream
        battery = bool(ch_info and ch_info["caps"].get("battery"))
        if battery:
            self._start_snapshots()
            return
        self.manager.run(
            self.slot[0],
            lambda s: s.rtsp_url(ch, stream),
            on_done=lambda url: self._got_url(gen, url),
            on_error=lambda _e: gen == self._gen and self._start_snapshots(),
        )

    def stop(self) -> None:
        self._gen += 1
        self._watchdog.stop()
        self._snap_timer.stop()
        if self.mode == "stream":
            self.pipe.stop()
            if self.av:
                self.av.stop()
        self.mode = "idle"

    def _got_url(self, gen: int, url: Optional[str]) -> None:
        if gen != self._gen:
            return
        if not url:
            self._start_snapshots()
            return
        if self.av is not None and not self.want_audio:
            self._update_target()
            self.av.play(url)
        else:
            self.pipe.play(url)
        self._watchdog.start()

    def _av_frame(self, img: QImage) -> None:
        if self.mode == "stream":
            self.set_frame(img)
        if self.av:
            self.av.frame_consumed()

    def _av_status(self, text: str) -> None:
        if self.mode == "stream" and self.current_image() is None:
            self.set_overlay(placeholder=text)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self._update_target()

    def _update_target(self) -> None:
        # decode at a higher resolution when zoomed in, so the zoomed picture stays sharp
        if self.av:
            k = self.devicePixelRatioF() * self.zoom
            self.av.set_target(int(self.width() * k), int(self.height() * k))

    def _watchdog_stop(self) -> None:
        self._watchdog.stop()

    def _stream_failed(self, reason: str) -> None:
        if self.mode != "stream":
            return
        _LOG.info("Stream failed (%s), falling back to snapshots", reason)
        self.pipe.stop()
        if self.av:
            self.av.stop()
        self._start_snapshots()

    def _start_snapshots(self) -> None:
        self.mode = "snapshot"
        self._snap_busy = False
        self._snapshot_tick()
        self._snap_timer.start()

    def _snapshot_tick(self) -> None:
        if self._snap_busy or self.slot is None or not self.isVisible():
            return
        self._snap_busy = True
        gen = self._gen
        ch, stream = self.slot[1], self.stream

        def done(data: Optional[bytes]) -> None:
            self._snap_busy = False
            if gen == self._gen and data:
                img = QImage.fromData(data)
                if not img.isNull():
                    self.set_frame(img)

        def fail(_e) -> None:
            self._snap_busy = False

        dev = self.manager.get(self.slot[0])
        if dev and dev.service and dev.status == "connected":
            self.manager.bridge.submit(dev.service.snapshot(ch, stream), done, fail)
        else:
            self._snap_busy = False

    def refresh_overlay(self) -> None:
        if self.slot is None:
            return
        dev = self.manager.get(self.slot[0])
        info = dev.channel(self.slot[1]) if dev else None
        if not info:
            return
        state = info.get("state", {})
        badges = [t.replace("_", "/").title() for t, on in state.get("ai", {}).items() if on]
        if state.get("motion") and not badges:
            badges = ["Motion"]
        self.set_overlay(title=info["name"], badges=badges)


class LiveView(QWidget):
    fullscreen_toggled = Signal()
    selection_changed = Signal(object)  # (dev_id, ch) or None

    def __init__(self, manager: DeviceManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.layout_n = 4
        self._prev_layout = 4
        self.page = 0
        self.slots: list[Slot_] = []
        self.selected_index = 0
        self.quality = "auto"
        self.muted = True
        self.tiles: list[LiveTile] = []
        self._auto_filled = False

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        center = QWidget()
        cl = QVBoxLayout(center)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        self.grid_host = QWidget()
        self.grid_host.setStyleSheet("background:#000;")
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(2)
        cl.addWidget(self.grid_host, 1)
        cl.addWidget(self._build_bottom_bar())
        root.addWidget(center, 1)

        self.panel = ControlPanel(manager)
        self.panel.setVisible(False)
        self.panel.closed.connect(lambda: self.btn_panel.setChecked(False))
        root.addWidget(self.panel)

        manager.device_updated.connect(self._device_updated)
        manager.devices_changed.connect(self._devices_changed)
        self._rebuild_grid()

    # ---- bottom toolbar --------------------------------------------------
    def _build_bottom_bar(self) -> QWidget:
        bar = QWidget(objectName="bottomBar")
        bar.setFixedHeight(52)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(4)

        self.btn_layout = tool_button("grid-4", "Layout")
        self.btn_layout.setPopupMode(self.btn_layout.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.btn_layout)
        group = QActionGroup(menu)
        for n in LAYOUTS:
            act = QAction(icons.icon(f"grid-{n}"), f"{n} camera{'s' if n > 1 else ''}", menu, checkable=True)
            act.setChecked(n == self.layout_n)
            act.triggered.connect(lambda _=False, n=n: self.set_layout(n))
            group.addAction(act)
            menu.addAction(act)
        self.btn_layout.setMenu(menu)
        self._layout_actions = group
        self.btn_layout.setStyleSheet("QToolButton::menu-indicator { image: none; }")

        self.btn_prev = tool_button("chevron-left", "Previous page")
        self.btn_next = tool_button("chevron-right", "Next page")
        self.btn_refresh = tool_button("refresh", "Reconnect streams")
        self.lbl_page = QLabel()
        self.lbl_page.setStyleSheet("color:#8b919c; padding-left:6px;")
        self.btn_prev.clicked.connect(lambda: self.set_page(self.page - 1))
        self.btn_next.clicked.connect(lambda: self.set_page(self.page + 1))
        self.btn_refresh.clicked.connect(self.restart_streams)
        for w in (self.btn_layout, self.btn_prev, self.btn_next, self.btn_refresh, self.lbl_page):
            lay.addWidget(w)
        lay.addStretch(1)
        self.lbl_selected = QLabel()
        self.lbl_selected.setStyleSheet("color:#c9ccd1;")
        lay.addWidget(self.lbl_selected)
        lay.addStretch(1)

        self.cmb_quality = QComboBox()
        self.cmb_quality.addItem("Auto quality", "auto")
        self.cmb_quality.addItem("Clear (main)", "main")
        self.cmb_quality.addItem("Fluent (sub)", "sub")
        self.cmb_quality.setToolTip("Stream quality")
        self.cmb_quality.currentIndexChanged.connect(self._quality_changed)
        self.btn_snapshot = tool_button("camera", "Save snapshot of selected camera")
        self.btn_snapshot.clicked.connect(self.save_snapshot)
        self.btn_audio = tool_button("volume-x", "Audio (selected camera)", checkable=True)
        self.btn_audio.toggled.connect(self._audio_toggled)
        self.btn_panel = tool_button("sliders", "PTZ and camera controls", checkable=True)
        self.btn_panel.toggled.connect(self._panel_toggled)
        self.btn_full = tool_button("fullscreen", "Full screen (Esc to exit)")
        self.btn_full.clicked.connect(self.fullscreen_toggled)
        for w in (self.cmb_quality, self.btn_snapshot, self.btn_audio, self.btn_panel, self.btn_full):
            lay.addWidget(w)
        return bar

    # ---- grid management -----------------------------------------------------
    def _pages(self) -> int:
        return max(1, math.ceil(len(self.slots) / self.layout_n))

    def _stream_for_layout(self) -> str:
        if self.quality != "auto":
            return self.quality
        return "main" if self.layout_n == 1 else "sub"

    def _rebuild_grid(self) -> None:
        n = self.layout_n
        cols = int(math.sqrt(n))
        while len(self.tiles) < n:
            idx = len(self.tiles)
            tile = LiveTile(self.manager)
            tile.clicked.connect(lambda i=idx: self.select_tile(i))
            tile.double_clicked.connect(lambda i=idx: self._tile_double_clicked(i))
            tile.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            tile.customContextMenuRequested.connect(lambda pos, i=idx: self._tile_menu(i, pos))
            self.tiles.append(tile)
        for tile in self.tiles:
            self.grid.removeWidget(tile)
            tile.hide()
        for i in range(len(self.tiles)):
            if i >= n:
                self.tiles[i].assign(None, "sub")
        for i in range(n):
            self.grid.addWidget(self.tiles[i], i // cols, i % cols)
            self.tiles[i].show()
        for r in range(4):
            self.grid.setRowStretch(r, 1 if r < cols else 0)
            self.grid.setColumnStretch(r, 1 if r < cols else 0)
        self._icon_for_layout()
        self._apply_page()

    def _icon_for_layout(self) -> None:
        self.btn_layout.setIcon(icons.icon(f"grid-{self.layout_n}"))
        for act in self._layout_actions.actions():
            act.setChecked(act.text().startswith(f"{self.layout_n} "))

    def _apply_page(self) -> None:
        self.page = max(0, min(self.page, self._pages() - 1))
        stream = self._stream_for_layout()
        base = self.page * self.layout_n
        for i in range(self.layout_n):
            idx = base + i
            slot = self.slots[idx] if idx < len(self.slots) else None
            self.tiles[i].assign(slot, stream)
            self.tiles[i].refresh_overlay()
        self.selected_index = min(self.selected_index, self.layout_n - 1)
        self.lbl_page.setText(f"Page {self.page + 1}/{self._pages()}")
        self.btn_prev.setEnabled(self.page > 0)
        self.btn_next.setEnabled(self.page < self._pages() - 1)
        self.select_tile(self.selected_index)

    def set_layout(self, n: int) -> None:
        if n == self.layout_n:
            self._icon_for_layout()
            return
        first = self.page * self.layout_n + self.selected_index
        self.layout_n = n
        self.page = first // n
        self.selected_index = first % n
        self._rebuild_grid()

    def set_page(self, page: int) -> None:
        self.page = page
        self._apply_page()

    def restart_streams(self) -> None:
        for tile in self.tiles[: self.layout_n]:
            tile.start()

    def stop_all(self) -> None:
        for tile in self.tiles:
            tile.stop()

    def resume(self) -> None:
        for tile in self.tiles[: self.layout_n]:
            if tile.mode == "idle":
                tile.start()

    # ---- selection -------------------------------------------------------------
    def selected_tile(self) -> LiveTile:
        return self.tiles[self.selected_index]

    def select_tile(self, i: int) -> None:
        self.selected_index = i
        for j, tile in enumerate(self.tiles):
            tile.set_selected(j == i and self.layout_n > 1)
            tile.pipe.set_muted(j != i or self.muted)
        slot = self.tiles[i].slot
        self.panel.set_channel(slot)
        dev = self.manager.get(slot[0]) if slot else None
        info = dev.channel(slot[1]) if dev and slot else None
        self.lbl_selected.setText(f"{dev.title} · {info['name']}" if dev and info else "")
        self.selection_changed.emit(slot)

    def _tile_double_clicked(self, i: int) -> None:
        if self.layout_n == 1:
            self.set_layout(self._prev_layout if self._prev_layout != 1 else 4)
        else:
            self._prev_layout = self.layout_n
            self.selected_index = i
            self.set_layout(1)

    def show_channel(self, dev_id: str, ch: int) -> None:
        """Called when a camera is clicked in the sidebar."""
        slot = (dev_id, ch)
        if slot in self.slots:
            idx = self.slots.index(slot)
            self.page = idx // self.layout_n
            self.selected_index = idx % self.layout_n
            self._apply_page()
            return
        idx = self.page * self.layout_n + self.selected_index
        while len(self.slots) <= idx:
            self.slots.append(None)
        self.slots[idx] = slot
        self._apply_page()
        # Move the selection to the next empty tile so repeated clicks fill the grid.
        for j in range(self.layout_n):
            k = self.page * self.layout_n + j
            if k >= len(self.slots) or self.slots[k] is None:
                self.select_tile(j)
                break

    def _tile_menu(self, i: int, pos) -> None:
        self.select_tile(i)
        tile = self.tiles[i]
        menu = QMenu(self)
        if tile.slot is not None:
            menu.addAction(icons.icon("sliders"), "Controls", lambda: self.btn_panel.setChecked(True))
            menu.addAction(icons.icon("camera"), "Save snapshot", self.save_snapshot)
            menu.addAction(icons.icon("refresh"), "Reconnect stream", tile.start)
            if tile.zoom > 1:
                menu.addAction(icons.icon("zoom-out"), "Reset zoom (middle-click)", tile.reset_zoom)
            dev = self.manager.get(tile.slot[0])
            info = dev.channel(tile.slot[1]) if dev else None
            if info and info.get("lens"):
                other = info["channel"] + LENS_OFFSET if info["lens"] == "wide" else info["base"]
                label = "Switch to tracking lens" if info["lens"] == "wide" else "Switch to wide lens"
                menu.addAction(icons.icon("camera"), label, lambda: self._replace_slot(i, (tile.slot[0], other)))
            menu.addAction(icons.icon("grid-1" if self.layout_n > 1 else "grid-4"),
                           "Single view" if self.layout_n > 1 else "Back to grid", lambda: self._tile_double_clicked(i))
            menu.addSeparator()
            menu.addAction(icons.icon("x"), "Remove from view", self.clear_selected_tile)
        else:
            menu.addAction("Empty tile: click a camera on the left to show it here").setEnabled(False)
        menu.exec(tile.mapToGlobal(pos))

    def _replace_slot(self, i: int, slot: tuple[str, int]) -> None:
        idx = self.page * self.layout_n + i
        while len(self.slots) <= idx:
            self.slots.append(None)
        self.slots[idx] = slot
        self._apply_page()

    def clear_selected_tile(self) -> None:
        idx = self.page * self.layout_n + self.selected_index
        if idx < len(self.slots):
            self.slots[idx] = None
            self._apply_page()

    # ---- device events ---------------------------------------------------------
    def _devices_changed(self) -> None:
        self.slots = [s for s in self.slots if s is None or s[0] in self.manager.devices]
        self._apply_page()

    def _device_updated(self, dev_id: str) -> None:
        dev = self.manager.get(dev_id)
        if dev is None:
            return
        if dev.status == "connected" and not self._auto_filled:
            self._autofill()
        for tile in self.tiles[: self.layout_n]:
            if tile.slot and tile.slot[0] == dev_id:
                if dev.status == "connected" and tile.mode == "idle":
                    tile.start()
                elif dev.status != "connected" and tile.mode != "idle":
                    tile.stop()
                    tile.clear("Device offline")
                tile.refresh_overlay()
        if self.selected_tile().slot and self.selected_tile().slot[0] == dev_id:
            self.panel.refresh()

    def _autofill(self) -> None:
        """Fill the grid with every online channel the first time devices connect."""
        if any(self.slots):
            self._auto_filled = True
            return
        if any(d.status == "connecting" for d in self.manager.devices.values()):
            QTimer.singleShot(1500, self._autofill_late)
            return
        self._autofill_late()

    def _autofill_late(self) -> None:
        if self._auto_filled or any(self.slots):
            self._auto_filled = True
            return
        self._auto_filled = True
        for dev_id, dev in self.manager.devices.items():
            if dev.status != "connected":
                continue
            for info in dev.channels:
                if info.get("online", True):
                    self.slots.append((dev_id, info["channel"]))
        n = len(self.slots)
        self.layout_n = next((l for l in LAYOUTS if l >= n), 16) if n else 4
        self._rebuild_grid()

    # ---- toolbar actions ---------------------------------------------------------
    def _quality_changed(self) -> None:
        self.quality = self.cmb_quality.currentData()
        self._apply_page()

    def _audio_toggled(self, on: bool) -> None:
        self.muted = not on
        self.btn_audio.setIcon(icons.icon("volume" if on else "volume-x"))
        for i, tile in enumerate(self.tiles):
            want = on and i == self.selected_index
            if tile.want_audio != want and tile.av is not None:
                tile.want_audio = want
                if tile.mode == "stream":
                    tile.start()
        self.select_tile(self.selected_index)

    def _panel_toggled(self, on: bool) -> None:
        self.panel.setVisible(on)
        self.panel.set_channel(self.selected_tile().slot)

    def open_panel_for(self, dev_id: str, ch: int) -> None:
        self.show_channel(dev_id, ch)
        slot = (dev_id, ch)
        if slot in self.slots:
            idx = self.slots.index(slot)
            self.select_tile(idx % self.layout_n)
        self.btn_panel.setChecked(True)

    def save_snapshot(self) -> Optional[Path]:
        tile = self.selected_tile()
        img = tile.current_image()
        if img is None or tile.slot is None:
            self.manager.message.emit("No image to save yet", True)
            return None
        return save_image(self.manager, img, tile.title)


def snapshot_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation) or str(Path.home())
    path = Path(base) / "ReolinkDesktop"
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_image(manager: DeviceManager, img: QImage, title: str) -> Optional[Path]:
    safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in title).strip() or "camera"
    path = snapshot_dir() / f"{safe}_{dt.datetime.now():%Y%m%d_%H%M%S}.jpg"
    if img.save(str(path), "JPG", 92):
        manager.message.emit(f"Saved {path}", False)
        return path
    manager.message.emit("Could not save snapshot", True)
    return None
