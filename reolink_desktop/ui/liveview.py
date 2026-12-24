"""Live View: multi-camera grid with per-tile streams (snapshot fallback)."""
from __future__ import annotations

import datetime as dt
import logging
import math
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSize, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QImage
from PySide6.QtWidgets import QComboBox, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QMenu, QVBoxLayout, QWidget

from reolink_desktop.camera import LENS_OFFSET, split_channel
from reolink_desktop.config import prefs
from reolink_desktop.devices import Device, DeviceManager
from reolink_desktop.ui import icons
from reolink_desktop.ui.common import tool_button
from reolink_desktop.ui.controls import ControlPanel
from reolink_desktop.ui.avstream import AV_AVAILABLE, AvStream
from reolink_desktop.ui.lenscheck import LensCheckDialog, chosen_lens
from reolink_desktop.ui.video import MediaPipe, VideoSurface

_LOG = logging.getLogger(__name__)

LAYOUTS = [1, 4, 9, 16]
SNAPSHOT_MS = 1000
FIRST_FRAME_TIMEOUT_MS = 30000

Slot_ = Optional[tuple[str, int]]
EMPTY_TEXT = "Select this tile, then click a camera on the left"


def offline_text(dev: Device) -> str:
    return "Device offline, reconnecting…" if dev.status == "reconnecting" else "Device offline"


class LiveTile(VideoSurface):
    """One grid cell. Streams over Baichuan or RTSP, or polls snapshots as a fallback."""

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
        self.rec_path: Optional[str] = None
        if AV_AVAILABLE:
            self.av = AvStream(self)
            self.av.recording_changed.connect(self._recording_changed)
            self.av.frame.connect(self._av_frame)
            self.av.first_frame.connect(self._watchdog_stop)
            self.av.status.connect(self._av_status)
        self.paused = False  # set while another tab is open or the window is in the tray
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
        if self.slot is None or self.paused:
            return
        dev = self.manager.get(self.slot[0])
        ch_info = dev.channel(self.slot[1]) if dev else None
        title = ch_info["name"] if ch_info else ""
        self.set_overlay(title=title)
        if dev is None or dev.status != "connected":
            self.clear(offline_text(dev) if dev else "Removed device")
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
        native = bool(prefs().get("hd_baichuan", True))
        lens = chosen_lens(*self.slot, stream) if ch >= LENS_OFFSET else None
        self.manager.run(
            self.slot[0],
            lambda s: s.live_sources(ch, stream, native, lens),
            on_done=lambda sources: self._got_sources(gen, sources),
            on_error=lambda _e: gen == self._gen and self._start_snapshots(),
        )

    def stop(self) -> None:
        if self.rec_path:
            self.stop_recording()
        self._gen += 1
        self._watchdog.stop()
        self._snap_timer.stop()
        if self.mode == "stream":
            self.pipe.stop()
            if self.av:
                self.av.stop()
        self.mode = "idle"

    def _got_sources(self, gen: int, sources: list) -> None:
        if gen != self._gen:
            return
        urls = [s for s in sources if isinstance(s, str)]  # all that Qt's player can use
        if self.av is not None and sources and not (self.want_audio and urls):
            self._update_target()
            self.av.play(sources)
        elif urls:
            self.pipe.play(urls[0])
        else:
            self._start_snapshots()
            return
        self._watchdog.start()

    def _av_frame(self, img: QImage) -> None:
        if self.mode == "stream":
            self.set_frame(img)
        if self.av:
            self.av.frame_consumed()

    def source_name(self) -> str:
        """How the picture gets here, or "" if there is none yet."""
        if self.mode == "snapshot":
            return "snapshots"
        if self.mode != "stream" or self.current_image() is None:
            return ""
        return (self.av.source_name if self.av else "") or "RTSP"

    def can_record(self) -> bool:
        return self.mode == "stream" and self.av is not None and not self.want_audio

    def start_recording(self, path: str) -> bool:
        if not self.can_record():
            return False
        self.av.start_recording(path)
        return True

    def stop_recording(self) -> None:
        if self.av:
            self.av.stop_recording()

    def _recording_changed(self, on: bool, info: str) -> None:
        self.rec_path = info if on else None
        self.refresh_overlay()
        if not on and info and not info.startswith("Could not"):
            self.manager.message.emit(f"Saved recording {info}", False)
        elif info.startswith("Could not"):
            self.manager.message.emit(info, True)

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
        state = info.get("state", {}) if dev.status == "connected" else {}  # nothing current while offline
        badges = [t.replace("_", "/").title() for t, on in state.get("ai", {}).items() if on]
        if state.get("motion") and not badges:
            badges = ["Motion"]
        if self.rec_path:
            badges = ["● REC", *badges]
        self.set_overlay(title=info["name"], badges=badges)


class LiveView(QWidget):
    fullscreen_toggled = Signal()
    selection_changed = Signal(object)  # (dev_id, ch) or None
    settings_requested = Signal(str, int)
    popout_requested = Signal(str, int)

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
        self.btn_saved = tool_button("bookmark", "Saved layouts")
        self.btn_saved.setPopupMode(self.btn_saved.ToolButtonPopupMode.InstantPopup)
        self.btn_saved.setStyleSheet("QToolButton::menu-indicator { image: none; }")
        self.saved_menu = QMenu(self.btn_saved)
        self.saved_menu.aboutToShow.connect(self._fill_saved_menu)
        self.btn_saved.setMenu(self.saved_menu)
        self.btn_tour = tool_button("tour", "Camera tour: cycle through pages / cameras", checkable=True)
        self.btn_tour.toggled.connect(self._tour_toggled)
        self.btn_tour.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_tour.customContextMenuRequested.connect(lambda _p: self._tour_menu())
        self._tour_timer = QTimer(self)
        self._tour_timer.timeout.connect(self._tour_step)
        for w in (self.btn_layout, self.btn_saved, self.btn_tour, self.btn_prev, self.btn_next, self.btn_refresh, self.lbl_page):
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
        self.btn_popout = tool_button("popout", "Open selected camera in its own window")
        self.btn_popout.clicked.connect(self.pop_out)
        self.btn_full = tool_button("fullscreen", "Full screen (Esc to exit)")
        self.btn_full.clicked.connect(self.fullscreen_toggled)
        self.btn_record = tool_button("record", "Record selected camera to MP4", checkable=True)
        self.btn_record.setIcon(icons.icon("record", "#c9ccd1", "#ff4d4f"))
        self.btn_record.toggled.connect(self._record_toggled)
        self.btn_talk = tool_button("mic", "Talk through the selected camera's speaker (experimental)", checkable=True)
        self.btn_talk.setIcon(icons.icon("mic", "#c9ccd1", "#ff4d4f"))
        self.btn_talk.toggled.connect(self._talk_toggled)
        self._talk = None  # (session, stop_mic, label)
        for w in (self.cmb_quality, self.btn_snapshot, self.btn_record, self.btn_audio, self.btn_talk, self.btn_panel, self.btn_popout, self.btn_full):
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
        self._remember()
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

    # ---- two-way talk (experimental) ------------------------------------------------
    def _talk_toggled(self, on: bool) -> None:
        if not on:
            self.stop_talk()
            return
        slot = self.selected_tile().slot
        dev = self.manager.get(slot[0]) if slot else None
        if dev is None or dev.service is None or dev.status != "connected":
            self.manager.message.emit("Select a connected camera to talk", True)
            self._set_talk_button(False)
            return
        from reolink_desktop.talk import TalkError, TalkSession, make_microphone

        ch, _lens = split_channel(slot[1])
        info = dev.channel(slot[1])
        label = info["name"].replace(" (Wide)", "").replace(" (Tracking)", "") if info else f"channel {ch + 1}"
        try:
            host = dev.service.host
        except Exception:  # noqa: BLE001
            host = None
        if host is None or getattr(host, "baichuan", None) is None:
            self.manager.message.emit("Talk isn't available for this device", True)
            self._set_talk_button(False)
            return
        session = TalkSession(host, ch, self.manager.bridge.loop)
        self.btn_talk.setEnabled(False)
        self.btn_talk.setToolTip("Starting talk…")

        def started(fmt) -> None:
            self.btn_talk.setEnabled(True)
            if not self.btn_talk.isChecked():
                self.manager.bridge.submit(session.stop())
                return
            try:
                _src, _io, stop_mic = make_microphone(session.push_pcm, fmt.sample_rate)
            except TalkError as exc:
                self.manager.bridge.submit(session.stop())
                self.manager.message.emit(str(exc), True)
                self._set_talk_button(False)
                return
            self._talk = (session, stop_mic, label)
            self.btn_talk.setToolTip(f"Talking to {label}. Click to stop.")
            self.manager.message.emit(
                f"Talking to {label} ({fmt.sample_rate // 1000} kHz, {fmt.length_per_encoder} per block). "
                "Click the microphone again to stop.", False)

        def failed(exc) -> None:
            self.btn_talk.setEnabled(True)
            self.manager.message.emit(f"Talk: {exc}", True)
            self._set_talk_button(False)

        self.manager.bridge.submit(session.start(), started, failed)

    def _set_talk_button(self, on: bool) -> None:
        self.btn_talk.blockSignals(True)
        self.btn_talk.setChecked(on)
        self.btn_talk.blockSignals(False)
        self.btn_talk.setToolTip("Talk through the selected camera's speaker (experimental)")

    def stop_talk(self) -> None:
        self._set_talk_button(False)
        if self._talk is None:
            return
        session, stop_mic, label = self._talk
        self._talk = None
        stop_mic()

        def done(err) -> None:
            if err:
                self.manager.message.emit(f"Talk to {label} ended with an error: {err}", True)
            else:
                self.manager.message.emit(f"Stopped talking to {label}", False)

        self.manager.bridge.submit(session.stop(), done)

    def stop_all(self) -> None:
        self.stop_talk()
        for tile in self.tiles:
            tile.paused = True
            tile.stop()

    def resume(self) -> None:
        for tile in self.tiles:
            tile.paused = False
        for tile in self.tiles[: self.layout_n]:
            if tile.mode == "idle":
                tile.start()

    # ---- selection -------------------------------------------------------------
    def selected_tile(self) -> LiveTile:
        return self.tiles[self.selected_index]

    def select_tile(self, i: int) -> None:
        if self._talk is not None and self.tiles[i].slot != self.tiles[self.selected_index].slot:
            self.stop_talk()
        self.selected_index = i
        for j, tile in enumerate(self.tiles):
            tile.set_selected(j == i and self.layout_n > 1)
            tile.pipe.set_muted(j != i or self.muted)
        slot = self.tiles[i].slot
        self.panel.set_channel(slot)
        dev = self.manager.get(slot[0]) if slot else None
        info = dev.channel(slot[1]) if dev and slot else None
        self.lbl_selected.setText(f"{dev.title} · {info['name']}" if dev and info else "")
        self.btn_record.blockSignals(True)
        self.btn_record.setChecked(bool(self.tiles[i].rec_path))
        self.btn_record.blockSignals(False)
        self.selection_changed.emit(slot)
        self._remember()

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
            menu.addAction(icons.icon("sliders"), "Controls (PTZ, lights)", lambda: self.btn_panel.setChecked(True))
            menu.addAction(icons.icon("gear"), "Camera settings…", lambda: self.settings_requested.emit(*tile.slot))
            menu.addAction(icons.icon("popout"), "Open in its own window", self.pop_out)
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
                if AV_AVAILABLE and dev.service and dev.service.lens_candidates(info["base"]):
                    menu.addAction(icons.icon("camera"), "Find the tracking lens over Baichuan…",
                                   lambda: self._check_lens(tile.slot[0], info["base"]))
            menu.addAction(icons.icon("grid-1" if self.layout_n > 1 else "grid-4"),
                           "Single view" if self.layout_n > 1 else "Back to grid", lambda: self._tile_double_clicked(i))
            if tile.source_name():
                menu.addAction(f"Video source: {tile.source_name()}").setEnabled(False)
            menu.addSeparator()
            menu.addAction(icons.icon("x"), "Remove from view", self.clear_selected_tile)
        else:
            menu.addAction("Empty tile: click a camera on the left to show it here").setEnabled(False)
        menu.exec(tile.mapToGlobal(pos))

    def pop_out(self) -> None:
        slot = self.selected_tile().slot
        if slot is None:
            self.manager.message.emit("Select a camera first", True)
        else:
            self.popout_requested.emit(*slot)

    def _check_lens(self, dev_id: str, ch: int) -> None:
        if LensCheckDialog(self.manager, dev_id, ch, self).exec():
            self.manager.message.emit("Saved how to show the tracking lens", False)
            for tile in self.tiles[: self.layout_n]:
                if tile.slot == (dev_id, ch + LENS_OFFSET) and tile.mode != "idle":
                    tile.start()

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
                if dev.status == "connected":
                    # streams are stopped on purpose while another tab is open or the app is in the tray
                    if tile.mode == "idle" and self.isVisible():
                        tile.start()
                else:
                    tile.stop()
                    tile.clear(offline_text(dev))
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
        last = prefs().get("last_view")
        if last and self._load_view(last):
            return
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

    # ---- recording -----------------------------------------------------------------
    def _record_toggled(self, on: bool) -> None:
        tile = self.selected_tile()
        if not on:
            tile.stop_recording()
            return
        if tile.slot is None or not tile.can_record():
            self.btn_record.blockSignals(True)
            self.btn_record.setChecked(False)
            self.btn_record.blockSignals(False)
            why = "Select a camera first" if tile.slot is None else "Recording needs the live video stream (not snapshots, and turn audio off)"
            self.manager.message.emit(why, True)
            return
        safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in tile.title).strip() or "camera"
        path = recordings_dir() / f"{safe}_{dt.datetime.now():%Y%m%d_%H%M%S}.mp4"
        tile.start_recording(str(path))
        self.manager.message.emit(f"Recording {tile.title}… (starts at the next keyframe)", False)

    # ---- saved layouts / last view -------------------------------------------------
    def _view_state(self) -> dict:
        return {"n": self.layout_n, "page": self.page, "slots": [list(s) if s else None for s in self.slots]}

    def _remember(self) -> None:
        if self._auto_filled:
            prefs().set("last_view", self._view_state())

    def _load_view(self, state: dict) -> bool:
        slots = [tuple(s) if s and s[0] in self.manager.devices else None for s in state.get("slots", [])]
        if not any(slots):
            return False
        self.slots = slots
        self.layout_n = state.get("n", 4) if state.get("n") in LAYOUTS else 4
        self.page = state.get("page", 0)
        self.selected_index = 0
        self._rebuild_grid()
        return True

    def _fill_saved_menu(self) -> None:
        menu = self.saved_menu
        menu.clear()
        menu.addAction(icons.icon("plus"), "Save current layout…", self._save_layout)
        layouts: dict = prefs().get("layouts", {})
        if layouts:
            menu.addSeparator()
            for name in sorted(layouts):
                menu.addAction(icons.icon(f"grid-{layouts[name].get('n', 4)}"), name, lambda n=name: self._apply_saved(n))
            delete = menu.addMenu(icons.icon("trash"), "Delete layout")
            for name in sorted(layouts):
                delete.addAction(name, lambda n=name: self._delete_saved(n))

    def _save_layout(self) -> None:
        name, ok = QInputDialog.getText(self, "Save layout", "Layout name:")
        if ok and name.strip():
            layouts = dict(prefs().get("layouts", {}))
            layouts[name.strip()] = self._view_state()
            prefs().set("layouts", layouts)
            self.manager.message.emit(f"Saved layout \"{name.strip()}\"", False)

    def _apply_saved(self, name: str) -> None:
        state = prefs().get("layouts", {}).get(name)
        if state and self._load_view(state):
            self._remember()
        else:
            self.manager.message.emit("Those cameras are no longer available", True)

    def _delete_saved(self, name: str) -> None:
        layouts = dict(prefs().get("layouts", {}))
        layouts.pop(name, None)
        prefs().set("layouts", layouts)

    # ---- tour -------------------------------------------------------------------------
    def _tour_interval(self) -> int:
        return int(prefs().get("tour_seconds", 15))

    def _tour_menu(self) -> None:
        menu = QMenu(self)
        for secs in (5, 10, 15, 30, 60):
            act = menu.addAction(f"Every {secs} s", lambda s_=secs: (prefs().set("tour_seconds", s_), self._tour_toggled(self.btn_tour.isChecked())))
            act.setCheckable(True)
            act.setChecked(secs == self._tour_interval())
        menu.exec(self.btn_tour.mapToGlobal(self.btn_tour.rect().topLeft()))

    def _tour_toggled(self, on: bool) -> None:
        self._tour_timer.stop()
        if on:
            self._tour_timer.start(self._tour_interval() * 1000)
            self.manager.message.emit(f"Camera tour on, every {self._tour_interval()} s (right-click the button to change)", False)

    def _tour_step(self) -> None:
        filled = [i for i, s in enumerate(self.slots) if s]
        if not filled:
            return
        if self._pages() > 1:
            self.set_page((self.page + 1) % self._pages())
        elif len(filled) > 1:
            # one page: show each camera full size in turn
            if self.layout_n != 1:
                self._prev_layout = self.layout_n
            cur = self.page * self.layout_n + self.selected_index
            nxt = next((i for i in filled if i > cur), filled[0])
            self.layout_n = 1
            self.page, self.selected_index = nxt, 0
            self._rebuild_grid()

    def save_snapshot(self) -> Optional[Path]:
        tile = self.selected_tile()
        img = tile.current_image()
        if img is None or tile.slot is None:
            self.manager.message.emit("No image to save yet", True)
            return None
        return save_image(self.manager, img, tile.title)


def recordings_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.MoviesLocation) or str(Path.home())
    path = Path(base) / "ReolinkDesktop"
    path.mkdir(parents=True, exist_ok=True)
    return path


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
