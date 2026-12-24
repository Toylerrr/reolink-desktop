"""Editor for the weekly recording schedule: a day by hour grid per recording type."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from reolink_desktop.schedule import DAYS
from reolink_desktop.ui import theme

DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
# The device's names for recording types, in the order to show them. Others are shown under their own name.
TYPES = {
    "normal": "Continuous",
    "timing": "Continuous",
    "md": "Motion",
    "people": "Person",
    "vehicle": "Vehicle",
    "dog_cat": "Animal",
    "face": "Face",
    "package": "Package",
    "visitor": "Doorbell",
}


def type_label(kind: str) -> str:
    return TYPES.get(kind.lower(), kind.replace("_", " ").capitalize())


def _type_order(kind: str) -> int:
    order = list(TYPES)
    return order.index(kind.lower()) if kind.lower() in order else len(order)


class ScheduleGrid(QWidget):
    """Seven rows of hours. Drag to paint; click a day's name or an hour above the grid to switch all of it."""

    changed = Signal()

    LEFT, TOP = 84, 22

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.cells: list[bool] = []
        self._paint_value: Optional[bool] = None
        self._last: Optional[tuple[int, int]] = None
        self.setMinimumSize(560, self.TOP + DAYS * 30)

    @property
    def cols(self) -> int:
        return len(self.cells) // DAYS

    def table(self) -> str:
        return "".join("1" if c else "0" for c in self.cells)

    def set_table(self, table: str) -> None:
        self.cells = [c == "1" for c in table]
        self._paint_value = self._last = None
        self.update()

    def set_all(self, on: bool) -> None:
        self._set(range(len(self.cells)), on)

    def _set(self, indexes, on: bool) -> None:
        for i in indexes:
            self.cells[i] = on
        self.changed.emit()
        self.update()

    def _area(self) -> QRectF:
        return QRectF(self.LEFT, self.TOP, self.width() - self.LEFT, self.height() - self.TOP)

    def _at(self, pos: QPointF) -> tuple[int, int]:
        """(day, column) under the mouse; -1 or too large when outside the grid."""
        r = self._area()
        return int((pos.y() - r.top()) // (r.height() / DAYS)), int((pos.x() - r.left()) // (r.width() / self.cols))

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() != Qt.MouseButton.LeftButton or not self.cells:
            return
        day, col = self._at(e.position())
        on_day, on_col = 0 <= day < DAYS, 0 <= col < self.cols
        if on_day and on_col:
            self._paint_value = not self.cells[day * self.cols + col]
            self._last = (day, col)
            self._set([day * self.cols + col], self._paint_value)
        elif on_day and col < 0:
            self._toggle(range(day * self.cols, (day + 1) * self.cols))
        elif on_col and day < 0:
            self._toggle(range(col, len(self.cells), self.cols))

    def _toggle(self, indexes: range) -> None:
        self._set(indexes, not all(self.cells[i] for i in indexes))

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._paint_value is None or self._last is None:
            return
        day, col = self._at(e.position())
        day, col = min(max(day, 0), DAYS - 1), min(max(col, 0), self.cols - 1)
        # fill in the cells a quick drag skipped
        (d0, c0), self._last = self._last, (day, col)
        steps = max(abs(day - d0), abs(col - c0), 1)
        path = {(round(d0 + (day - d0) * s / steps), round(c0 + (col - c0) * s / steps)) for s in range(steps + 1)}
        self._set([d * self.cols + c for d, c in path], self._paint_value)

    def mouseReleaseEvent(self, _e) -> None:  # noqa: N802
        self._paint_value = self._last = None

    def paintEvent(self, _e) -> None:  # noqa: N802
        if not self.cells:
            return
        p = QPainter(self)
        r = self._area()
        cw, ch = r.width() / self.cols, r.height() / DAYS
        p.setPen(QColor(theme.MUTED))
        for hour in range(0, 24, 3):
            p.drawText(QRectF(r.left() + hour * r.width() / 24, 0, 60, self.TOP - 4),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, f"{hour}:00")
        for day, name in enumerate(DAY_NAMES):
            p.drawText(QRectF(0, r.top() + day * ch, self.LEFT - 8, ch), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name)
        on, off = QColor(theme.ACCENT), QColor(theme.PANEL_2)
        for i, value in enumerate(self.cells):
            day, col = divmod(i, self.cols)
            p.fillRect(QRectF(r.left() + col * cw + 1, r.top() + day * ch + 1, cw - 2, ch - 2), on if value else off)


class ScheduleEditor(QWidget):
    def __init__(self, tables: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.original = dict(tables)
        self.tables = dict(tables)
        self.kind = ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        hint = QLabel("Blue hours are recorded. Pick what to record, then drag over the hours. "
                      "Click a day or an hour to switch all of it.")
        hint.setStyleSheet(f"color:{theme.MUTED};")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        row = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}
        group = QButtonGroup(self)
        for kind in sorted(tables, key=_type_order):
            b = QPushButton(type_label(kind))
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, k=kind: self.show_type(k))
            group.addButton(b)
            self.buttons[kind] = b
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self.grid = ScheduleGrid()
        self.grid.changed.connect(self._changed)
        lay.addWidget(self.grid, 1)
        actions = QHBoxLayout()
        for text, on in (("Always", True), ("Never", False)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, v=on: self.grid.set_all(v))
            actions.addWidget(b)
        actions.addStretch(1)
        lay.addLayout(actions)
        self.show_type(next(iter(self.buttons)))

    def show_type(self, kind: str) -> None:
        self.kind = kind
        self.buttons[kind].setChecked(True)
        self.grid.set_table(self.tables[kind])

    def _changed(self) -> None:
        self.tables[self.kind] = self.grid.table()

    def changes(self) -> dict[str, str]:
        return {k: t for k, t in self.tables.items() if t != self.original[k]}
