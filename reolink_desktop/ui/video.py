"""Video surfaces: a painted frame widget plus a QMediaPlayer pipeline feeding it."""
from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import QObject, QRectF, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoFrame, QVideoSink
from PySide6.QtWidgets import QSizePolicy, QWidget

from reolink_desktop.ui import theme

_LOG = logging.getLogger(__name__)


class VideoSurface(QWidget):
    """Paints the latest frame letterboxed on black, with overlays."""

    clicked = Signal()
    double_clicked = Signal()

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

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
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
            p.drawImage(QRectF(x, y, size.width(), size.height()), self._image)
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

