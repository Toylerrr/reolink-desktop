"""Left device list: one card per device, NVR channels in a collapsible list."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from reolink_desktop.devices import Device, DeviceManager
from reolink_desktop.ui import icons, theme
from reolink_desktop.ui.common import Dot, tool_button

STATUS_TEXT = {
    "connected": ("Connected", theme.ONLINE),
    "connecting": ("Connecting…", "#f0b429"),
    "reconnecting": ("Offline, reconnecting…", "#f0b429"),
    "error": ("Offline", theme.DANGER),
    "disconnected": ("Disconnected", theme.OFFLINE),
}


class ChannelRow(QFrame):
    activated = Signal()
    settings = Signal()

    def __init__(self, info: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("channelRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("selected", False)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 3, 4, 3)
        lay.setSpacing(6)
        online = info.get("online", True)
        self.dot = Dot(theme.ONLINE if online else theme.OFFLINE, 6)
        lay.addWidget(self.dot)
        self.name = QLabel(info["name"], objectName="channelName")
        self.name.setProperty("online", "true" if online else "false")
        self.name.setToolTip(info["name"])
        lay.addWidget(self.name, 1)
        self.motion = Dot(theme.DANGER, 8)
        self.motion.setToolTip("Motion detected")
        self.motion.setVisible(False)
        lay.addWidget(self.motion)
        gear = tool_button("gear", "Camera settings", size=16)
        gear.clicked.connect(self.settings)
        gear.setEnabled(online)
        lay.addWidget(gear)

    def set_selected(self, on: bool) -> None:
        self.setProperty("selected", on)
        self.style().unpolish(self)
        self.style().polish(self)

    def set_motion(self, on: bool) -> None:
        self.motion.setVisible(on)

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.activated.emit()


class DeviceCard(QFrame):
    channel_activated = Signal(str, int)
    channel_settings = Signal(str, int)
    action = Signal(str, str)  # action, dev_id

    def __init__(self, dev: Device, expanded: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("deviceCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.dev_id = dev.cfg.id
        self.expanded = expanded
        self.rows: dict[int, ChannelRow] = {}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 10, 12)
        lay.setSpacing(6)

        head = QHBoxLayout()
        name = QLabel(dev.title, objectName="deviceName")
        name.setToolTip(f"{dev.cfg.host}")
        head.addWidget(name, 1)
        gear = tool_button("gear", "Device options", size=18)
        gear.setPopupMode(gear.ToolButtonPopupMode.InstantPopup)
        gear.setStyleSheet("QToolButton::menu-indicator { image: none; }")
        menu = QMenu(gear)
        for key, text, icon_name in (
            ("reconnect", "Reconnect", "refresh"),
            ("info", "Device info", "info"),
            ("edit", "Edit…", "edit"),
            ("remove", "Remove", "trash"),
        ):
            act = QAction(icons.icon(icon_name), text, menu)
            act.triggered.connect(lambda _=False, k=key: self.action.emit(k, self.dev_id))
            menu.addAction(act)
        gear.setMenu(menu)
        head.addWidget(gear)
        lay.addLayout(head)

        status_row = QHBoxLayout()
        text, color = STATUS_TEXT.get(dev.status, ("", theme.OFFLINE))
        status_row.addWidget(Dot(color, 6))
        st = QLabel(text, objectName="deviceStatus")
        if dev.error:
            st.setToolTip(dev.error)
        status_row.addWidget(st, 1)
        single = len(dev.channels) == 1 and not dev.summary.get("is_nvr")
        if single and dev.channels[0].get("wifi"):
            wifi = QLabel()
            wifi.setPixmap(icons.pixmap("wifi", theme.TEXT, 18))
            wifi.setToolTip("Wi-Fi")
            status_row.addWidget(wifi)
        lay.addLayout(status_row)

        if dev.error:
            err = QLabel(dev.error)
            err.setWordWrap(True)
            err.setStyleSheet(f"color:{theme.MUTED}; font-size:8.5pt;")
            lay.addWidget(err)

        if dev.status != "connected":
            return
        if single:
            info = dev.channels[0]
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self._single_channel = info["channel"]
            return

        box = QFrame(objectName="channelBox")
        box.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        bl = QVBoxLayout(box)
        bl.setContentsMargins(4, 2, 4, 6)
        bl.setSpacing(1)
        bases = {c.get("base", c["channel"]): c.get("online", True) for c in dev.channels}
        self.btn_header = QPushButton(f"Channel {sum(bases.values())}/{len(bases)}", objectName="channelHeader")
        self.btn_header.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.btn_header.setIconSize(QSize(14, 14))
        self.btn_header.clicked.connect(self._toggle)
        bl.addWidget(self.btn_header)
        self.list_host = QWidget()
        ll = QVBoxLayout(self.list_host)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(1)
        for info in dev.channels:
            r = ChannelRow(info)
            ch = info["channel"]
            r.activated.connect(lambda ch=ch: self.channel_activated.emit(self.dev_id, ch))
            r.settings.connect(lambda ch=ch: self.channel_settings.emit(self.dev_id, ch))
            self.rows[ch] = r
            ll.addWidget(r)
        bl.addWidget(self.list_host)
        lay.addWidget(box)
        self._apply_expanded()

    _single_channel: Optional[int] = None

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if self._single_channel is not None and e.button() == Qt.MouseButton.LeftButton:
            self.channel_activated.emit(self.dev_id, self._single_channel)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        if self._single_channel is not None:
            self.channel_settings.emit(self.dev_id, self._single_channel)

    def _toggle(self) -> None:
        self.expanded = not self.expanded
        self._apply_expanded()

    def _apply_expanded(self) -> None:
        self.list_host.setVisible(self.expanded)
        self.btn_header.setIcon(icons.icon("chevron-up" if self.expanded else "chevron-down"))

    def set_selected(self, slot: Optional[tuple[str, int]]) -> None:
        for ch, r in self.rows.items():
            r.set_selected(slot == (self.dev_id, ch))
        if self._single_channel is not None:
            on = slot == (self.dev_id, self._single_channel)
            self.setStyleSheet(f"#deviceCard {{ border: 1px solid {theme.ACCENT if on else 'transparent'}; }}")

    def set_motion(self, dev: Device) -> None:
        for info in dev.channels:
            r = self.rows.get(info["channel"])
            if r:
                st = info.get("state", {})
                r.set_motion(bool(st.get("motion") or any(st.get("ai", {}).values())
                                  or any(z["on"] for z in st.get("smart", {}).values())))


class Sidebar(QWidget):
    channel_activated = Signal(str, int)
    channel_settings = Signal(str, int)
    add_requested = Signal()
    device_action = Signal(str, str)

    def __init__(self, manager: DeviceManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setFixedWidth(290)
        self.manager = manager
        self.cards: dict[str, DeviceCard] = {}
        self._sigs: dict[str, tuple] = {}
        self._expanded: dict[str, bool] = {}
        self._selected: Optional[tuple[str, int]] = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 14, 6, 12)
        head = QHBoxLayout()
        head.setContentsMargins(8, 0, 8, 0)
        head.addWidget(QLabel("Device", objectName="sidebarTitle"), 1)
        add = tool_button("plus-circle", "Add device", size=24)
        add.setIcon(icons.icon("plus-circle", "#ffffff", "#ffffff"))
        add.clicked.connect(self.add_requested)
        head.addWidget(add)
        lay.addLayout(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_host = QWidget()
        self.list_lay = QVBoxLayout(self.list_host)
        self.list_lay.setContentsMargins(0, 6, 6, 0)
        self.list_lay.setSpacing(12)
        self.list_lay.addStretch(1)
        scroll.setWidget(self.list_host)
        lay.addWidget(scroll, 1)

        self.empty = QLabel("No devices yet.\nClick + to add a camera or NVR.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setStyleSheet(f"color:{theme.MUTED}; padding:30px;")
        self.list_lay.insertWidget(0, self.empty)

        manager.devices_changed.connect(self.rebuild)
        manager.device_updated.connect(self.update_device)
        self.rebuild()

    @staticmethod
    def _signature(dev: Device) -> tuple:
        return (
            dev.status,
            dev.error,
            dev.title,
            tuple((c["channel"], c["name"], c.get("online"), c.get("wifi")) for c in dev.channels),
        )

    def rebuild(self) -> None:
        for dev_id, card in self.cards.items():
            self._expanded[dev_id] = card.expanded
            card.setParent(None)
            card.deleteLater()
        self.cards.clear()
        self._sigs.clear()
        for i, dev in enumerate(self.manager.devices.values()):
            self._make_card(dev, i)
        self.empty.setVisible(not self.cards)

    def _make_card(self, dev: Device, index: int) -> None:
        dev_id = dev.cfg.id
        if dev_id in self.cards:
            self._expanded[dev_id] = self.cards[dev_id].expanded
        card = DeviceCard(dev, self._expanded.get(dev_id, True))
        card.channel_activated.connect(self._activated)
        card.channel_settings.connect(self.channel_settings)
        card.action.connect(self.device_action)
        card.set_selected(self._selected)
        card.set_motion(dev)
        self.cards[dev_id] = card
        self._sigs[dev_id] = self._signature(dev)
        self.list_lay.insertWidget(index + 1, card)

    def update_device(self, dev_id: str) -> None:
        dev = self.manager.get(dev_id)
        card = self.cards.get(dev_id)
        if dev is None or card is None:
            return
        if self._signature(dev) != self._sigs.get(dev_id):
            index = self.list_lay.indexOf(card) - 1
            self._expanded[dev_id] = card.expanded
            card.setParent(None)
            card.deleteLater()
            del self.cards[dev_id]
            self._make_card(dev, index)
        else:
            card.set_motion(dev)

    def _activated(self, dev_id: str, ch: int) -> None:
        self.set_selected((dev_id, ch))
        self.channel_activated.emit(dev_id, ch)

    def set_selected(self, slot: Optional[tuple[str, int]]) -> None:
        self._selected = slot
        for card in self.cards.values():
            card.set_selected(slot)
