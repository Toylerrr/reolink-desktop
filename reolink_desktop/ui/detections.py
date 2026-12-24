"""Detection boxes in Live View (experimental): when to read them, and a check of which cameras send them."""
from __future__ import annotations

import json
import time
from typing import Callable, Optional

from PySide6.QtCore import QObject, QStandardPaths, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from reolink_desktop import __version__
from reolink_desktop.boxes import ANIMAL, PEOPLE, VEHICLE, StreamStats
from reolink_desktop.config import atomic_write_text, prefs
from reolink_desktop.devices import DeviceManager

UPDATE_MS = 300
LINGER = 6  # seconds to keep reading after a detection ends
BOX_KINDS = {PEOPLE, VEHICLE, ANIMAL}

Slot = tuple[str, int]


class DetectionBoxes(QObject):
    """Has the boxes read for cameras that are on screen, by default only while they detect something."""

    updated = Signal(str, int, object)  # device id, channel, list of Box

    def __init__(self, manager: DeviceManager, visible: Callable[[], list[Slot]], parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.visible = visible
        self.paused = False
        self._last_seen: dict[Slot, float] = {}
        self._asked: dict[str, tuple[object, dict]] = {}  # device id -> (service, what it was asked to watch)
        self._timer = QTimer(self, interval=UPDATE_MS)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()

    # ---- settings ----
    @staticmethod
    def enabled() -> bool:
        return bool(prefs().get("detection_boxes", True))

    @staticmethod
    def always() -> bool:
        return bool(prefs().get("detection_boxes_always", False))

    def set_enabled(self, on: bool) -> None:
        prefs().set("detection_boxes", on)
        self.refresh()

    def set_always(self, on: bool) -> None:
        prefs().set("detection_boxes_always", on)
        self.refresh()

    # ---- what to read ----
    def _wanted(self) -> dict[str, dict[int, set[str]]]:
        out: dict[str, dict[int, set[str]]] = {}
        if self.paused or not self.enabled():
            return out
        now = time.monotonic()
        for slot in self.visible():
            dev = self.manager.get(slot[0])
            info = dev.channel(slot[1]) if dev and dev.status == "connected" else None
            # reading video would drain a battery camera
            if not info or not info.get("online", True) or info["caps"].get("battery"):
                continue
            detected = {k for k, on in info["state"].get("ai", {}).items() if on and k in BOX_KINDS}
            if detected:
                self._last_seen[slot] = now
            if self.always() or now - self._last_seen.get(slot, -LINGER) < LINGER:
                out.setdefault(slot[0], {})[slot[1]] = detected
        return out

    def refresh(self) -> None:
        wanted = self._wanted()
        for dev_id in set(wanted) | set(self._asked):
            dev = self.manager.get(dev_id)
            service = dev.service if dev else None
            if service is None:
                self._asked.pop(dev_id, None)
                continue
            want = wanted.get(dev_id, {})
            if self._asked.get(dev_id, (service, {})) == (service, want):
                continue
            self._asked[dev_id] = (service, want)
            self.manager.bridge.submit(service.watch_boxes(want, self.callback(dev_id)))

    def callback(self, dev_id: str) -> Callable[[int, list], None]:
        return lambda ch, boxes: self.updated.emit(dev_id, ch, boxes)


def verdict(streams: dict[str, StreamStats]) -> str:
    def names(test) -> str:
        found = ["clear" if n.endswith("main") else "fluent" for n, s in streams.items() if test(s)]
        return " and ".join(found) + (" streams" if len(found) > 1 else " stream")

    if any(s.boxes for s in streams.values()):
        return f"Yes, a box was seen ({names(lambda s: s.boxes)})"
    if any(s.with_ai for s in streams.values()):
        return f"Likely: detection data in the {names(lambda s: s.with_ai)}"
    errors = [s.error for s in streams.values() if s.error]
    if errors and not any(s.frames for s in streams.values()):
        return f"Could not read: {errors[0]}"
    return "No detection data"


class BoxCheckDialog(QDialog):
    """Reads a few seconds of every camera and shows which ones send detection data."""

    def __init__(self, manager: DeviceManager, boxes: DetectionBoxes, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.boxes = boxes
        self.results: list[dict] = []
        self._closed = False
        self.setWindowTitle("Which cameras send detection boxes?")
        self.resize(760, 460)
        lay = QVBoxLayout(self)
        self.lbl = QLabel(
            "Reads about 8 seconds of video from each camera. If something is moving in view, you get a definite yes. "
            "Boxes in Live View are paused while this runs.")
        self.lbl.setWordWrap(True)
        lay.addWidget(self.lbl)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Camera", "Model", "Sends boxes?"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.lbl_note = QLabel("The report has models, firmware and raw detection data. No names, addresses, passwords or video.")
        self.lbl_note.setWordWrap(True)
        self.btn_save = QPushButton("Save report…")
        self.btn_save.setEnabled(False)
        self.btn_save.clicked.connect(self._save)
        self.btn_start = QPushButton("Start", objectName="primary")
        self.btn_start.clicked.connect(self._start)
        row.addWidget(self.lbl_note, 1)
        row.addWidget(self.btn_save)
        row.addWidget(self.btn_start)
        lay.addLayout(row)

        self.todo: list[tuple[str, dict]] = []
        for dev_id, dev in manager.devices.items():
            if dev.status == "connected":
                self.todo += [(dev_id, i) for i in dev.channels if i.get("online", True) and not i["caps"].get("battery")]
        self.table.setRowCount(len(self.todo))
        for i, (_dev_id, info) in enumerate(self.todo):
            for col, text in enumerate((info["name"], info["model"], "")):
                self.table.setItem(i, col, QTableWidgetItem(text))
        self.btn_start.setEnabled(bool(self.todo))

    def _start(self) -> None:
        self.results.clear()
        self.btn_start.setEnabled(False)
        self.btn_save.setEnabled(False)
        for i in range(len(self.todo)):
            self.table.item(i, 2).setText("")
        self.boxes.paused = True
        self.boxes.refresh()
        QTimer.singleShot(1500, lambda: self._next(0))  # let open streams stop

    def _next(self, i: int) -> None:
        if self._closed:
            return
        if i >= len(self.todo):
            self.boxes.paused = False
            self.btn_start.setText("Check again")
            self.btn_start.setEnabled(True)
            self.btn_save.setEnabled(True)
            return
        dev_id, info = self.todo[i]
        dev = self.manager.get(dev_id)
        if dev is None or dev.service is None:
            self._result(i, {}, "The device is offline")
            return
        self.table.item(i, 2).setText("Checking…")
        self.table.scrollToItem(self.table.item(i, 2))
        self.manager.bridge.submit(
            dev.service.check_boxes(info["channel"], self.boxes.callback(dev_id)),
            lambda streams: self._result(i, streams),
            lambda exc: self._result(i, {}, str(exc) or type(exc).__name__),
        )

    def _result(self, i: int, streams: dict[str, StreamStats], error: str = "") -> None:
        if self._closed:
            return
        dev_id, info = self.todo[i]
        dev = self.manager.get(dev_id)

        def clean(t: str) -> str:  # error messages contain the device's address
            return t.replace(dev.cfg.host, "device") if dev else ""

        text = f"Could not read: {error}" if error else verdict(streams)
        item = self.table.item(i, 2)
        item.setText(text)
        item.setToolTip(text)
        self.results.append({
            "channel": info["channel"], "model": info["model"], "firmware": info["firmware"], "result": clean(text),
            "streams": {
                name: {"frames": s.frames, "with_detection_data": s.with_ai, "boxes": s.boxes, "error": clean(s.error),
                       "header_sizes": s.header_sizes, "sample": s.sample}
                for name, s in streams.items()
            },
        })
        self._next(i + 1)

    def _save(self) -> None:
        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        path, _ = QFileDialog.getSaveFileName(self, "Save report", f"{folder}/reolink-box-report.json", "JSON (*.json)")
        if path:
            try:
                atomic_write_text(path, json.dumps({"app": __version__, "cameras": self.results}, indent=2))
            except OSError as exc:
                self.lbl_note.setText(f"Could not save: {exc}")
                return
            self.lbl_note.setText(f"Saved {path}")

    def done(self, code: int) -> None:
        self._closed = True
        self.boxes.paused = False
        super().done(code)
