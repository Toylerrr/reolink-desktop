"""Event feed: everything the cameras detected on a day, with pictures. Click one to play that moment."""
from __future__ import annotations

import datetime as dt
from typing import Optional

from PySide6.QtCore import QDate, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QDateEdit,
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from reolink_desktop.config import prefs
from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import theme
from reolink_desktop.ui.common import Dot, ToggleSwitch, calendar_widget, section_label, tool_button
from reolink_desktop.ui.thumbs import KEY_ROLE, Thumbnails, thumb_time
from reolink_desktop.ui.timeline import EVENT_COLORS

REFRESH_MS = 60_000  # look for new events while today is on screen
PICTURE = QSize(256, 144)
CARD = QSize(272, 206)
MAX_PICTURES = 240

SMART_COLOR = "#ff6b81"
# (trigger name from the recordings, label, colour), most important first
EVENT_TYPES = [
    ("Person", "Person"),
    ("Vehicle", "Vehicle"),
    ("Animal", "Animal"),
    ("Doorbell", "Doorbell"),
    ("Package", "Package"),
    ("Face", "Face"),
    ("Crying", "Crying"),
    ("Crossline", "Line crossing"),
    ("Intrusion", "Zone intrusion"),
    ("Linger", "Loitering"),
    ("Forgotten Item", "Item left behind"),
    ("Taken Item", "Item taken"),
    ("Io", "Alarm input"),
    ("Motion", "Motion only"),
]
LABELS = dict(EVENT_TYPES)
COLORS = {name: dict(EVENT_COLORS).get(name, SMART_COLOR) for name in LABELS}
ALWAYS_LISTED = {"Person", "Vehicle", "Animal", "Motion"}  # the others are listed once they have been seen
DEFAULTS = {"hidden_types": ["Motion"], "hidden_cameras": [], "seen_types": []}

Slot = tuple[str, int]


def event_kinds(triggers: list[str]) -> list[str]:
    """What an event is about. Nearly everything is also motion, so that only counts when there is nothing else."""
    kinds = [name for name in LABELS if name in triggers and name != "Motion"]
    return kinds or ["Motion"]


def _local(when: dt.datetime) -> dt.datetime:
    """Camera local time, comparable between devices that do and don't report a time zone."""
    return when.replace(tzinfo=None)


class EventPictures(Thumbnails):
    def __init__(self, manager: DeviceManager, view: QListWidget) -> None:
        super().__init__(manager, view, PICTURE, MAX_PICTURES)

    def loaded(self, _key: tuple) -> None:
        self.view.viewport().update()


class CardDelegate(QStyledItemDelegate):
    """Draws an event: picture, what was detected, the camera and the time."""

    def __init__(self, pictures: EventPictures) -> None:
        super().__init__(pictures)
        self.pictures = pictures

    def sizeHint(self, _option, _index) -> QSize:  # noqa: N802
        return CARD

    def paint(self, p: QPainter, option, index) -> None:
        ev = index.data(Qt.ItemDataRole.UserRole)
        if ev is None:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        card = option.rect.adjusted(3, 3, -3, -3)
        if option.state & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(theme.HOVER))
            p.drawRoundedRect(QRectF(card), 8, 8)
        pic = QRect(card.left() + 5, card.top() + 5, PICTURE.width(), PICTURE.height())
        self.pictures.picture(index.data(KEY_ROLE)).paint(p, pic)

        x, y, w = pic.left() + 2, pic.bottom() + 6, pic.width() - 4
        bold = QFont(option.font)
        bold.setWeight(QFont.Weight.DemiBold)
        p.setFont(bold)
        fm = p.fontMetrics()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(COLORS[ev["kinds"][0]]))
        p.drawEllipse(QRectF(x, y + fm.height() / 2 - 4, 8, 8))
        p.setPen(QColor(theme.TEXT))
        title = ", ".join(LABELS[k].replace(" only", "") for k in ev["kinds"])
        line = QRect(x + 14, y, w - 14, fm.height())
        p.drawText(line, Qt.AlignmentFlag.AlignVCenter, fm.elidedText(title, Qt.TextElideMode.ElideRight, line.width()))

        p.setFont(option.font)
        fm = p.fontMetrics()
        p.setPen(QColor(theme.MUTED))
        when = f"{ev['start']:%H:%M:%S}" if ev["exact"] or not ev["long"] else f"{ev['start']:%H:%M} – {ev['end']:%H:%M}"
        line = QRect(x, y + fm.height() + 3, w, fm.height())
        p.drawText(line, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, when)
        room = w - fm.horizontalAdvance(when) - 10
        p.drawText(line, Qt.AlignmentFlag.AlignVCenter, fm.elidedText(ev["camera"], Qt.TextElideMode.ElideRight, room))
        p.restore()


class EventFeed(QWidget):
    open_event = Signal(str, int, object)  # device id, channel, datetime to play from
    solo_changed = Signal()

    def __init__(self, manager: DeviceManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.solo: Optional[Slot] = None  # show just this camera for now (sidebar click)
        self._cams: dict[Slot, str] = {}
        self._found: dict[Slot, list[dict]] = {}  # finished searches of the selected day
        self._failed: set[Slot] = set()
        self._running: dict[str, Slot] = {}  # one search at a time per device
        self._stale: set[Slot] = set()  # searched before, look for new events
        self._gen = 0
        self._today = True  # stay on today when midnight passes
        self._shown: Optional[list] = None

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- the feed ---------------------------------------------------------
        center = QWidget()
        cl = QVBoxLayout(center)
        cl.setContentsMargins(14, 10, 6, 0)
        head = QHBoxLayout()
        self.btn_prev = tool_button("chevron-left", "Previous day")
        self.btn_prev.clicked.connect(lambda: self.date.setDate(self.date.date().addDays(-1)))
        self.date = QDateEdit(QDate.currentDate())
        self.date.setCalendarPopup(True)
        self.date.setCalendarWidget(calendar_widget())
        self.date.setDisplayFormat("ddd d MMM yyyy")
        self.date.setMaximumDate(QDate.currentDate())
        self.date.setKeyboardTracking(False)
        self.date.setMinimumWidth(160)
        self.date.dateChanged.connect(self._day_changed)
        self.btn_next = tool_button("chevron-right", "Next day")
        self.btn_next.clicked.connect(lambda: self.date.setDate(self.date.date().addDays(1)))
        self.btn_today = QPushButton("Today")
        self.btn_today.clicked.connect(self._go_today)
        self.btn_solo = QPushButton()
        self.btn_solo.setToolTip("Show all cameras again")
        self.btn_solo.clicked.connect(lambda: self.solo and self.toggle_solo(*self.solo))
        self.btn_solo.hide()
        self.lbl_status = QLabel()
        self.lbl_status.setStyleSheet(f"color:{theme.MUTED};")
        reload_btn = tool_button("refresh", "Reload")
        reload_btn.clicked.connect(self.reload)
        for w in (self.btn_prev, self.date, self.btn_next, self.btn_today, self.btn_solo):
            head.addWidget(w)
        head.addStretch(1)
        head.addWidget(self.lbl_status)
        head.addWidget(reload_btn)
        cl.addLayout(head)

        self.empty = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setStyleSheet(f"color:{theme.MUTED}; font-size:11pt;")
        cl.addWidget(self.empty, 1)
        self.list = QListWidget()
        self.list.setStyleSheet("QListWidget { background: transparent; padding: 0; }")
        self.list.setViewMode(QListView.ViewMode.IconMode)
        self.list.setResizeMode(QListView.ResizeMode.Adjust)
        self.list.setMovement(QListView.Movement.Static)
        self.list.setUniformItemSizes(True)
        self.list.setGridSize(CARD)
        self.list.setMouseTracking(True)
        self.list.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.list.verticalScrollBar().setSingleStep(40)
        self.list.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pictures = EventPictures(manager, self.list)
        self.list.setItemDelegate(CardDelegate(self.pictures))
        self.list.itemClicked.connect(self._open)
        for k in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            sc = QShortcut(QKeySequence(k), self.list, context=Qt.ShortcutContext.WidgetShortcut)
            sc.activated.connect(lambda: self._open(self.list.currentItem()))
        cl.addWidget(self.list, 1)
        root.addWidget(center, 1)

        # ---- filters -----------------------------------------------------------
        side = QWidget(objectName="panel")
        side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        side.setFixedWidth(260)
        outer = QVBoxLayout(side)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea, #filters { background: transparent; border: none; }")
        inner = QWidget(objectName="filters")
        scroll.setWidget(inner)
        outer.addWidget(scroll)
        fl = QVBoxLayout(inner)
        fl.setContentsMargins(14, 14, 14, 14)
        fl.addWidget(section_label("Show these events"))
        self.type_rows: dict[str, tuple[QWidget, QLabel]] = {}
        for name, label in EVENT_TYPES:
            row, count = self._filter_row(label, name not in self._pref("hidden_types"),
                                          lambda on, n=name: self._toggle("hidden_types", n, on), COLORS[name])
            if name == "Motion":
                row.setToolTip("Movement where no person, vehicle, animal or anything else was recognised")
            self.type_rows[name] = (row, count)
            fl.addWidget(row)
        fl.addSpacing(12)
        fl.addWidget(section_label("Cameras"))
        self.cam_lay = QVBoxLayout()
        self.cam_lay.setSpacing(fl.spacing())
        fl.addLayout(self.cam_lay)
        fl.addStretch(1)
        root.addWidget(side)

        self._timer = QTimer(self, interval=REFRESH_MS)
        self._timer.timeout.connect(self._tick)
        manager.device_updated.connect(self._devices_updated)
        manager.devices_changed.connect(self._devices_updated)
        self._update_nav()
        self._render()

    @staticmethod
    def _filter_row(text: str, on: bool, changed, color: str = "") -> tuple[QWidget, QLabel]:
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 2, 0, 2)
        if color:
            lay.addWidget(Dot(color, 8))
        name = QLabel(text)
        name.setToolTip(text)
        name.setMinimumWidth(20)  # let long camera names be cut off instead of widening the panel
        lay.addWidget(name, 1)
        count = QLabel()
        count.setStyleSheet(f"color:{theme.MUTED};")
        lay.addWidget(count)
        switch = ToggleSwitch()
        switch.setAccessibleName(text)
        switch.setChecked(on)
        switch.toggled.connect(changed)
        lay.addWidget(switch)
        return row, count

    # ---- settings ---------------------------------------------------------------
    @staticmethod
    def _pref(key: str) -> list[str]:
        return prefs().get("event_feed", {}).get(key, DEFAULTS[key])

    def _set_pref(self, key: str, values) -> None:
        prefs().set("event_feed", {**prefs().get("event_feed", {}), key: sorted(values)})

    def _toggle(self, key: str, name: str, on: bool) -> None:
        hidden = set(self._pref(key))
        hidden.discard(name) if on else hidden.add(name)
        self._set_pref(key, hidden)
        self._search()
        self._render()

    def toggle_solo(self, dev_id: str, ch: int) -> None:
        """Show only this camera, or all of them again."""
        slot = (dev_id, ch)
        if slot not in self._cams:  # the second lens of a camera whose lenses share their events
            dev = self.manager.get(dev_id)
            info = dev.channel(ch) if dev else None
            slot = (dev_id, info["base"]) if info else slot
        if slot not in self._cams:
            return
        self.solo = None if self.solo == slot else slot
        self.btn_solo.setVisible(self.solo is not None)
        self.btn_solo.setText(f"Only {self._cams[slot]}  ✕")
        self.solo_changed.emit()
        self._search()
        self._render()

    # ---- day ----------------------------------------------------------------------
    def _day(self) -> dt.date:
        d = self.date.date()
        return dt.date(d.year(), d.month(), d.day())

    def _day_changed(self, day: QDate) -> None:
        self._today = day == QDate.currentDate()
        self._update_nav()
        self.reload()

    def _update_nav(self) -> None:
        self.btn_next.setEnabled(self.date.date() < QDate.currentDate())
        self.btn_today.setEnabled(self.date.date() != QDate.currentDate())

    def _go_today(self) -> None:
        self.date.setMaximumDate(QDate.currentDate())
        self.date.setDate(QDate.currentDate())

    def _tick(self) -> None:
        """New events, and a new day after midnight."""
        self.date.setMaximumDate(QDate.currentDate())
        if self._today and self.date.date() != QDate.currentDate():
            self._go_today()
            return
        self._update_nav()
        if self._today:
            self._stale = set(self._found)
            self._failed.clear()
            self.pictures.retry_failed()
            self._search()

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self._devices_updated()
        self._tick()
        self._search()
        self._timer.start()
        self.pictures.schedule()

    def hideEvent(self, e) -> None:  # noqa: N802
        super().hideEvent(e)
        self._timer.stop()

    # ---- searching ----------------------------------------------------------------
    def _devices_updated(self, *_args) -> None:
        if not self.isVisible():
            return
        cams: dict[Slot, str] = {}
        for dev_id, dev in self.manager.devices.items():
            seen: set[int] = set()
            for info in dev.channels:
                base = info.get("base", info["channel"])
                name = info["name"]
                if not info.get("own_events"):
                    if base in seen:
                        continue  # the second lens of a dual-lens camera shares the same events
                    name = name.replace(" (Wide)", "")
                seen.add(base)
                cams[(dev_id, info["channel"])] = name
        if cams != self._cams:
            self._cams = cams
            self._found = {s: f for s, f in self._found.items() if s in cams}
            if self.solo and self.solo not in cams:
                self.solo = None
                self.btn_solo.hide()
                self.solo_changed.emit()
            self._build_cameras()
            self._render()
        self._search()

    def _build_cameras(self) -> None:
        while self.cam_lay.count():
            self.cam_lay.takeAt(0).widget().deleteLater()
        for slot, name in self._cams.items():
            key = f"{slot[0]}:{slot[1]}"
            row, _ = self._filter_row(name, key not in self._pref("hidden_cameras"),
                                      lambda on, k=key: self._toggle("hidden_cameras", k, on))
            self.cam_lay.addWidget(row)

    def _wanted(self) -> list[Slot]:
        if self.solo:
            return [self.solo]
        hidden = self._pref("hidden_cameras")
        return [s for s in self._cams if f"{s[0]}:{s[1]}" not in hidden]

    def reload(self) -> None:
        self._gen += 1
        self._running.clear()
        self._found.clear()
        self._failed.clear()
        self._stale.clear()
        self.pictures.retry_failed()
        self._search()
        self._render()

    def _connected(self, slot: Slot) -> bool:
        dev = self.manager.get(slot[0])
        return bool(dev and dev.service and dev.status == "connected")

    def _waiting(self) -> list[Slot]:
        """Cameras to search, those without any result first."""
        todo = [s for s in self._wanted() if s not in self._failed and (s not in self._found or s in self._stale) and self._connected(s)]
        return sorted(todo, key=lambda s: s in self._found)

    def _search(self) -> None:
        if not self.isVisible():
            return
        for slot in self._waiting():
            if slot[0] not in self._running:
                self._start(slot)

    def _start(self, slot: Slot) -> None:
        gen, day = self._gen, self._day()
        self._running[slot[0]] = slot

        def finish() -> None:
            self._running.pop(slot[0], None)
            self._stale.discard(slot)
            self._search()
            self._render()

        def done(events: list[dict]) -> None:
            if gen == self._gen:
                self._found[slot] = [self._prepare(slot, ev) for ev in events]
                self._remember_types(self._found[slot])
                finish()

        def fail(_e) -> None:
            if gen == self._gen:
                self._failed.add(slot)
                finish()

        # not manager.run(): the failed cameras are listed above the feed instead of one message each
        self.manager.bridge.submit(self.manager.get(slot[0]).service.day_events(slot[1], day), done, fail)

    @staticmethod
    def _prepare(slot: Slot, ev: dict) -> dict:
        long_one = (ev["end"] - ev["start"]).total_seconds() > 600
        picture = ev["start"] if ev["exact"] else thumb_time(ev)
        return dict(ev, slot=slot, kinds=event_kinds(ev["triggers"]), long=long_one, picture=(slot, picture))

    def _remember_types(self, events: list[dict]) -> None:
        seen = set(self._pref("seen_types"))
        new = {k for ev in events for k in ev["kinds"]} - ALWAYS_LISTED - seen
        if new:
            self._set_pref("seen_types", seen | new)

    # ---- showing --------------------------------------------------------------------
    def _render(self) -> None:
        wanted = self._wanted()
        hidden = set(self._pref("hidden_types"))
        found: dict[tuple, dict] = {}
        for slot in wanted:
            base = self._base(slot)
            for ev in self._found.get(slot, []):
                # lenses that report their own events can still list the same one
                found.setdefault((base, ev["start"], ev["end"], *ev["kinds"]), dict(ev, camera=self._cams[slot]))
        events = sorted(found.values(), key=lambda ev: _local(ev["start"]), reverse=True)
        shown = [ev for ev in events if not hidden.issuperset(ev["kinds"])]

        listed = ALWAYS_LISTED | set(self._pref("seen_types"))
        for name, (row, count) in self.type_rows.items():
            row.setVisible(name in listed)
            n = sum(name in ev["kinds"] for ev in events)
            count.setText(str(n) if n else "")

        if shown != self._shown:
            self._fill(shown)
        self._status(wanted, len(shown), len(events) - len(shown))

    def _base(self, slot: Slot) -> tuple:
        dev = self.manager.get(slot[0])
        info = dev.channel(slot[1]) if dev else None
        return slot[0], info.get("base", slot[1]) if info else slot[1]

    def _fill(self, shown: list[dict]) -> None:
        self._shown = shown
        bar = self.list.verticalScrollBar()
        pos = bar.value()
        self.list.clear()
        for ev in shown:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, ev)
            item.setData(KEY_ROLE, ev["picture"])
            item.setData(Qt.ItemDataRole.AccessibleTextRole,
                         f"{', '.join(LABELS[k] for k in ev['kinds'])}, {ev['camera']}, {ev['start']:%H:%M:%S}")
            self.list.addItem(item)
        self.list.doItemsLayout()
        bar.setValue(pos)
        self.pictures.schedule()

    def _status(self, wanted: list[Slot], shown: int, hidden: int) -> None:
        first = [s for s in wanted if s not in self._found and s not in self._failed and self._connected(s)]
        failed = [self._cams[s] for s in wanted if s in self._failed]
        parts = []
        if first:
            parts.append(f"Searching, {len(first)} camera{'s' if len(first) != 1 else ''} to go…")
        if failed:
            parts.append(f"Could not search {', '.join(failed)}")
        parts.append(f"{shown} event{'s' if shown != 1 else ''}" + (f", {hidden} filtered out" if hidden else ""))
        self.lbl_status.setText("  ·  ".join(parts))

        self.list.setVisible(shown > 0)
        self.empty.setVisible(shown == 0)
        if first:
            text = "Searching for events…"
        elif not self._cams or not any(self._connected(s) for s in self._cams):
            text = "Events show up here once a device is connected."
        elif not wanted:
            text = "All cameras are switched off on the right."
        elif hidden:
            text = f"Nothing to show with these filters. {hidden} other event{'s' if hidden != 1 else ''} filtered out."
        elif failed:
            text = "Could not search the recordings. Press reload to try again."
        else:
            text = "Nothing was detected on this day."
        self.empty.setText(text)

    def _open(self, item: Optional[QListWidgetItem]) -> None:
        ev = item.data(Qt.ItemDataRole.UserRole) if item else None
        if ev:
            self.open_event.emit(*ev["slot"], ev["play"])
