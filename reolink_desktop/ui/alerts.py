"""Desktop notifications for motion / person / vehicle / animal events."""
from __future__ import annotations

import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QGuiApplication, QIcon, QImage
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMenu, QSystemTrayIcon, QVBoxLayout, QWidget

from reolink_desktop.config import prefs
from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import icons, theme
from reolink_desktop.ui.common import tool_button
from reolink_desktop.ui.liveview import LiveTile

ALERT_TYPES = [
    ("people", "Person"),
    ("vehicle", "Vehicle"),
    ("dog_cat", "Animal"),
    ("visitor", "Doorbell press"),
    ("package", "Package"),
    ("motion", "Motion (any)"),
]
DEFAULTS = {"enabled": True, "types": ["people", "vehicle", "dog_cat", "visitor", "package"], "cooldown": 60, "muted": [],
            "style": "pip", "pip_seconds": 30, "when_focused": False}
REVEAL_MAX_WAIT_MS = 4000
STYLES = [("pip", "Live video pop-up"), ("notification", "Windows notification")]


class AlertPip(QWidget):
    """Small always-on-top live view of the camera that raised an alert (bottom-right of the screen)."""

    open_requested = Signal(str, int)

    def __init__(self, manager: DeviceManager) -> None:
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setObjectName("pip")
        self.setStyleSheet(f"#pip {{ background:{theme.BG}; border:1px solid {theme.ACCENT}; border-radius:8px; }}")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.resize(420, 270)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 6)
        lay.setSpacing(4)
        head = QHBoxLayout()
        self.title = QLabel()
        self.title.setStyleSheet("font-weight:600;")
        head.addWidget(self.title, 1)
        self.time = QLabel()
        self.time.setStyleSheet(f"color:{theme.MUTED}; font-size:9pt;")
        head.addWidget(self.time)
        close = tool_button("x", "Close", size=14)
        close.clicked.connect(self.dismiss)
        head.addWidget(close)
        lay.addLayout(head)
        self.tile = LiveTile(manager)
        self.tile.show_border = False
        self.tile.setToolTip("Click to open this camera in the app")
        self.tile.clicked.connect(lambda: self.tile.slot and self.open_requested.emit(*self.tile.slot))
        lay.addWidget(self.tile, 1)
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self.dismiss)
        # The pop-up stays hidden while the stream connects, and appears as soon as there is a
        # picture: a snapshot (usually well under a second) or the first live frame.
        self._pending = False
        self._seconds = 30
        self._gen = 0
        self._reveal_timer = QTimer(self, singleShot=True, interval=REVEAL_MAX_WAIT_MS)
        self._reveal_timer.timeout.connect(self._reveal)
        self.tile.pipe.first_frame.connect(self._reveal)
        if self.tile.av:
            self.tile.av.first_frame.connect(self._reveal)
        self.manager = manager

    def show_alert(self, slot: tuple[str, int], title: str, seconds: int) -> None:
        self.title.setText(title)
        self.time.setText(time.strftime("%H:%M:%S"))
        self._seconds = seconds
        self._gen += 1
        self.layout().activate()  # size the tile before it starts decoding, even while hidden
        if slot != self.tile.slot:
            self.tile.assign(slot, "sub")
            self._fetch_snapshot(slot, self._gen)
        self.tile.refresh_overlay()
        if self.isVisible():
            self._timer.start(seconds * 1000)
            return
        self._pending = True
        self._reveal_timer.start()

    def _fetch_snapshot(self, slot: tuple[str, int], gen: int) -> None:
        dev = self.manager.get(slot[0])
        if not (dev and dev.service and dev.status == "connected"):
            return

        def done(data) -> None:
            if gen != self._gen or self.tile.slot != slot or not data:
                return
            img = QImage.fromData(data)
            if not img.isNull() and self.tile.current_image() is None:
                self.tile.set_frame(img)
                self._reveal()

        self.manager.bridge.submit(dev.service.snapshot(slot[1], "sub"), done, lambda _e: None)

    def _reveal(self) -> None:
        if not self._pending:
            return
        self._pending = False
        self._reveal_timer.stop()
        screen = QGuiApplication.primaryScreen().availableGeometry()
        self.move(screen.right() - self.width() - 16, screen.bottom() - self.height() - 16)
        self.show()
        self.raise_()
        self._timer.start(self._seconds * 1000)

    def dismiss(self) -> None:
        self._pending = False
        self._gen += 1
        self._reveal_timer.stop()
        self._timer.stop()
        self.tile.assign(None, "sub")
        self.hide()



class Alerts(QObject):
    open_camera = Signal(str, int)

    def __init__(self, manager: DeviceManager, window) -> None:
        super().__init__(window)
        self.manager = manager
        self.window = window
        self._state: dict[tuple[str, int, str], bool] = {}
        self._last: dict[tuple[str, int, str], float] = {}
        self._last_click: tuple[str, int] | None = None
        self.tray = QSystemTrayIcon(QIcon(icons.pixmap("camera", theme.ACCENT, 64, 1)), window)
        self.tray.setToolTip("Reolink Desktop")
        self.tray.activated.connect(lambda reason: reason == QSystemTrayIcon.ActivationReason.Trigger and self._show_window())
        self.tray.messageClicked.connect(self._message_clicked)
        menu = QMenu()
        menu.addAction("Show Reolink Desktop", self._show_window)
        self.toggle_action = QAction("Desktop alerts on", menu, checkable=True)
        self.toggle_action.setChecked(self.settings()["enabled"])
        self.toggle_action.toggled.connect(lambda on: self.update_settings(enabled=on))
        menu.addAction(self.toggle_action)
        menu.addSeparator()
        menu.addAction("Quit", getattr(window, "quit_app", window.close))
        self.tray.setContextMenu(menu)
        self._tray_menu = menu
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        manager.device_updated.connect(self._device_updated)
        self.pip = AlertPip(manager)
        self.pip.open_requested.connect(self._pip_open)

    # ---- settings -----------------------------------------------------------
    def settings(self) -> dict:
        s = {**DEFAULTS, **prefs().get("alerts", {})}
        if s.get("style") not in dict(STYLES):
            s["style"] = "pip"
        return s

    def app_in_front(self) -> bool:
        w = self.window
        return w.isVisible() and not w.isMinimized() and w.isActiveWindow()

    def update_settings(self, **changes) -> None:
        s = self.settings()
        s.update(changes)
        prefs().set("alerts", s)
        self.toggle_action.blockSignals(True)
        self.toggle_action.setChecked(s["enabled"])
        self.toggle_action.blockSignals(False)

    def build_menu(self, menu: QMenu) -> None:
        """Fill the bell-button menu."""
        menu.clear()
        s = self.settings()
        act = menu.addAction("Desktop alerts")
        act.setCheckable(True)
        act.setChecked(s["enabled"])
        act.toggled.connect(lambda on: self.update_settings(enabled=on))
        menu.addSeparator()
        for key, label in ALERT_TYPES:
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(key in s["types"])
            a.setEnabled(s["enabled"])
            a.toggled.connect(lambda on, k=key: self._toggle_type(k, on))
        menu.addSeparator()
        menu.addSection("Show alerts as")
        for key, label in STYLES:
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(s["style"] == key)
            a.triggered.connect(lambda _=False, v=key: self.update_settings(style=v))
        pip_time = menu.addMenu("Keep the pop-up open for…")
        for secs in (10, 30, 60, 120):
            a = pip_time.addAction(f"{secs} s")
            a.setCheckable(True)
            a.setChecked(s["pip_seconds"] == secs)
            a.triggered.connect(lambda _=False, v=secs: self.update_settings(pip_seconds=v))
        front = menu.addAction("Also alert while the app is in front")
        front.setCheckable(True)
        front.setChecked(s["when_focused"])
        front.toggled.connect(lambda on: self.update_settings(when_focused=on))
        menu.addSeparator()
        cool = menu.addMenu("Repeat alerts for a camera at most every…")
        for secs in (0, 30, 60, 300, 900):
            a = cool.addAction("Every event" if secs == 0 else (f"{secs} s" if secs < 60 else f"{secs // 60} min"))
            a.setCheckable(True)
            a.setChecked(s["cooldown"] == secs)
            a.triggered.connect(lambda _=False, v=secs: self.update_settings(cooldown=v))
        mute = menu.addMenu("Alert for these cameras")
        for dev_id, dev in self.manager.devices.items():
            for info in dev.channels:
                key = f"{dev_id}:{info['channel']}"
                a = mute.addAction(f"{dev.title} · {info['name']}")
                a.setCheckable(True)
                a.setChecked(key not in s["muted"])
                a.toggled.connect(lambda on, k=key: self._toggle_mute(k, on))
        menu.addSeparator()
        menu.addAction("Send a test alert", self._test_alert)

    def _toggle_type(self, key: str, on: bool) -> None:
        types = set(self.settings()["types"])
        types.add(key) if on else types.discard(key)
        self.update_settings(types=sorted(types))

    def _toggle_mute(self, key: str, on: bool) -> None:
        muted = set(self.settings()["muted"])
        muted.discard(key) if on else muted.add(key)
        self.update_settings(muted=sorted(muted))

    # ---- detection --------------------------------------------------------------
    def _device_updated(self, dev_id: str) -> None:
        dev = self.manager.get(dev_id)
        if dev is None or dev.status != "connected":
            return
        s = self.settings()
        seen_real: set[int] = set()
        for info in dev.channels:
            base = info.get("base", info["channel"])
            if base in seen_real:
                continue  # the second lens of a dual-lens camera shares the same events
            seen_real.add(base)
            st = info.get("state", {})
            current = {"motion": bool(st.get("motion")), **{k: bool(v) for k, v in st.get("ai", {}).items()}}
            fired = []
            for kind, on in current.items():
                key = (dev_id, info["channel"], kind)
                was = self._state.get(key, False)
                self._state[key] = on
                if on and not was:
                    fired.append(kind)
            if not fired or not s["enabled"] or f"{dev_id}:{info['channel']}" in s["muted"]:
                continue
            if not s["when_focused"] and self.app_in_front():
                continue
            wanted = [k for k in fired if k in s["types"] and k != "motion"]
            if not wanted and "motion" in fired and "motion" in s["types"]:
                wanted = ["motion"]
            if not wanted:
                continue
            ck = (dev_id, info["channel"], "any")
            now = time.monotonic()
            if now - self._last.get(ck, -1e9) < s["cooldown"]:
                continue
            self._last[ck] = now
            labels = dict(ALERT_TYPES)
            what = ", ".join(labels.get(k, k).replace(" (any)", "") for k in wanted)
            name = info["name"].replace(" (Wide)", "")
            title = f"{what} – {name}"
            self._alert((dev_id, info["channel"]), title, f"{dev.title} · {time.strftime('%H:%M:%S')}")

    def _alert(self, target, title: str, text: str) -> None:
        s = self.settings()
        if s["style"] == "pip" and target:
            self.pip.show_alert(target, title, s["pip_seconds"])
        else:
            self._notify(title, text, target)

    def _notify(self, title: str, text: str, target) -> None:
        self._last_click = target
        if self.tray.isVisible():
            self.tray.showMessage(title, text, QSystemTrayIcon.MessageIcon.Information, 8000)
        else:
            self.manager.message.emit(f"{title}  ({text})", False)

    def _pip_open(self, dev_id: str, ch: int) -> None:
        self.pip.dismiss()
        self._show_window()
        self.open_camera.emit(dev_id, ch)

    def _message_clicked(self) -> None:
        self._show_window()
        if self._last_click:
            self.open_camera.emit(*self._last_click)

    def _show_window(self) -> None:
        if hasattr(self.window, "restore_from_tray"):
            self.window.restore_from_tray()
            return
        self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def _test_alert(self) -> None:
        for dev_id, dev in self.manager.devices.items():
            if dev.status == "connected" and dev.channels:
                ch = dev.channels[0]
                self._alert((dev_id, ch["channel"]), f"Test alert – {ch['name']}", f"{dev.title} · {ch['name']}")
                return
        self._notify("Test alert", "Alerts are working.", None)
