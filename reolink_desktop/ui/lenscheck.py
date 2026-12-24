"""Find out how a dual-lens camera names its tracking lens over Baichuan: show every candidate, let the user pick."""
from __future__ import annotations

import logging
import threading
from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from reolink_desktop.camera import LENS_OFFSET
from reolink_desktop.config import prefs
from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import theme
from reolink_desktop.ui.avstream import grab_picture
from reolink_desktop.ui.video import VideoSurface

_LOG = logging.getLogger(__name__)
PREF = "tracking_lens"  # {"<device>/<channel>": {"main" or "sub": name of the Baichuan stream}}
ROWS = {"main": "HD video (single view)", "sub": "Fluent video (grid)"}


def chosen_lens(dev_id: str, ch: int, quality: str) -> Optional[str]:
    """The Baichuan stream that the user recognised as this camera's tracking lens."""
    return prefs().get(PREF, {}).get(f"{dev_id}/{ch % LENS_OFFSET}", {}).get(quality)


class LensCheckDialog(QDialog):
    """Accepted when the user saved a choice."""

    _result = Signal(int, str, object, str)  # run, stream, picture or None, error

    def __init__(self, manager: DeviceManager, dev_id: str, ch: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.manager, self.dev_id, self.ch = manager, dev_id, ch
        self._run = 0
        self._stop = threading.Event()
        self._result.connect(self._show_result)
        dev = manager.get(dev_id)
        self.candidates = dev.service.lens_candidates(ch) if dev and dev.service else {}

        self.setWindowTitle("Find the tracking lens")
        self.resize(1080, 760)
        lay = QVBoxLayout(self)
        hint = QLabel(
            "The top row shows both lenses as they are now. The rows below show what the camera sends over Baichuan (port 9000) "
            "for each way of asking. In each row, choose a picture that shows the tracking lens, then save. "
            "Leave a row without a choice if none does.\n"
            "If both lenses show nearly the same view, compare the camera name written in the picture: it often ends in 1 for "
            "the wide lens and 2 for the tracking lens. Scroll on a picture to zoom in."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color:{theme.MUTED};")
        lay.addWidget(hint)
        grid = QGridLayout()
        lay.addLayout(grid, 1)
        self.wide, self.tele = self._surface("Wide lens"), self._surface("Tracking lens")
        grid.addWidget(self.wide, 0, 0, 1, 2)
        grid.addWidget(self.tele, 0, 2, 1, 2)
        grid.setRowStretch(0, 1)
        self.views: dict[str, VideoSurface] = {}
        self.buttons: dict[str, QPushButton] = {}
        for r, (quality, streams) in enumerate(self.candidates.items()):
            grid.addWidget(QLabel(ROWS[quality]), 1 + r * 3, 0, 1, 4)
            grid.setRowStretch(2 + r * 3, 1)
            for i, stream in enumerate(streams):
                view = self._surface(f"Option {i + 1}")
                button = QPushButton("This is the tracking lens")
                button.setCheckable(True)
                button.setChecked(stream == chosen_lens(dev_id, ch, quality))
                button.toggled.connect(lambda on, q=quality, st=stream: self._toggled(q, st, on))
                self._mark(button, button.isChecked())
                grid.addWidget(view, 2 + r * 3, i)
                grid.addWidget(button, 3 + r * 3, i)
                self.views[stream], self.buttons[stream] = view, button
        for i in range(4):
            grid.setColumnStretch(i, 1)
        row = QHBoxLayout()
        self.btn_again = QPushButton("Check again")
        self.btn_again.clicked.connect(self.check)
        save = QPushButton("Save")
        save.clicked.connect(self._save)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(self.btn_again)
        row.addStretch(1)
        row.addWidget(save)
        row.addWidget(cancel)
        lay.addLayout(row)
        self.finished.connect(lambda _r: self._stop.set())
        self.check()

    @staticmethod
    def _surface(title: str) -> VideoSurface:
        view = VideoSurface()
        view.show_border = True
        view.set_overlay(title=title)
        return view

    def _toggled(self, quality: str, stream: str, on: bool) -> None:
        self._mark(self.buttons[stream], on)
        if on:  # one per row, or none
            for other in self.candidates[quality]:
                if other != stream:
                    self.buttons[other].setChecked(False)

    @staticmethod
    def _mark(button: QPushButton, on: bool) -> None:
        button.setText("✓ Tracking lens" if on else "This is the tracking lens")

    def check(self) -> None:
        self._stop.set()
        self._stop = threading.Event()
        self._run += 1
        self.btn_again.setEnabled(False)
        for view, ch in ((self.wide, self.ch), (self.tele, self.ch + LENS_OFFSET)):
            view.clear("Loading…")
            self.manager.run(self.dev_id, lambda s, c=ch: s.snapshot(c, "main"),
                             on_done=lambda data, v=view: self._show_snapshot(v, data),
                             on_error=lambda _e, v=view: v.clear("No picture"))
        for stream, view in self.views.items():
            view.clear("Waiting…")
            self.buttons[stream].setEnabled(False)
        threading.Thread(target=self._work, args=(self._run, self._stop), name="lens-check", daemon=True).start()

    def _work(self, run: int, stop: threading.Event) -> None:
        # one after the other: devices allow only a few streams at once
        for streams in self.candidates.values():
            for stream, source in streams.items():
                if stop.is_set():
                    return
                image, error = None, ""
                try:
                    image = grab_picture(source, stop)
                except Exception as exc:  # noqa: BLE001
                    error = str(exc) or type(exc).__name__
                if stop.is_set():
                    return
                _LOG.info("Tracking lens check, channel %s, %s: %s", self.ch, stream, error or "picture received")
                self._result.emit(run, stream, image, error)
        self._result.emit(run, "", None, "")

    def _show_result(self, run: int, stream: str, image: Optional[QImage], error: str) -> None:
        if run != self._run:
            return
        if not stream:
            self.btn_again.setEnabled(True)
        elif image is None:
            self.views[stream].clear(error)
            self.buttons[stream].setChecked(False)
        else:
            self.views[stream].set_frame(image)
            self.buttons[stream].setEnabled(True)

    @staticmethod
    def _show_snapshot(view: VideoSurface, data: Optional[bytes]) -> None:
        image = QImage.fromData(data) if data else QImage()
        if image.isNull():
            view.clear("No picture")
        else:
            view.set_frame(image)

    def _save(self) -> None:
        picked = {
            quality: next((s for s in streams if self.buttons[s].isChecked()), None)
            for quality, streams in self.candidates.items()
        }
        chosen = dict(prefs().get(PREF, {}))
        chosen[f"{self.dev_id}/{self.ch}"] = {q: s for q, s in picked.items() if s}
        prefs().set(PREF, chosen)
        self.accept()
