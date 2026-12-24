"""The bar above the playback timeline that exports the selected stretch as a video file."""
from __future__ import annotations

import concurrent.futures
import datetime as dt
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QWidget

from reolink_desktop.devices import DeviceManager, _describe
from reolink_desktop.export import recorded_seconds
from reolink_desktop.ui import theme
from reolink_desktop.ui.liveview import recordings_dir

HINT = "Drag across the timeline to choose what to export. Scroll to zoom in, then drag an edge to fine-tune."


def length_text(seconds: float) -> str:
    h, rem = divmod(max(0, round(seconds)), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} h {m} min"
    return f"{m} min {s} s" if m else f"{s} s"


class ExportBar(QWidget):
    closed = Signal()
    started = Signal()
    _progress = Signal(object, object)  # bytes, more than fit in a C int

    def __init__(self, manager: DeviceManager, parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="bottomBar")
        self.manager = manager
        self._range: Optional[tuple[dt.datetime, dt.datetime]] = None
        self._recorded = 0.0
        self._job: Optional[concurrent.futures.Future] = None
        self.device: Optional[str] = None  # the device being exported from

        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 4, 10, 4)
        self.label = QLabel(HINT)
        self.bar = QProgressBar()
        self.bar.setFixedSize(160, 6)
        self.bar.setTextVisible(False)
        self.bar.setStyleSheet(f"QProgressBar {{ background:{theme.HOVER}; border:none; border-radius:3px; }}"
                               f"QProgressBar::chunk {{ background:{theme.ACCENT}; border-radius:3px; }}")
        self.bar.hide()
        self.btn_export = QPushButton("Export…", objectName="primary")
        self.btn_export.setEnabled(False)
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self._close_clicked)
        lay.addWidget(self.label, 1)
        for w in (self.bar, self.btn_export, self.btn_close):
            lay.addWidget(w)
        self._progress.connect(self._show_progress)

    @property
    def busy(self) -> bool:
        return self._job is not None

    def set_range(self, start: Optional[dt.datetime], end: Optional[dt.datetime], clips: list[dict]) -> None:
        self._range = (start, end) if start is not None and end is not None else None
        self._recorded = recorded_seconds(clips, start, end) if self._range else 0.0
        if not self.busy:
            self._show_range()

    def _show_range(self) -> None:
        self.btn_export.setEnabled(self._recorded > 0)
        if self._range is None:
            self.label.setText(HINT)
            return
        start, end = self._range
        span = (end - start).total_seconds()
        if not self._recorded:
            note = "nothing recorded here"
        elif span - self._recorded > 2:
            note = f"{length_text(self._recorded)} recorded, gaps are left out"
        else:
            note = length_text(span)
        self.label.setText(f"{start:%H:%M:%S} – {end:%H:%M:%S}  ·  {note}")

    def export(self, slot: tuple[str, int], camera: str, clips: list[dict]) -> None:
        """Ask where to save the selected range, then export it."""
        if self.busy or self._range is None or not self._recorded:
            return
        start, end = self._range
        clips = list(clips)
        safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in camera).strip() or "camera"
        default = recordings_dir() / f"{safe}_{start:%Y%m%d_%H%M%S}-{end:%H%M%S}.mp4"
        path, _ = QFileDialog.getSaveFileName(self, "Export clip", str(default), "MP4 video (*.mp4)")
        if not path:
            return
        dev_id, ch = slot
        dev = self.manager.get(dev_id)
        if dev is None or dev.service is None or dev.status != "connected":
            self.manager.message.emit("Device is not connected", True)
            return
        self.device = dev_id
        self.started.emit()
        expected = recorded_seconds(clips, start, end)

        def done(seconds: float) -> None:
            self._finish()
            if seconds < expected * 0.9 - 5:
                self.manager.message.emit(
                    f"Saved {path}, but the device only sent {length_text(seconds)} of {length_text(expected)}", True)
            else:
                self.manager.message.emit(f"Saved {path}", False)

        def failed(exc: BaseException) -> None:
            self._finish()
            self.manager.message.emit(f"Export failed: {_describe(exc)}", True)

        self.label.setText(f"Exporting {start:%H:%M:%S} – {end:%H:%M:%S}…")
        self.bar.setRange(0, 0)
        self.bar.show()
        self.btn_export.hide()
        self.btn_close.setText("Cancel export")
        self._job = self.manager.bridge.submit(
            dev.service.export(ch, clips, start, end, Path(path), self._progress.emit), done, failed)

    def cancel(self) -> None:
        if self._job is not None:
            self._job.cancel()  # its callbacks don't run any more
            self._finish()
            self.manager.message.emit("Export cancelled", False)

    def _finish(self) -> None:
        self._job = None
        self.device = None
        self.bar.hide()
        self.btn_export.show()
        self.btn_close.setText("Close")
        self._show_range()

    def _close_clicked(self) -> None:
        if self.busy:
            self.cancel()
        else:
            self.closed.emit()

    def _show_progress(self, done: int, total: int) -> None:
        if not self.busy:
            return
        self.bar.setToolTip(f"{done / 1_000_000:.1f} MB downloaded")
        if total:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(done * 1000 / total))
