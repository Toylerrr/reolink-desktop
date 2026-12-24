"""Video surfaces: a painted frame widget plus a QMediaPlayer pipeline feeding it."""
from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import QObject, QRectF, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoFrame, QVideoSink
from PySide6.QtWidgets import QSizePolicy, QWidget

from reolink_desktop.ui import theme

_LOG = logging.getLogger(__name__)


BOX_COLOR = "#2f9bff"
BOX_HOLD_MS = 700  # keep a box this long after the camera last sent it, so it doesn't flicker
BOX_LABELS = {"people": "Person", "vehicle": "Vehicle", "dog_cat": "Animal"}


class VideoSurface(QWidget):
    """Paints the latest frame letterboxed on black, with overlays."""

    clicked = Signal()
    double_clicked = Signal()
    zoom_changed = Signal(float)

    MAX_ZOOM = 8.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(120, 68)
        self._image: Optional[QImage] = None
        self.title = ""
        self.placeholder = ""
        self.badges: list[str] = []
        self.boxes: list = []  # detection boxes (reolink_desktop.boxes.Box), drawn over the picture
        self._box_timer = QTimer(self, singleShot=True, interval=BOX_HOLD_MS)
        self._box_timer.timeout.connect(self.clear_boxes)
        self.selected = False
        self.show_border = False
        # digital zoom: factor and centre of the visible part (normalised image coordinates)
        self.zoom = 1.0
        self._cx = 0.5
        self._cy = 0.5
        self._drag_from = None
        self._drag_center = (0.5, 0.5)

    def set_frame(self, img: QImage) -> None:
        self._image = img
        self.update()

    def set_boxes(self, boxes: list) -> None:
        if boxes:
            self._box_timer.start()
            if boxes != self.boxes:
                self.boxes = boxes
                self.update()

    def clear_boxes(self) -> None:
        self._box_timer.stop()
        if self.boxes:
            self.boxes = []
            self.update()

    def clear(self, placeholder: str = "") -> None:
        self._image = None
        self.clear_boxes()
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

    def set_zoom(self, zoom: float, anchor=None) -> None:
        zoom = min(max(1.0, zoom), self.MAX_ZOOM)
        rect = self._display_rect()
        if rect is not None and anchor is not None and rect.width() > 0:
            # keep the image point under the cursor where it is
            u = min(max((anchor.x() - rect.left()) / rect.width(), 0.0), 1.0)
            v = min(max((anchor.y() - rect.top()) / rect.height(), 0.0), 1.0)
            px = self._cx - 0.5 / self.zoom + u / self.zoom
            py = self._cy - 0.5 / self.zoom + v / self.zoom
            self._cx = px - u / zoom + 0.5 / zoom
            self._cy = py - v / zoom + 0.5 / zoom
        self.zoom = zoom
        self._clamp_center()
        self.setCursor(Qt.CursorShape.OpenHandCursor if zoom > 1 else Qt.CursorShape.ArrowCursor)
        self.zoom_changed.emit(zoom)
        self.update()

    def reset_zoom(self) -> None:
        self._cx = self._cy = 0.5
        self.set_zoom(1.0)

    def wheelEvent(self, e) -> None:  # noqa: N802
        delta = e.angleDelta().y()
        if not delta or self._image is None:
            return
        self.set_zoom(self.zoom * (1.25 if delta > 0 else 0.8), e.position())
        e.accept()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        rect = self._display_rect()
        if self._drag_from is not None and rect is not None and self.zoom > 1:
            d = e.position() - self._drag_from
            self._cx = self._drag_center[0] - d.x() / rect.width() / self.zoom
            self._cy = self._drag_center[1] - d.y() / rect.height() / self.zoom
            self._clamp_center()
            self.update()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if self._drag_from is not None:
            self._drag_from = None
            if self.zoom > 1:
                self.setCursor(Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(e)

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            if self.zoom > 1:
                self._drag_from = e.position()
                self._drag_center = (self._cx, self._cy)
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif e.button() == Qt.MouseButton.MiddleButton:
            self.reset_zoom()
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()

    def _paint_boxes(self, p: QPainter, area: QRectF) -> None:
        """Draw the detection boxes; ``area`` is where the (possibly zoomed) picture is on the widget."""
        left, top = self._cx - 0.5 / self.zoom, self._cy - 0.5 / self.zoom
        p.save()
        p.setClipRect(area)
        f = QFont(self.font())
        f.setPointSizeF(8)
        p.setFont(f)
        fm = p.fontMetrics()
        for box in self.boxes:
            r = QRectF(
                area.x() + (box.x - left) * self.zoom * area.width(),
                area.y() + (box.y - top) * self.zoom * area.height(),
                box.w * self.zoom * area.width(),
                box.h * self.zoom * area.height(),
            )
            p.setPen(QPen(QColor(BOX_COLOR), 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(r)
            text = f"{BOX_LABELS.get(box.kind, 'Object')} {round(box.confidence * 100)}%"
            h = fm.height() + 2
            tag = QRectF(r.x() - 1, r.y() - h if r.y() - h >= area.y() else r.y(), fm.horizontalAdvance(text) + 10, h)
            p.fillRect(tag, QColor(BOX_COLOR))
            p.setPen(QColor("#ffffff"))
            p.drawText(tag, Qt.AlignmentFlag.AlignCenter, text)
        p.restore()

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
            if self.boxes:
                self._paint_boxes(p, QRectF(x, y, size.width(), size.height()))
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

