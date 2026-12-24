"""Video surfaces: a painted frame widget plus a QMediaPlayer pipeline feeding it."""
from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoFrame, QVideoSink
from PySide6.QtWidgets import QSizePolicy, QWidget

from reolink_desktop.ui import theme

_LOG = logging.getLogger(__name__)


class VideoSurface(QWidget):
    """Paints the latest frame letterboxed on black, with overlays."""

    clicked = Signal()
    double_clicked = Signal()
    zoom_changed = Signal(float)

    aimed = Signal(float, float, float, float)  # left, top, width, height as fractions; no size for a click

    MAX_ZOOM = 8.0
    AIM_DRAG = 8  # how far the mouse must move before a click becomes a box

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(120, 68)
        self._image: Optional[QImage] = None
        self.title = ""
        self.placeholder = ""
        self.badges: list[str] = []
        self.selected = False
        self.show_border = False
        # digital zoom: factor and centre of the visible part (normalised image coordinates)
        self.zoom = 1.0
        self._cx = 0.5
        self._cy = 0.5
        self._drag_from = None
        self._drag_center = (0.5, 0.5)
        # aiming: clicks and drags pick a part of the picture instead of moving the digital zoom
        self.aiming = False
        self._aim_from: Optional[QPointF] = None
        self._aim_to: Optional[QPointF] = None

    def set_frame(self, img: QImage) -> None:
        self._image = img
        self.update()

    def clear(self, placeholder: str = "") -> None:
        self._image = None
        self.placeholder = placeholder
        self.update()

    def current_image(self) -> Optional[QImage]:
        return self._image

    def set_overlay(self, title: str | None = None, badges: list[str] | None = None, placeholder: str | None = None) -> None:
        changed = False
        if title is not None and title != self.title:
            self.title, changed = title, True
        if badges is not None and badges != self.badges:
            self.badges, changed = badges, True
        if placeholder is not None and placeholder != self.placeholder:
            self.placeholder, changed = placeholder, True
        if changed:
            self.update()

    def set_selected(self, on: bool) -> None:
        if on != self.selected:
            self.selected = on
            self.update()

    # ---- digital zoom ---------------------------------------------------------
    def _display_rect(self) -> Optional[QRectF]:
        if self._image is None or self._image.isNull():
            return None
        size = self._image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        return QRectF((self.width() - size.width()) / 2, (self.height() - size.height()) / 2, size.width(), size.height())

    def _clamp_center(self) -> None:
        half = 0.5 / self.zoom
        self._cx = min(max(self._cx, half), 1 - half)
        self._cy = min(max(self._cy, half), 1 - half)

    @staticmethod
    def _view_point(rect: QRectF, pos) -> tuple[float, float]:
        """A position in the widget as fractions of the visible picture, limited to its edges."""
        u = min(max((pos.x() - rect.left()) / rect.width(), 0.0), 1.0)
        v = min(max((pos.y() - rect.top()) / rect.height(), 0.0), 1.0)
        return u, v

    def _image_point(self, rect: QRectF, pos) -> tuple[float, float]:
        """The same as fractions of the whole picture, also when zoomed in."""
        u, v = self._view_point(rect, pos)
        return self._cx + (u - 0.5) / self.zoom, self._cy + (v - 0.5) / self.zoom

    def set_zoom(self, zoom: float, anchor=None) -> None:
        zoom = min(max(1.0, zoom), self.MAX_ZOOM)
        rect = self._display_rect()
        if rect is not None and anchor is not None and rect.width() > 0:
            # keep the image point under the cursor where it is
            u, v = self._view_point(rect, anchor)
            px, py = self._image_point(rect, anchor)
            self._cx = px - u / zoom + 0.5 / zoom
            self._cy = py - v / zoom + 0.5 / zoom
        self.zoom = zoom
        self._clamp_center()
        self._update_cursor()
        self.zoom_changed.emit(zoom)
        self.update()

    def reset_zoom(self) -> None:
        self._cx = self._cy = 0.5
        self.set_zoom(1.0)

    def _update_cursor(self) -> None:
        if self.aiming:
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setCursor(Qt.CursorShape.OpenHandCursor if self.zoom > 1 else Qt.CursorShape.ArrowCursor)

    # ---- aiming ---------------------------------------------------------------
    def set_aiming(self, on: bool) -> None:
        if on != self.aiming:
            self.aiming = on
            self._aim_from = self._aim_to = self._drag_from = None
            self._update_cursor()
            self.update()

    def _aim_done(self, start: QPointF, end: QPointF) -> None:
        rect = self._display_rect()
        if rect is None:
            return
        if (end - start).manhattanLength() <= self.AIM_DRAG:
            if rect.contains(start):
                self.aimed.emit(*self._image_point(rect, start), 0.0, 0.0)
            return
        (x1, y1), (x2, y2) = self._image_point(rect, start), self._image_point(rect, end)
        w, h = abs(x2 - x1), abs(y2 - y1)
        if w * self.zoom > 0.01 and h * self.zoom > 0.01:  # not a line, and not only in the black bars
            self.aimed.emit(min(x1, x2), min(y1, y2), w, h)

    def wheelEvent(self, e) -> None:  # noqa: N802
        delta = e.angleDelta().y()
        if not delta or self._image is None:
            return
        self.set_zoom(self.zoom * (1.25 if delta > 0 else 0.8), e.position())
        e.accept()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._aim_from is not None:
            self._aim_to = e.position()
            self.update()
        rect = self._display_rect()
        if self._drag_from is not None and rect is not None and self.zoom > 1:
            d = e.position() - self._drag_from
            self._cx = self._drag_center[0] - d.x() / rect.width() / self.zoom
            self._cy = self._drag_center[1] - d.y() / rect.height() / self.zoom
            self._clamp_center()
            self.update()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if self._aim_from is not None and e.button() == Qt.MouseButton.LeftButton:
            start, self._aim_from, self._aim_to = self._aim_from, None, None
            self.update()
            self._aim_done(start, e.position())
        if self._drag_from is not None:
            self._drag_from = None
            self._update_cursor()
        super().mouseReleaseEvent(e)

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()  # selecting another tile can switch aiming off
            if self.aiming:
                self._aim_from = e.position()
            elif self.zoom > 1:
                self._drag_from = e.position()
                self._drag_center = (self._cx, self._cy)
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif e.button() == Qt.MouseButton.MiddleButton:
            self.reset_zoom()
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton and not self.aiming:  # the first click already moved the camera
            self.double_clicked.emit()

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#000000"))
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._image is not None and not self._image.isNull():
            size = self._image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
            x = (self.width() - size.width()) / 2
            y = (self.height() - size.height()) / 2
            iw, ih = self._image.width(), self._image.height()
            sw, sh = iw / self.zoom, ih / self.zoom
            src = QRectF(self._cx * iw - sw / 2, self._cy * ih - sh / 2, sw, sh)
            p.drawImage(QRectF(x, y, size.width(), size.height()), self._image, src)
        elif self.placeholder:
            p.setPen(QColor(theme.MUTED))
            p.drawText(self.rect().adjusted(10, 10, -10, -10), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.placeholder)

        f = QFont(self.font())
        f.setPointSizeF(9)
        p.setFont(f)
        fm = p.fontMetrics()
        if self.title and self.show_border:
            w = fm.horizontalAdvance(self.title) + 16
            r = QRectF(8, self.height() - fm.height() - 16, w, fm.height() + 8)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            p.drawRoundedRect(r, 4, 4)
            p.setPen(QColor("#ffffff"))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, self.title)
        x = self.width() - 8
        for badge in reversed(self.badges):
            w = fm.horizontalAdvance(badge) + 18
            r = QRectF(x - w, 8, w, fm.height() + 6)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(theme.DANGER))
            p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
            p.setPen(QColor("#ffffff"))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, badge)
            x -= w + 6
        if self.zoom > 1.01:
            label = f"{self.zoom:.1f}×"
            w = fm.horizontalAdvance(label) + 14
            r = QRectF(8, 8, w, fm.height() + 6)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
            p.setPen(QColor("#ffffff"))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, label)
        if self._aim_from is not None and self._aim_to is not None:
            p.setPen(QPen(QColor(theme.ACCENT), 2))
            fill = QColor(theme.ACCENT)
            fill.setAlpha(50)
            p.setBrush(fill)
            p.drawRect(QRectF(self._aim_from, self._aim_to).normalized())
        if self.show_border:
            pen = QPen(QColor(theme.ACCENT if self.selected else "#2a2f38"))
            pen.setWidth(2 if self.selected else 1)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(self.rect().adjusted(1, 1, -1, -1))


class MediaPipe(QObject):
    """QMediaPlayer -> QVideoSink -> QImage frames (works for RTSP, FLV, MP4)."""

    frame = Signal(QImage)
    failed = Signal(str)
    first_frame = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.player = QMediaPlayer(self)
        self.sink = QVideoSink(self)
        self.audio = QAudioOutput(self)
        self.audio.setMuted(True)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(self._on_frame)
        self.player.errorOccurred.connect(self._on_error)
        self._got_frame = False

    @Slot(QVideoFrame)
    def _on_frame(self, frame: QVideoFrame) -> None:
        if not frame.isValid():
            return
        img = frame.toImage()
        if img.isNull():
            return
        if not self._got_frame:
            self._got_frame = True
            self.first_frame.emit()
        self.frame.emit(img)

    @Slot(QMediaPlayer.Error, str)
    def _on_error(self, _err, text: str) -> None:
        _LOG.info("Media error: %s", text)
        self.failed.emit(text or "Playback error")

    def play(self, url: str) -> None:
        self._got_frame = False
        self.player.setSource(QUrl(url))
        self.player.play()

    def stop(self) -> None:
        self.player.stop()
        self.player.setSource(QUrl())
        self._got_frame = False

    def set_muted(self, muted: bool) -> None:
        self.audio.setMuted(muted)

