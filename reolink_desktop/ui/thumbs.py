"""Pictures from recordings, for the recordings list and the event feed."""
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


def _icon(draw: Callable[[QPainter, QRectF], None], ratio: float, area: QSize) -> QIcon:
    pm = QPixmap(area * ratio)
    pm.setDevicePixelRatio(ratio)
    pm.fill(Qt.GlobalColor.transparent)
    rect = QRectF(0, 0, area.width(), area.height())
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


def placeholder_icon(ratio: float, area: QSize = THUMB_SIZE) -> QIcon:
    def draw(p: QPainter, rect: QRectF) -> None:
        p.fillRect(rect, QColor(theme.HOVER))
        glyph = QRectF(0, 0, 16, 16)
        glyph.moveCenter(rect.center())
        icons.icon("film").paint(p, glyph.toRect())

    return _icon(draw, ratio, area)


def picture_icon(img: QImage, ratio: float, area: QSize = THUMB_SIZE) -> QIcon:
    def draw(p: QPainter, rect: QRectF) -> None:
        size = area * ratio
        scaled = img.scaled(size, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        source = QRectF(0, 0, size.width(), size.height())
        source.moveCenter(QRectF(scaled.rect()).center())
        p.drawImage(rect, scaled, source)

    return _icon(draw, ratio, area)


async def _fetch(service: CameraService, ch: int, when: dt.datetime) -> Optional[bytes]:
    try:
        return await service.past_snapshot(ch, when)
    except Exception:  # noqa: BLE001 - some cameras only record the clear stream
        return await service.past_snapshot(ch, when, "main")


KEY_ROLE = Qt.ItemDataRole.UserRole + 1  # (slot, time) of the picture a row shows


class Thumbnails(QObject):
    """Loads the pictures of the rows on screen, one request at a time so the device stays responsive.

    Pictures are kept in memory only, they are never written to disk.
    """

    def __init__(self, manager: DeviceManager, view: QListWidget, area: QSize, max_cached: int) -> None:
        super().__init__(view)
        self.manager = manager
        self.view = view
        self.area = area
        self.max_cached = max_cached
        self._cache: OrderedDict[tuple, QIcon] = OrderedDict()
        self._failed: set[tuple] = set()
        self._failures: dict[tuple[str, int], int] = {}  # in a row, per camera
        self._busy = False
        self._ratio = view.devicePixelRatioF()
        self.placeholder = placeholder_icon(self._ratio, area)
        self._timer = QTimer(self, singleShot=True, interval=150)  # wait until scrolling pauses
        self._timer.timeout.connect(self._next)
        view.verticalScrollBar().valueChanged.connect(self.schedule)
        view.verticalScrollBar().rangeChanged.connect(self.schedule)

    def retry_failed(self) -> None:
        self._failed.clear()
        self._failures.clear()

    def picture(self, key: tuple) -> QIcon:
        """The picture, or a placeholder until it arrives."""
        icon = self._cache.get(key)
        if icon is None:
            return self.placeholder
        self._cache.move_to_end(key)
        return icon

    def loaded(self, key: tuple) -> None:
        """A picture arrived: show it."""
        raise NotImplementedError

    def schedule(self, *_args) -> None:
        self._timer.start()

    def _service(self, slot: tuple[str, int]) -> Optional[CameraService]:
        dev = self.manager.get(slot[0])
        return dev.service if dev and dev.status == "connected" else None

    def _missing(self) -> Optional[tuple]:
        """The first row on screen that still needs a picture."""
        area = self.view.viewport().rect()
        for i in range(self.view.count()):
            item = self.view.item(i)
            key = item.data(KEY_ROLE)
            if key is None or key in self._cache or key in self._failed:
                continue
            if self._failures.get(key[0], 0) >= MAX_FAILURES or self._service(key[0]) is None:
                continue
            if self.view.visualItemRect(item).intersects(area):
                return key
        return None

    def _next(self) -> None:
        if self._busy or not self.view.isVisible():
            return
        key = self._missing()
        if key is None:
            return
        slot, when = key
        self._busy = True

        def done(data: Optional[bytes]) -> None:
            img = QImage.fromData(data) if data else QImage()
            if img.isNull():
                fail(None)
                return
            self._busy = False
            self._failures.pop(slot, None)
            self._cache[key] = picture_icon(img, self._ratio, self.area)
            while len(self._cache) > self.max_cached:
                self._cache.popitem(last=False)
            self.loaded(key)
            self._next()

        def fail(_e) -> None:
            self._busy = False
            self._failed.add(key)
            self._failures[slot] = self._failures.get(slot, 0) + 1
            self._next()

        # not manager.run(): a missing picture is not worth an error message
        self.manager.bridge.submit(_fetch(self._service(slot), slot[1], when), done, fail)


class ClipThumbnails(Thumbnails):
    """The small pictures in the recordings list, which shows one camera at a time."""

    def __init__(self, manager: DeviceManager, view: QListWidget) -> None:
        super().__init__(manager, view, THUMB_SIZE, MAX_CACHED)
        self.slot: Optional[tuple[str, int]] = None
        view.setIconSize(THUMB_SIZE)

    def reset(self, slot: tuple[str, int]) -> None:
        """A new list is being loaded: try again what failed before."""
        self.slot = slot
        self.retry_failed()

    def add(self, item: QListWidgetItem, clip: dict, wanted: str = "") -> None:
        key = (self.slot, thumb_time(clip, wanted))
        item.setData(KEY_ROLE, key)
        item.setIcon(self.picture(key))
        self.schedule()

    def loaded(self, key: tuple) -> None:
        for i in range(self.view.count()):
            item = self.view.item(i)
            if item.data(KEY_ROLE) == key:
                item.setIcon(self._cache[key])
