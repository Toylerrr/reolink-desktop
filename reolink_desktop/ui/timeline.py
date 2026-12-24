"""Full-day recording timeline: zoom with the wheel or +/-, drag to pan, click to jump, select a range to export."""
from __future__ import annotations

import datetime as dt
from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from reolink_desktop.ui import theme

DAY = 86400.0
MIN_SPAN = 120.0  # most zoomed in: 2 minutes across the widget
EDGE_GRAB = 6  # pixels around an edge of the selection where it can be dragged
TICK_STEPS = [30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800]

LONG_CLIP = 600.0  # a clip longer than this is continuous recording, not a single event

# Event colours, most important first (an event is drawn in the colour of its most important trigger).
EVENT_COLORS = [
    ("Person", "#ff8a3d"),
    ("Vehicle", "#b07cff"),
    ("Animal", "#2ec4b6"),
    ("Doorbell", "#ffd23f"),
    ("Package", "#ffd23f"),
    ("Motion", "#35c46a"),
]
RECORD_COLOR = "#3d6fb6"
# Drawing order: plain recordings at the bottom, the most important events on top.
LAYERS = [RECORD_COLOR, *dict.fromkeys(color for _, color in reversed(EVENT_COLORS))]


def clip_color(triggers: list[str]) -> str:
    for name, color in EVENT_COLORS:
        if name in triggers:
            return color
    return RECORD_COLOR


class DayTimeline(QWidget):
    jump_requested = Signal(object)  # datetime
    selection_changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(92)
        self.setMaximumHeight(92)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.day: Optional[dt.date] = None
        self.tz: Optional[dt.tzinfo] = None
        self.spans: list[tuple[float, float, str, bool]] = []  # (start s, end s, colour, thin)
        self.position: Optional[float] = None  # seconds of day
        self.view_start = 0.0
        self.view_span = DAY
        self._press_x: Optional[float] = None
        self._press_view = 0.0
        self._dragged = False
        self._hover: Optional[float] = None
        self.loading = False
        self.selecting = False  # dragging selects a range instead of panning (also with shift)
        self.selection: Optional[tuple[float, float]] = None  # seconds of day
        self._anchor: Optional[float] = None  # the fixed end while dragging a selection

    # ---- data ------------------------------------------------------------
    def _midnight(self) -> dt.datetime:
        return dt.datetime.combine(self.day or dt.date.today(), dt.time.min, tzinfo=self.tz)

    def to_seconds(self, when: dt.datetime) -> float:
        if self.tz is None and when.tzinfo is not None:
            when = when.replace(tzinfo=None)
        return (when - self._midnight()).total_seconds()

    def to_datetime(self, seconds: float) -> dt.datetime:
        return self._midnight() + dt.timedelta(seconds=seconds)

    def set_day(self, day: dt.date) -> None:
        self.day = day
        self.spans = []
        self.position = None
        self.loading = True
        self._anchor = None
        self._set_selection(None)

    def set_clips(self, clips: list[dict]) -> None:
        self.loading = False
        if clips:
            self.tz = clips[0]["start"].tzinfo
        spans = []

        def add(item: dict, color: str, thin: bool = False) -> None:
            s = max(0.0, self.to_seconds(item["start"]))
            e = min(DAY, self.to_seconds(item["end"]))
            if e > s:
                spans.append((s, e, color, thin))

        for c in clips:
            color = clip_color(c["triggers"])
            events = c.get("events")
            long_clip = "Timer" in c["triggers"] or (c["end"] - c["start"]).total_seconds() > LONG_CLIP
            if events:
                add(c, RECORD_COLOR)
                for ev in events:
                    add(ev, clip_color(ev["triggers"]))
            elif long_clip and color != RECORD_COLOR:
                # something was detected in here, but the device doesn't say when: only underline it
                add(c, RECORD_COLOR)
                add(c, color, thin=True)
            else:
                add(c, color)
        spans.sort(key=lambda t: (LAYERS.index(t[2]), t[0]))
        self.spans = spans
        self.update()

    def set_position(self, when: Optional[dt.datetime]) -> None:
        self.position = None if when is None else self.to_seconds(when)
        if self.position is not None and self._press_x is None:
            # keep the playhead in view when zoomed in
            if not (self.view_start <= self.position <= self.view_start + self.view_span):
                self.view_start = self._clamp_start(self.position - self.view_span * 0.25)
        self.update()

    # ---- selection ---------------------------------------------------------------
    def set_selecting(self, on: bool) -> None:
        self.selecting = on  # may turn on halfway a shift+drag, which continues
        if not on:
            self._anchor = None
            self._set_selection(None)

    def _set_selection(self, selection: Optional[tuple[float, float]]) -> None:
        if selection != self.selection:
            self.selection = selection
            self.selection_changed.emit()
        self.update()

    def _edge_at(self, x: float) -> Optional[int]:
        """Which edge of the selection (0 start, 1 end) is under the mouse."""
        if self.selection is None:
            return None
        dist = [abs(self._x_for(s) - x) for s in self.selection]
        edge = 0 if dist[0] < dist[1] else 1
        return edge if dist[edge] <= EDGE_GRAB else None

    def _drag_selection(self, x: float) -> None:
        here = max(0.0, min(DAY, self.view_start + x / max(1, self.width()) * self.view_span))
        start, end = sorted((self._anchor, here))
        self._set_selection((start, max(end, start + 1)) if start < DAY - 1 else (DAY - 1, DAY))

    # ---- view ------------------------------------------------------------------
    def _clamp_start(self, start: float) -> float:
        return max(0.0, min(DAY - self.view_span, start))

    def _x_for(self, seconds: float) -> float:
        return (seconds - self.view_start) / self.view_span * self.width()

    def _sec_for(self, x: float) -> float:
        return max(0.0, min(DAY - 1, self.view_start + x / max(1, self.width()) * self.view_span))

    def zoom(self, factor: float, anchor_x: Optional[float] = None) -> None:
        if anchor_x is None:
            anchor_x = self._x_for(self.position) if self.position is not None else self.width() / 2
        anchor = self._sec_for(anchor_x)
        self.view_span = max(MIN_SPAN, min(DAY, self.view_span * factor))
        self.view_start = self._clamp_start(anchor - anchor_x / max(1, self.width()) * self.view_span)
        self.update()

    def fit_day(self) -> None:
        self.view_start, self.view_span = 0.0, DAY
        self.update()

    # ---- input -------------------------------------------------------------------
    def wheelEvent(self, e) -> None:  # noqa: N802
        delta = e.angleDelta().y() or e.angleDelta().x()
        if delta:
            self.zoom(0.8 if delta > 0 else 1.25, e.position().x())

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self._press_x = e.position().x()
            self._press_view = self.view_start
            self._dragged = False
            self._anchor = None
            if self.day is not None and not self.loading:
                edge = self._edge_at(self._press_x)
                if edge is not None:
                    self._anchor = self.selection[1 - edge]
                elif self.selecting or e.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._anchor = self._sec_for(self._press_x)

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        x = e.position().x()
        self._hover = self._sec_for(x)
        if self._press_x is not None:
            dx = x - self._press_x
            if abs(dx) > 4:
                self._dragged = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor if self._anchor is None else Qt.CursorShape.SizeHorCursor)
            if self._dragged and self._anchor is not None:
                self._drag_selection(x)
            elif self._dragged:
                self.view_start = self._clamp_start(self._press_view - dx / max(1, self.width()) * self.view_span)
        else:
            self.setCursor(Qt.CursorShape.PointingHandCursor if self._edge_at(x) is None else Qt.CursorShape.SizeHorCursor)
        self.update()

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if e.button() != Qt.MouseButton.LeftButton or self._press_x is None:
            return
        if not self._dragged and self.day is not None:
            self.jump_requested.emit(self.to_datetime(self._sec_for(e.position().x())))
        self._press_x = None
        self._dragged = False
        self._anchor = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def leaveEvent(self, _e) -> None:  # noqa: N802
        self._hover = None
        self.update()

    # ---- painting ---------------------------------------------------------------------
    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        p.fillRect(self.rect(), QColor(theme.BG))
        f = QFont(self.font())
        f.setPointSizeF(8)
        p.setFont(f)
        fm = p.fontMetrics()

        track = QRectF(0, 26, w, 30)
        p.fillRect(track, QColor(theme.PANEL_2))

        # recorded spans
        for s, e, color, thin in self.spans:
            if e < self.view_start or s > self.view_start + self.view_span:
                continue
            x1, x2 = self._x_for(s), self._x_for(e)
            top = track.bottom() - 7 if thin else track.top() + 3
            p.fillRect(QRectF(x1, top, max(1.5, x2 - x1), track.bottom() - 3 - top), QColor(color))

        # range selected for export
        if self.selection is not None:
            x1, x2 = (self._x_for(s) for s in self.selection)
            p.fillRect(QRectF(x1, track.top(), x2 - x1, track.height()), QColor(255, 255, 255, 70))
            p.setPen(QPen(QColor("#ffffff"), 2))
            for x in (x1, x2):
                p.drawLine(QPointF(x, track.top()), QPointF(x, track.bottom()))

        # ticks + labels
        step = next((st for st in TICK_STEPS if self.view_span / st <= max(4, w / 70)), TICK_STEPS[-1])
        first = int(self.view_start // step) * step
        t = first
        p.setPen(QColor(theme.MUTED))
        while t <= self.view_start + self.view_span:
            x = self._x_for(t)
            if 0 <= x <= w:
                p.setPen(QPen(QColor("#3a404c"), 1))
                p.drawLine(QPointF(x, track.top() - 4), QPointF(x, track.top()))
                p.setPen(QColor(theme.MUTED))
                label = _label(t, step)
                lw = fm.horizontalAdvance(label)
                p.drawText(QPointF(min(max(2, x - lw / 2), w - lw - 2), track.top() - 8), label)
            t += step

        # hover marker
        if self._hover is not None and self._press_x is None:
            x = self._x_for(self._hover)
            p.setPen(QPen(QColor(255, 255, 255, 90), 1))
            p.drawLine(QPointF(x, track.top()), QPointF(x, track.bottom()))
            label = _label(self._hover, 1)
            lw = fm.horizontalAdvance(label) + 10
            r = QRectF(min(max(0, x - lw / 2), w - lw), track.bottom() + 3, lw, fm.height() + 4)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(theme.HOVER))
            p.drawRoundedRect(r, 3, 3)
            p.setPen(QColor(theme.TEXT))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, label)

        # playhead
        if self.position is not None:
            x = self._x_for(self.position)
            if -2 <= x <= w + 2:
                p.setPen(QPen(QColor(theme.DANGER), 2))
                p.drawLine(QPointF(x, track.top() - 6), QPointF(x, track.bottom() + 2))
                p.setBrush(QColor(theme.DANGER))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(x, track.top() - 6), 4, 4)

        if self.loading or not self.spans:
            p.setPen(QColor(theme.MUTED))
            p.drawText(track, Qt.AlignmentFlag.AlignCenter, "Loading recordings…" if self.loading else "No recordings on this day")

        # legend
        x = 4.0
        y = h - 4
        for name, color in [("Recording", RECORD_COLOR), ("Motion", "#35c46a"), ("Person", "#ff8a3d"), ("Vehicle", "#b07cff"), ("Animal", "#2ec4b6")]:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color))
            p.drawRoundedRect(QRectF(x, y - 7, 10, 6), 2, 2)
            p.setPen(QColor(theme.MUTED))
            p.drawText(QPointF(x + 14, y), name)
            x += 22 + fm.horizontalAdvance(name)


def _label(seconds: float, step: float) -> str:
    seconds = int(seconds) % int(DAY)
    hh, rem = divmod(seconds, 3600)
    mm, ss = divmod(rem, 60)
    if step < 60:
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    return f"{hh:02d}:{mm:02d}"
