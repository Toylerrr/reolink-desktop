"""Playback: pick a day on the calendar, pick a clip, watch / seek / download it."""
from __future__ import annotations

import datetime as dt
import logging
import re
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QDate, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QImage, QKeySequence, QShortcut, QTextCharFormat
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QProgressBar,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import icons, theme
from reolink_desktop.ui.common import calendar_widget, section_label, tool_button
from reolink_desktop.ui.exportbar import ExportBar
from reolink_desktop.ui.liveview import save_image
from reolink_desktop.ui.thumbs import ClipThumbnails
from reolink_desktop.ui.timeline import DayTimeline
from reolink_desktop.ui.video import MediaPipe, VideoSurface

_LOG = logging.getLogger(__name__)

FILTERS = ["All events", "Motion", "Person", "Vehicle", "Animal", "Doorbell", "Package", "Timer", "Manual"]
SPEEDS = [0.5, 1.0, 2.0, 4.0, 8.0]


def _fmt(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


class PlaybackView(QWidget):
    download_progress = Signal(int, int)

    def __init__(self, manager: DeviceManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.slot: Optional[tuple[str, int]] = None
        self.clips: list[dict] = []
        self.current: Optional[dict] = None
        self._url = ""
        self._seek_offset = 0.0  # seconds, for sources that can only seek by reloading
        self._req = 0
        self._dragging = False
        self._sim_pos = 0.0  # demo playback position
        self._pending_seek = 0.0
        self._marked_days: list[QDate] = []

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- center: video + transport ------------------------------------
        center = QWidget()
        cl = QVBoxLayout(center)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        self.surface = VideoSurface()
        self.surface.clear("Choose a camera on the left, then a day and a recording on the right.")
        self.surface.double_clicked.connect(self._toggle_play)
        cl.addWidget(self.surface, 1)

        # synced multi-camera strip: still frames of other cameras at the same moment
        self.sync_host = QWidget()
        self.sync_host.setStyleSheet("background:#000;")
        self.sync_host.setFixedHeight(170)
        self.sync_lay = QHBoxLayout(self.sync_host)
        self.sync_lay.setContentsMargins(0, 2, 0, 0)
        self.sync_lay.setSpacing(2)
        self.sync_host.hide()
        cl.addWidget(self.sync_host)
        self.sync_slots: list[tuple[str, int]] = []
        self.sync_tiles: list[VideoSurface] = []
        self._sync_busy: set[int] = set()
        self._sync_timer = QTimer(self, interval=3000)
        self._sync_timer.timeout.connect(self._sync_tick)
        self._pending_jump: Optional[dt.datetime] = None
        self._sync_placeholder: Optional[VideoSurface] = None

        seek_bar = QWidget(objectName="bottomBar")
        sl = QHBoxLayout(seek_bar)
        sl.setContentsMargins(14, 6, 14, 0)
        self.lbl_pos = QLabel("00:00")
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_dragging", True))
        self.slider.sliderReleased.connect(self._seek_released)
        self.lbl_dur = QLabel("00:00")
        for w in (self.lbl_pos, self.slider, self.lbl_dur):
            sl.addWidget(w, 1 if w is self.slider else 0)
        cl.addWidget(seek_bar)

        bar = QWidget(objectName="bottomBar")
        bar.setFixedHeight(52)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(10, 6, 10, 6)
        self.btn_play = tool_button("play", "Play / pause")
        self.btn_play.clicked.connect(self._toggle_play)
        self.btn_stop = tool_button("stop", "Stop")
        self.btn_stop.clicked.connect(self.stop)
        self.btn_back10 = QPushButton("−10s")
        self.btn_back10.setToolTip("Back 10 seconds (Left arrow)")
        self.btn_back10.clicked.connect(lambda: self.skip(-10))
        self.btn_fwd30 = QPushButton("+30s")
        self.btn_fwd30.setToolTip("Forward 30 seconds (Right arrow)")
        self.btn_fwd30.clicked.connect(lambda: self.skip(30))
        self.btn_prev = tool_button("chevron-left", "Previous (earlier) clip")
        self.btn_prev.clicked.connect(lambda: self._step_clip(+1))
        self.btn_next = tool_button("chevron-right", "Next (later) clip")
        self.btn_next.clicked.connect(lambda: self._step_clip(-1))
        self.cmb_speed = QComboBox()
        for s in SPEEDS:
            self.cmb_speed.addItem(f"{s:g}×", s)
        self.cmb_speed.setCurrentIndex(1)
        self.cmb_speed.setToolTip("Playback speed")
        self.cmb_speed.currentIndexChanged.connect(lambda: self.pipe.player.setPlaybackRate(self.cmb_speed.currentData()))
        for w in (self.btn_play, self.btn_stop, self.btn_back10, self.btn_fwd30, self.btn_prev, self.btn_next, self.cmb_speed):
            bl.addWidget(w)
        bl.addStretch(1)
        self.lbl_now = QLabel()
        self.lbl_now.setStyleSheet("color:#c9ccd1;")
        bl.addWidget(self.lbl_now)
        bl.addStretch(1)
        self.progress = QProgressBar()
        self.progress.setFixedWidth(120)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        self.progress.setStyleSheet(f"QProgressBar {{ background:{theme.HOVER}; border:none; border-radius:3px; }}"
                                    f"QProgressBar::chunk {{ background:{theme.ACCENT}; border-radius:3px; }}")
        self.progress.hide()
        self.cmb_method = QComboBox()
        self.cmb_method.addItem("Auto (recommended)", "auto")
        self.cmb_method.addItem("FLV", "FLV")
        self.cmb_method.addItem("MP4 (Playback)", "Playback")
        self.cmb_method.addItem("RTMP", "RTMP")
        self.cmb_method.setToolTip("How the recording is streamed from the device. Try another if a clip will not play.")
        self.cmb_method.currentIndexChanged.connect(lambda: self.current and self.play_clip(self.current))
        self.btn_snapshot = tool_button("camera", "Save current frame")
        self.btn_snapshot.clicked.connect(self._snapshot)
        self.btn_audio = tool_button("volume", "Audio", checkable=True)
        self.btn_audio.setChecked(True)
        self.btn_audio.toggled.connect(self._audio)
        self.btn_download = tool_button("download", "Download this clip (MP4)")
        self.btn_download.clicked.connect(self._download)
        self.btn_sync = tool_button("layers", "Synced view: show other cameras at the same moment", checkable=True)
        self.btn_sync.toggled.connect(self._sync_toggled)
        self.btn_export = tool_button("scissors", "Export part of the timeline: drag across it to choose the start and end", checkable=True)
        self.btn_export.toggled.connect(self._export_toggled)
        for w in (self.progress, self.btn_sync, self.cmb_method, self.btn_snapshot, self.btn_audio, self.btn_download, self.btn_export):
            bl.addWidget(w)
        cl.addWidget(bar)

        self.export_bar = ExportBar(manager)
        self.export_bar.hide()
        self.export_bar.closed.connect(self._export_closed)
        self.export_bar.started.connect(self.stop)
        self.export_bar.btn_export.clicked.connect(self._export)
        cl.addWidget(self.export_bar)

        tl_bar = QWidget(objectName="bottomBar")
        tl = QHBoxLayout(tl_bar)
        tl.setContentsMargins(10, 0, 10, 4)
        tl.setSpacing(2)
        zoom_box = QVBoxLayout()
        zoom_box.setSpacing(0)
        for name, tip, fn in (
            ("zoom-in", "Zoom in (or mouse wheel)", lambda: self.timeline.zoom(0.5)),
            ("zoom-out", "Zoom out", lambda: self.timeline.zoom(2.0)),
            ("grid-1", "Show whole day", lambda: self.timeline.fit_day()),
        ):
            b = tool_button(name, tip, size=16)
            b.clicked.connect(fn)
            zoom_box.addWidget(b)
        tl.addLayout(zoom_box)
        self.timeline = DayTimeline()
        self.timeline.setToolTip("Click to play from that moment. Scroll to zoom, drag to move. Shift+drag to choose a part to export.")
        self.timeline.jump_requested.connect(self.jump_to)
        self.timeline.selection_changed.connect(self._selection_changed)
        tl.addWidget(self.timeline, 1)
        cl.addWidget(tl_bar)
        root.addWidget(center, 1)

        # ---- right: calendar + clip list --------------------------------------
        side = QWidget(objectName="panel")
        side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        side.setFixedWidth(360)
        sd = QVBoxLayout(side)
        sd.setContentsMargins(14, 12, 14, 12)
        sd.setSpacing(8)
        self.lbl_cam = QLabel("No camera selected", objectName="panelTitle")
        self.lbl_cam.setWordWrap(True)
        sd.addWidget(self.lbl_cam)
        self.calendar = calendar_widget()
        self.calendar.setFixedHeight(250)
        self.calendar.selectionChanged.connect(self.load_clips)
        self.calendar.currentPageChanged.connect(lambda y, m: self._load_days(y, m))
        sd.addWidget(self.calendar)

        filt = QHBoxLayout()
        self.cmb_filter = QComboBox()
        self.cmb_filter.addItems(FILTERS)
        self.cmb_filter.currentIndexChanged.connect(self._populate)
        self.cmb_stream = QComboBox()
        self.cmb_stream.addItem("Clear", "main")
        self.cmb_stream.addItem("Fluent", "sub")
        self.cmb_stream.setToolTip("Recorded stream")
        self.cmb_stream.currentIndexChanged.connect(self.load_clips)
        btn_reload = tool_button("refresh", "Reload")
        btn_reload.clicked.connect(self.load_clips)
        filt.addWidget(self.cmb_filter, 1)
        filt.addWidget(self.cmb_stream)
        filt.addWidget(btn_reload)
        sd.addLayout(filt)
        head = QHBoxLayout()
        head.addWidget(section_label("Recordings"))
        head.addStretch(1)
        self.lbl_count = QLabel()
        self.lbl_count.setStyleSheet(f"color:{theme.MUTED}; font-size:9pt;")
        head.addWidget(self.lbl_count)
        sd.addLayout(head)
        self.list = QListWidget()
        self.thumbs = ClipThumbnails(manager, self.list)
        self.list.itemActivated.connect(self._item_activated)
        self.list.itemClicked.connect(self._item_activated)
        sd.addWidget(self.list, 1)
        root.addWidget(side)

        # ---- media ---------------------------------------------------------------
        self.pipe = MediaPipe(self)
        self.pipe.set_muted(False)
        self.pipe.frame.connect(self.surface.set_frame)
        self.pipe.failed.connect(self._failed)
        self.pipe.player.positionChanged.connect(self._position)
        self.pipe.player.durationChanged.connect(self._duration)
        self.pipe.player.playbackStateChanged.connect(self._state)
        self.pipe.player.mediaStatusChanged.connect(self._status)
        for key, secs in ((Qt.Key.Key_Right, 30), (Qt.Key.Key_Left, -10)):
            sc = QShortcut(QKeySequence(key), self, context=Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(lambda secs=secs: self.isVisible() and self.skip(secs))
        self._sim = QTimer(self, interval=500)
        self._sim.timeout.connect(self._sim_tick)
        self._sim_busy = False
        self.download_progress.connect(self._dl_progress)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.thumbs.schedule()

    # ---- camera / day / clip selection ---------------------------------------------
    def set_channel(self, dev_id: str, ch: int) -> None:
        if self.slot == (dev_id, ch):
            return
        self.stop()
        self.slot = (dev_id, ch)
        dev = self.manager.get(dev_id)
        info = dev.channel(ch) if dev else None
        self.lbl_cam.setText(f"{info['name']}  ·  {dev.title}" if dev and info else "Camera")
        self._load_days(self.calendar.yearShown(), self.calendar.monthShown())
        self.load_clips()

    def open_at(self, dev_id: str, ch: int, when: dt.datetime) -> None:
        """Show a camera's recordings of a day and play from that moment (event feed)."""
        day = QDate(when.year, when.month, when.day)
        same_camera = self.slot == (dev_id, ch)
        if same_camera and self.calendar.selectedDate() == day and any(c["start"] <= when < c["end"] for c in self.clips):
            self.jump_to(when)
            return
        self._pending_jump = when
        self.calendar.setMaximumDate(QDate.currentDate())  # the app may have been running since yesterday
        self.calendar.blockSignals(True)  # load once, below
        self.calendar.setSelectedDate(day)
        self.calendar.blockSignals(False)
        if same_camera:
            self.stop()
            self._load_days(day.year(), day.month())
            self.load_clips()
        else:
            self.set_channel(dev_id, ch)
        self.surface.clear("Loading recording…")

    def _load_days(self, year: int, month: int) -> None:
        for d in self._marked_days:
            self.calendar.setDateTextFormat(d, QTextCharFormat())
        self._marked_days = []
        if not self.slot:
            return
        dev_id, ch = self.slot
        stream = self.cmb_stream.currentData()
        slot = self.slot

        def done(days: list[dt.date]) -> None:
            if slot != self.slot:
                return
            fmt = QTextCharFormat()
            fmt.setForeground(QBrush(QColor(theme.ONLINE)))
            fmt.setFontWeight(QFont.Weight.Bold)
            for d in days:
                qd = QDate(d.year, d.month, d.day)
                self.calendar.setDateTextFormat(qd, fmt)
                self._marked_days.append(qd)

        self.manager.run(dev_id, lambda s: s.recording_days(ch, year, month, stream), on_done=done, on_error=lambda _e: None)

    def load_clips(self) -> None:
        if not self.slot:
            return
        self._req += 1
        req = self._req
        dev_id, ch = self.slot
        qd = self.calendar.selectedDate()
        day = dt.date(qd.year(), qd.month(), qd.day())
        stream = self.cmb_stream.currentData()
        self.list.clear()
        self.thumbs.reset(self.slot)
        self.clips = []
        self.lbl_count.setText("Searching…")
        self.timeline.set_day(day)

        def done(clips: list[dict]) -> None:
            if req != self._req:
                return
            self.clips = clips
            self.timeline.set_clips(clips)
            self._populate()
            if self._pending_jump is not None:
                when, self._pending_jump = self._pending_jump, None
                self.jump_to(when)

        def fail(_e) -> None:
            if req == self._req:
                self._pending_jump = None
                self.surface.clear("Could not search the recordings.")
                self.lbl_count.setText("Search failed")
                self.timeline.set_clips([])

        self.manager.run(dev_id, lambda s: s.recordings(ch, day, stream), on_done=done, on_error=fail)

    def _visible_clips(self) -> list[dict]:
        f = self.cmb_filter.currentText()
        if f == FILTERS[0]:
            return self.clips
        return [c for c in self.clips if f in c["triggers"]]

    def _populate(self) -> None:
        self.list.clear()
        clips = self._visible_clips()
        for clip in clips:
            dur = (clip["end"] - clip["start"]).total_seconds()
            trig = ", ".join(t for t in clip["triggers"] if t != "Motion" or len(clip["triggers"]) == 1) or "Recording"
            item = QListWidgetItem(f"{clip['start']:%H:%M:%S}  –  {clip['end']:%H:%M:%S}\n{_fmt(dur)}  ·  {trig}")
            item.setData(Qt.ItemDataRole.UserRole, clip)
            self.thumbs.add(item, clip, self.cmb_filter.currentText())
            self.list.addItem(item)
            if self.current and clip["file_name"] == self.current["file_name"]:
                item.setSelected(True)
        self.lbl_count.setText(f"{len(clips)} clip{'s' if len(clips) != 1 else ''}")
        if not clips:
            empty = QListWidgetItem("No recordings for this day.")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list.addItem(empty)

    def _item_activated(self, item: QListWidgetItem) -> None:
        clip = item.data(Qt.ItemDataRole.UserRole)
        if clip and clip is not self.current:
            self.play_clip(clip)

    def _step_clip(self, direction: int) -> None:
        clips = self._visible_clips()
        if self.current is not None and self.current not in clips and self.current in self.clips:
            clips = self.clips  # started from the timeline: continue through the whole day
        if not clips:
            return
        if self.current not in clips:
            self.play_clip(clips[0])
            return
        i = clips.index(self.current) + direction
        if 0 <= i < len(clips):
            self._select_in_list(clips[i])
            self.play_clip(clips[i])

    # ---- playing ----------------------------------------------------------------------
    def jump_to(self, when: dt.datetime) -> None:
        """Play from an exact moment of the day (timeline click)."""
        if not self.slot or not self.clips:
            return
        containing = [c for c in self.clips if c["start"] <= when < c["end"]]
        if containing:
            clip = containing[0]
        else:
            later = [c for c in self.clips if c["start"] > when]
            if not later:
                self.manager.message.emit("No recordings after that time", True)
                return
            clip = min(later, key=lambda c: c["start"])
        offset = max(0.0, (when - clip["start"]).total_seconds())
        self._select_in_list(clip)
        self.play_clip(clip, offset)

    def _select_in_list(self, clip: dict) -> None:
        for i in range(self.list.count()):
            data = self.list.item(i).data(Qt.ItemDataRole.UserRole)
            if data and data["file_name"] == clip["file_name"]:
                self.list.setCurrentRow(i)
                self.list.scrollToItem(self.list.item(i))
                return
        self.list.clearSelection()

    def _is_demo(self) -> bool:
        dev = self.manager.get(self.slot[0]) if self.slot else None
        return bool(dev and dev.cfg.demo)

    def play_clip(self, clip: dict, seek: float = 0.0) -> None:
        if not self.slot:
            return
        method = self.cmb_method.currentData()
        if self.export_bar.device == self.slot[0] and method == "auto":
            self.surface.clear("Exporting a clip. Recordings of this device can be played again when it is done.")
            return
        self.stop(keep_current=True)
        self.current = clip
        self._seek_offset = 0.0
        dev_id, ch = self.slot
        duration = (clip["end"] - clip["start"]).total_seconds()
        seek = max(0.0, min(seek, duration - 1))
        self.slider.setRange(0, int(duration * 1000))
        self.slider.setValue(int(seek * 1000))
        self.lbl_dur.setText(_fmt(duration))
        self._position_abs(seek)
        self.surface.clear("Loading recording…")
        self._req += 1
        req = self._req
        # Recordings fetched over Baichuan can start anywhere: request just the part from the seek point.
        ranged = method == "auto" and seek > 0 and not self._is_demo()
        source = dict(clip, start=clip["start"] + dt.timedelta(seconds=seek)) if ranged else clip

        def got(url: str) -> None:
            if req != self._req:
                return
            self._url = url
            if url.startswith("demo://"):
                self._sim_pos = seek
                self._sim.start()
                self.btn_play.setIcon(icons.icon("pause"))
                return
            if ranged and url.startswith("http://127.0.0.1"):
                self._seek_offset = seek
                self.pipe.play(url)
            elif seek and "seek=" in url:
                self._reload_at(seek)
            else:
                self.pipe.play(url)
                if seek:
                    self._pending_seek = seek
            self.pipe.player.setPlaybackRate(self.cmb_speed.currentData())

        self.manager.run(dev_id, lambda s: s.vod_url(ch, source, method), on_done=got,
                         on_error=lambda e: self.surface.clear(f"Could not open recording:\n{e}"))

    def stop(self, keep_current: bool = False) -> None:
        self._req += 1
        self._sim.stop()
        self._pending_seek = 0.0
        self.pipe.stop()
        if self._url.startswith("http://127.0.0.1") and self.slot:
            dev = self.manager.get(self.slot[0])
            if dev and dev.service:
                self.manager.bridge.submit(dev.service.stop_playback())
        self._url = ""
        self.btn_play.setIcon(icons.icon("play"))
        if not keep_current:
            self.current = None
            self.slider.setValue(0)
            self.lbl_pos.setText("00:00")
            self.surface.clear("Stopped. Pick a recording or click the timeline.")
            self.timeline.set_position(None)

    def _toggle_play(self) -> None:
        if self._sim.isActive():
            self._sim.stop()
            self.btn_play.setIcon(icons.icon("play"))
            return
        if self._url.startswith("demo://"):
            self._sim.start()
            self.btn_play.setIcon(icons.icon("pause"))
            return
        player = self.pipe.player
        if player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            player.pause()
        elif self._url:
            player.play()
        else:
            clips = self._visible_clips()
            if self.current:
                self.play_clip(self.current)
            elif clips:
                self.list.setCurrentRow(0)
                self.play_clip(clips[0])

    def _seek_released(self) -> None:
        self._dragging = False
        self._seek_to(self.slider.value() / 1000)

    def _current_pos(self) -> float:
        if self._url.startswith("demo://"):
            return self._sim_pos
        return self._seek_offset + self.pipe.player.position() / 1000

    def _seek_to(self, target: float) -> None:
        """Seek within the current clip (seconds from its start)."""
        if not self.current:
            return
        if self._url.startswith("demo://"):
            self._sim_pos = target
            self._position_abs(target)
            return
        player = self.pipe.player
        if self._url.startswith("http://127.0.0.1"):
            ahead = target - self._current_pos()
            if 0 <= ahead <= 90 and player.duration() > 0:
                player.setPosition(int((target - self._seek_offset) * 1000))  # already (nearly) downloaded
            else:
                self.play_clip(self.current, target)  # restart the download at the new point
        elif player.isSeekable() and player.duration() > 0:
            player.setPosition(int((target - self._seek_offset) * 1000))
        elif "seek=" in self._url:
            self._reload_at(target)
        else:
            self.play_clip(self.current, target)

    def skip(self, seconds: float) -> None:
        """Jump forwards/backwards; crosses into the neighbouring clip when needed."""
        if not self.current:
            return
        clip = self.current
        target = self._current_pos() + seconds
        duration = (clip["end"] - clip["start"]).total_seconds()
        if 0 <= target < duration - 1:
            self._seek_to(target)
            return
        when = clip["start"] + dt.timedelta(seconds=target)
        if target < 0:
            earlier = [c for c in self.clips if c["start"] <= when < c["end"]]
            if not earlier:
                self._seek_to(0)
                return
        self.jump_to(when)

    def _reload_at(self, seconds: float) -> None:
        """FLV sources cannot seek in-stream, but accept a seek= parameter."""
        self._seek_offset = seconds
        url = re.sub(r"seek=\d+", f"seek={int(seconds)}", self._url)
        self.pipe.play(url)
        self.pipe.player.setPlaybackRate(self.cmb_speed.currentData())

    def _position(self, ms: int) -> None:
        pos = self._seek_offset + ms / 1000
        if not self._dragging:
            self.slider.setValue(int(pos * 1000))
        self._position_abs(pos)

    def _position_abs(self, pos: float) -> None:
        self.lbl_pos.setText(_fmt(pos))
        if self.current:
            when = self.current["start"] + dt.timedelta(seconds=pos)
            self.lbl_now.setText(f"{when:%d %b  %H:%M:%S}")
            self.timeline.set_position(when)

    def _duration(self, ms: int) -> None:
        if ms > 0 and self._seek_offset == 0 and not self._url.startswith("http://127.0.0.1"):
            self.slider.setRange(0, ms)
            self.lbl_dur.setText(_fmt(ms / 1000))

    def _state(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.btn_play.setIcon(icons.icon("pause" if playing else "play"))

    def _status(self, status) -> None:
        if self._pending_seek and status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            self.pipe.player.setPosition(int(self._pending_seek * 1000))
            self._pending_seek = 0.0
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._step_clip(-1)  # continue with the next (later) clip

    def _failed(self, text: str) -> None:
        hint = "Try another source in the menu next to the download button, or the Fluent stream."
        self.surface.clear(f"Could not play this recording.\n{text}\n\n{hint}")

    def _sim_tick(self) -> None:
        """Demo device: step through generated frames as if playing a clip."""
        if not self.current or not self.slot or self._sim_busy:
            return
        duration = (self.current["end"] - self.current["start"]).total_seconds()
        self._sim_pos += 0.5 * self.cmb_speed.currentData()
        if self._sim_pos >= duration:
            self._sim.stop()
            self._step_clip(-1)
            return
        self._position(int(self._sim_pos * 1000))
        dev = self.manager.get(self.slot[0])
        if dev and dev.service:
            self._sim_busy = True

            def done(data):
                self._sim_busy = False
                if data:
                    self.surface.set_frame(QImage.fromData(data))

            def fail(_e):
                self._sim_busy = False

            self.manager.bridge.submit(dev.service.snapshot(self.slot[1], "sub"), done, fail)

    # ---- synced multi-camera view ----------------------------------------------------
    def sync_enabled(self) -> bool:
        return self.btn_sync.isChecked()

    def _sync_toggled(self, on: bool) -> None:
        self.sync_host.setVisible(on)
        if on:
            if not self.sync_slots:
                self._autofill_sync()
            self._rebuild_sync()
            self._sync_timer.start()
            self._sync_tick()
            self.manager.message.emit("Synced view: click cameras on the left to add them (up to 4). Click a small view to make it the main one.", False)
        else:
            self._sync_timer.stop()

    def _autofill_sync(self) -> None:
        if not self.slot:
            return
        dev = self.manager.get(self.slot[0])
        for info in dev.channels if dev else []:
            slot = (self.slot[0], info["channel"])
            if slot != self.slot and info.get("online", True) and len(self.sync_slots) < 3:
                self.sync_slots.append(slot)

    def add_sync(self, dev_id: str, ch: int) -> None:
        slot = (dev_id, ch)
        if slot == self.slot:
            return
        if slot in self.sync_slots:
            self.sync_slots.remove(slot)
        else:
            self.sync_slots.append(slot)
            self.sync_slots = self.sync_slots[-4:]
        self._rebuild_sync()
        self._sync_tick()

    def _rebuild_sync(self) -> None:
        for t in [*self.sync_tiles, *([self._sync_placeholder] if self._sync_placeholder else [])]:
            t.setParent(None)
            t.deleteLater()
        self.sync_tiles = []
        self._sync_placeholder = None
        self._sync_busy.clear()
        for i, slot in enumerate(self.sync_slots):
            t = VideoSurface()
            t.show_border = True
            dev = self.manager.get(slot[0])
            info = dev.channel(slot[1]) if dev else None
            t.set_overlay(title=info["name"] if info else "?", placeholder="Waiting for playback…")
            t.setToolTip("Click to make this the main camera. Right-click to remove.")
            t.clicked.connect(lambda i=i: self._promote_sync(i))
            t.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            t.customContextMenuRequested.connect(lambda _p, sl=slot: self.add_sync(*sl))
            self.sync_lay.addWidget(t)
            self.sync_tiles.append(t)
        if not self.sync_slots:
            hint = VideoSurface()
            hint.clear("Click cameras on the left to show them here, in sync with the main video.")
            self.sync_lay.addWidget(hint)
            self._sync_placeholder = hint

    def _now_playing(self) -> Optional[dt.datetime]:
        if not self.current:
            return None
        return self.current["start"] + dt.timedelta(seconds=self._current_pos())

    def _sync_tick(self) -> None:
        if not self.sync_enabled() or not self.isVisible():
            return
        when = self._now_playing()
        if when is None:
            return
        for i, slot in enumerate(list(self.sync_slots)):
            if i in self._sync_busy or i >= len(self.sync_tiles):
                continue
            dev = self.manager.get(slot[0])
            if not dev or not dev.service or dev.status != "connected":
                continue
            self._sync_busy.add(i)
            tile = self.sync_tiles[i]

            def done(data, i=i, tile=tile, when=when):
                self._sync_busy.discard(i)
                if data and i < len(self.sync_tiles) and self.sync_tiles[i] is tile:
                    img = QImage.fromData(data)
                    if not img.isNull():
                        tile.set_frame(img)
                        tile.set_overlay(badges=[f"{when:%H:%M:%S}"])

            def fail(_e, i=i, tile=tile):
                self._sync_busy.discard(i)
                if i < len(self.sync_tiles) and self.sync_tiles[i] is tile and tile.current_image() is None:
                    tile.set_overlay(placeholder="No recording at this moment")

            self.manager.bridge.submit(dev.service.past_snapshot(slot[1], when), done, fail)

    def _promote_sync(self, i: int) -> None:
        if i >= len(self.sync_slots) or not self.slot:
            return
        when = self._now_playing()
        new_slot = self.sync_slots[i]
        self.sync_slots[i] = self.slot
        self.set_channel(*new_slot)
        self._rebuild_sync()
        if when is not None:
            self._pending_jump = when

    # ---- tools -----------------------------------------------------------------------
    def _audio(self, on: bool) -> None:
        self.pipe.set_muted(not on)
        self.btn_audio.setIcon(icons.icon("volume" if on else "volume-x"))

    def _snapshot(self) -> None:
        img = self.surface.current_image()
        if img is None:
            self.manager.message.emit("Nothing to save yet", True)
            return
        save_image(self.manager, img, f"{self.lbl_cam.text().split('·')[0].strip()}_playback")

    def _export_toggled(self, on: bool) -> None:
        self.timeline.set_selecting(on)
        self.export_bar.setVisible(on or self.export_bar.busy)

    def _export_closed(self) -> None:
        self.btn_export.setChecked(False)
        self.export_bar.hide()  # also when the button was already off

    def _selection_changed(self) -> None:
        selection = self.timeline.selection
        if selection is None:
            self.export_bar.set_range(None, None, [])
            return
        self.btn_export.setChecked(True)  # shift+drag also opens the export bar
        start, end = (self.timeline.to_datetime(round(s)) for s in selection)
        self.export_bar.set_range(start, end, self.clips)

    def _export(self) -> None:
        if self.slot:
            self.export_bar.export(self.slot, self.lbl_cam.text().split("·")[0].strip(), self.clips)

    def _download(self) -> None:
        if not self.current or not self.slot:
            self.manager.message.emit("Select a recording first", True)
            return
        if self.export_bar.device == self.slot[0]:
            self.manager.message.emit("Wait for the export to finish first", True)
            return
        clip = self.current
        default = Path.home() / f"{self.lbl_cam.text().split('·')[0].strip() or 'camera'}_{clip['start']:%Y%m%d_%H%M%S}.mp4"
        path, _ = QFileDialog.getSaveFileName(self, "Save recording", str(default), "MP4 video (*.mp4)")
        if not path:
            return
        dev_id, ch = self.slot
        self.progress.setValue(0)
        self.progress.show()
        self.btn_download.setEnabled(False)

        def progress(done: int, total: int) -> None:  # runs on the asyncio thread
            self.download_progress.emit(done, total)

        def finished(_p) -> None:
            self.progress.hide()
            self.btn_download.setEnabled(True)
            self.manager.message.emit(f"Saved {path}", False)

        def failed(_e) -> None:
            self.progress.hide()
            self.btn_download.setEnabled(True)

        self.manager.run(dev_id, lambda s: s.download(ch, clip, Path(path), progress), on_done=finished, on_error=failed)

    def _dl_progress(self, done: int, total: int) -> None:
        if not total:
            self.progress.setRange(0, 0)  # size unknown: busy indicator
            self.progress.setToolTip(f"{done / 1_000_000:.1f} MB downloaded")
        else:
            self.progress.setRange(0, 1000)
            self.progress.setValue(int(done * 1000 / total))
