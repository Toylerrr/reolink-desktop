"""Small pictures for the recordings list."""
from __future__ import annotations

import datetime as dt
from collections import OrderedDict
from typing import Callable, Optional

from PySide6.QtCore import QObject, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QListWidget, QListWidgetItem

from reolink_desktop.camera import CameraService
from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import icons, theme
from reolink_desktop.ui.timeline import EVENT_COLORS

THUMB_SIZE = QSize(80, 45)
MAX_CACHED = 500
MAX_FAILURES = 3  # in a row, then stop asking until the list is reloaded

_PRIORITY = [name for name, _ in EVENT_COLORS]


def thumb_time(clip: dict, wanted: str = "") -> dt.datetime:
    """The moment that best shows what a clip is about.

    That is the first event of the wanted type, else of the most important type. Without event times it is a few
    seconds in, because recordings usually start a little before the motion.
    """
    events = clip.get("events") or []
    for name in [wanted, *_PRIORITY]:
        starts = [ev["start"] for ev in events if name in ev["triggers"]]
        if starts:
            return min(starts)
    return clip["start"] + min(dt.timedelta(seconds=5), (clip["end"] - clip["start"]) / 2)


def _icon(draw: Callable[[QPainter, QRectF], None], ratio: float) -> QIcon:
    pm = QPixmap(THUMB_SIZE * ratio)
    pm.setDevicePixelRatio(ratio)
    pm.fill(Qt.GlobalColor.transparent)
    rect = QRectF(0, 0, THUMB_SIZE.width(), THUMB_SIZE.height())
    p = QPainter(pm)
    p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
    path = QPainterPath()
    path.addRoundedRect(rect, 4, 4)
    p.setClipPath(path)
    draw(p, rect)
    p.end()
    icon = QIcon(pm)
    icon.addPixmap(pm, QIcon.Mode.Selected)  # otherwise Qt tints the picture of the selected row
    return icon


def placeholder_icon(ratio: float) -> QIcon:
    def draw(p: QPainter, rect: QRectF) -> None:
        p.fillRect(rect, QColor(theme.HOVER))
        glyph = QRectF(0, 0, 16, 16)
        glyph.moveCenter(rect.center())
        icons.icon("film").paint(p, glyph.toRect())

    return _icon(draw, ratio)


def picture_icon(img: QImage, ratio: float) -> QIcon:
    def draw(p: QPainter, rect: QRectF) -> None:
        size = THUMB_SIZE * ratio
        scaled = img.scaled(size, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        source = QRectF(0, 0, size.width(), size.height())
        source.moveCenter(QRectF(scaled.rect()).center())
        p.drawImage(rect, scaled, source)

    return _icon(draw, ratio)


async def _fetch(service: CameraService, ch: int, when: dt.datetime) -> Optional[bytes]:
    try:
        return await service.past_snapshot(ch, when)
    except Exception:  # noqa: BLE001 - some cameras only record the clear stream
        return await service.past_snapshot(ch, when, "main")


class ClipThumbnails(QObject):
    """Fills in the pictures of the rows on screen, one request at a time so playback keeps priority.

    Pictures are kept in memory only, they are never written to disk.
    """

    def __init__(self, manager: DeviceManager, view: QListWidget) -> None:
        super().__init__(view)
        self.manager = manager
        self.view = view
        self.slot: Optional[tuple[str, int]] = None
        self._cache: OrderedDict[tuple, QIcon] = OrderedDict()
        self._failed: set[tuple] = set()
        self._failures = 0
        self._busy = False
        self._ratio = view.devicePixelRatioF()
        self._placeholder = placeholder_icon(self._ratio)
        view.setIconSize(THUMB_SIZE)
        self._timer = QTimer(self, singleShot=True, interval=150)  # wait until scrolling pauses
        self._timer.timeout.connect(self._next)
        view.verticalScrollBar().valueChanged.connect(self.schedule)
        view.verticalScrollBar().rangeChanged.connect(self.schedule)

    def reset(self, slot: tuple[str, int]) -> None:
        """A new list is being loaded: try again what failed before."""
        self.slot = slot
        self._failed.clear()
        self._failures = 0

    def add(self, item: QListWidgetItem, clip: dict, wanted: str = "") -> None:
        """Give a row its picture, or a placeholder until it arrives."""
        when = thumb_time(clip, wanted)
        item.setData(Qt.ItemDataRole.UserRole + 1, when)
        item.setIcon(self._cache.get((self.slot, when), self._placeholder))
        self.schedule()

    def schedule(self, *_args) -> None:
        self._timer.start()

    def _missing(self) -> Optional[dt.datetime]:
        """The first row on screen that still needs a picture."""
        area = self.view.viewport().rect()
        for i in range(self.view.count()):
            item = self.view.item(i)
            when = item.data(Qt.ItemDataRole.UserRole + 1)
            key = (self.slot, when)
            if when is None or key in self._cache or key in self._failed:
                continue
            if self.view.visualItemRect(item).intersects(area):
                return when
        return None

    def _next(self) -> None:
        if self._busy or self.slot is None or self._failures >= MAX_FAILURES or not self.view.isVisible():
            return
        dev = self.manager.get(self.slot[0])
        if not dev or not dev.service or dev.status != "connected":
            return
        when = self._missing()
        if when is None:
            return
        key = (self.slot, when)
        self._busy = True

        def done(data: Optional[bytes]) -> None:
            img = QImage.fromData(data) if data else QImage()
            if img.isNull():
                fail(None)
                return
            self._busy = False
            self._failures = 0
            self._cache[key] = picture_icon(img, self._ratio)
            while len(self._cache) > MAX_CACHED:
                self._cache.popitem(last=False)
            if key[0] == self.slot:
                for i in range(self.view.count()):
                    item = self.view.item(i)
                    if item.data(Qt.ItemDataRole.UserRole + 1) == when:
                        item.setIcon(self._cache[key])
            self._next()

        def fail(_e) -> None:
            self._busy = False
            if key[0] == self.slot:
                self._failed.add(key)
                self._failures += 1
            self._next()

        # not manager.run(): a missing picture is not worth an error message
        self.manager.bridge.submit(_fetch(dev.service, self.slot[1], when), done, fail)
