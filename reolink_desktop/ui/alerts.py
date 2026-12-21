"""Desktop notifications for motion / person / vehicle / animal events."""
from __future__ import annotations

import time

from PySide6.QtCore import QObject, QRect, QSize, Qt, QTimer, Signal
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
    ("smart_crossline", "Line crossing"),
    ("smart_intrusion", "Zone intrusion"),
    ("smart_loitering", "Loitering"),
    ("smart_legacy", "Item left behind"),
    ("smart_loss", "Item taken"),
    ("motion", "Motion (any)"),
]
SMART_ALERTS = [key for key, _ in ALERT_TYPES if key.startswith("smart_")]
DEFAULTS = {"enabled": True, "types": ["people", "vehicle", "dog_cat", "visitor", "package", *SMART_ALERTS], "cooldown": 60, "muted": [],
            "style": "pip", "pip_seconds": 30, "when_focused": False}
REVEAL_MAX_WAIT_MS = 4000
PIP_DEFAULT_SIZE = (420, 270)
PIP_MIN_SIZE = (260, 170)
PIP_GRIP = 6  # width of the draggable border around the pop-up, in pixels
STYLES = [("pip", "Live video pop-up"), ("notification", "Windows notification")]


class AlertPip(QWidget):
    """Small always-on-top live view of the camera that raised an alert (bottom-right of the screen).

    Drag any edge or corner to resize it; the size is remembered for the next alert.
    """

    open_requested = Signal(str, int)

    def __init__(self, manager: DeviceManager) -> None:
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setObjectName("pip")
        self.setStyleSheet(f"#pip {{ background:{theme.BG}; border:1px solid {theme.ACCENT}; border-radius:8px; }}")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setMinimumSize(*PIP_MIN_SIZE)
        self.resize(self._saved_size())
        self.setMouseTracking(True)  # so the cursor changes over the resize border
        self._drag: tuple | None = None  # (edges, global press point, start geometry) for manual resizing
        self._save_timer = QTimer(self, singleShot=True, interval=400)
        self._save_timer.timeout.connect(self._save_size)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(PIP_GRIP, PIP_GRIP, PIP_GRIP, PIP_GRIP)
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
        # Children would otherwise inherit the resize cursor set on the pop-up's border.
        for w in (self.title, self.time, self.tile):
            w.setCursor(Qt.CursorShape.ArrowCursor)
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
        self.resize(self._saved_size().boundedTo(QSize(screen.width() - 32, screen.height() - 32)))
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

    # ---- resizing -----------------------------------------------------------
    @staticmethod
    def _saved_size() -> QSize:
        w, h = prefs().get("alerts", {}).get("pip_size") or PIP_DEFAULT_SIZE
        return QSize(max(int(w), PIP_MIN_SIZE[0]), max(int(h), PIP_MIN_SIZE[1]))

    def _save_size(self) -> None:
        alerts = dict(prefs().get("alerts", {}))
        alerts["pip_size"] = [self.width(), self.height()]
        prefs().set("alerts", alerts)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        if self.isVisible():  # only resizes by the user; the pop-up is hidden while it is sized for an alert
            self._save_timer.start()
            self._timer.start(self._seconds * 1000)  # don't close the pop-up while the user is resizing it

    def _edges_at(self, pos) -> Qt.Edge:
        edges = Qt.Edge(0)
        if pos.x() < PIP_GRIP:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - PIP_GRIP:
            edges |= Qt.Edge.RightEdge
        if pos.y() < PIP_GRIP:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= self.height() - PIP_GRIP:
            edges |= Qt.Edge.BottomEdge
        return edges

    @staticmethod
    def _cursor_for(edges: Qt.Edge) -> Qt.CursorShape:
        horiz = edges & (Qt.Edge.LeftEdge | Qt.Edge.RightEdge)
        vert = edges & (Qt.Edge.TopEdge | Qt.Edge.BottomEdge)
        if horiz and vert:
            main_diag = edges in (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.Edge.RightEdge | Qt.Edge.BottomEdge)
            return Qt.CursorShape.SizeFDiagCursor if main_diag else Qt.CursorShape.SizeBDiagCursor
        if horiz:
            return Qt.CursorShape.SizeHorCursor
        if vert:
            return Qt.CursorShape.SizeVerCursor
        return Qt.CursorShape.ArrowCursor

    def mousePressEvent(self, e) -> None:  # noqa: N802
        edges = self._edges_at(e.position().toPoint())
        if e.button() != Qt.MouseButton.LeftButton or edges == Qt.Edge(0):
            return super().mousePressEvent(e)
        handle = self.windowHandle()
        if handle is None or not handle.startSystemResize(edges):
            self._drag = (edges, e.globalPosition().toPoint(), QRect(self.geometry()))
        e.accept()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._drag is None:
            self.setCursor(self._cursor_for(self._edges_at(e.position().toPoint())))
            return super().mouseMoveEvent(e)
        edges, start, geo = self._drag
        d = e.globalPosition().toPoint() - start
        g = QRect(geo)
        min_w, min_h = self.minimumWidth(), self.minimumHeight()
        if edges & Qt.Edge.LeftEdge:
            g.setLeft(min(geo.left() + d.x(), geo.right() - min_w + 1))
        if edges & Qt.Edge.RightEdge:
            g.setRight(max(geo.right() + d.x(), geo.left() + min_w - 1))
        if edges & Qt.Edge.TopEdge:
            g.setTop(min(geo.top() + d.y(), geo.bottom() - min_h + 1))
        if edges & Qt.Edge.BottomEdge:
            g.setBottom(max(geo.bottom() + d.y(), geo.top() + min_h - 1))
        self.setGeometry(g)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        self._drag = None
        super().mouseReleaseEvent(e)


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
        manager.offline_notice.connect(self._offline_notice)
        self.pip = AlertPip(manager)
        self.pip.open_requested.connect(self._pip_open)

    # ---- settings -----------------------------------------------------------
    def settings(self) -> dict:
        s = {**DEFAULTS, **prefs().get("alerts", {})}
        if s.get("style") not in dict(STYLES):
            s["style"] = "pip"
        if not s.get("smart_added"):  # settings saved before smart alerts existed
            s["types"] = [*s["types"], *(k for k in SMART_ALERTS if k not in s["types"])]
        return s

    def app_in_front(self) -> bool:
        w = self.window
        return w.isVisible() and not w.isMinimized() and w.isActiveWindow()

    def update_settings(self, **changes) -> None:
        s = self.settings()
        s.update(changes, smart_added=True)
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
            # forget what was going on, so that something seen right after reconnecting raises an alert
            for key in [k for k in self._state if k[0] == dev_id]:
                del self._state[key]
            return
        s = self.settings()
        seen_real: set[int] = set()
        for info in dev.channels:
            base = info.get("base", info["channel"])
            if base in seen_real and not info.get("own_events"):
                continue  # the second lens of a dual-lens camera shares the same events
            seen_real.add(base)
            st = info.get("state", {})
            current = {"motion": bool(st.get("motion")), **{k: bool(v) for k, v in st.get("ai", {}).items()}}
            zones = {f"smart_{k}": z for k, z in st.get("smart", {}).items()}  # "smart_crossline:0" and so on
            current.update({k: bool(z["on"]) for k, z in zones.items()})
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
            wanted = [k for k in fired if k.partition(":")[0] in s["types"] and k != "motion"]
            if not wanted and "motion" in fired and "motion" in s["types"]:
                wanted = ["motion"]
            if not wanted:
                continue
            ck = (dev_id, base, "any")  # both lenses often see the same thing, so they share the limit
            now = time.monotonic()
            if now - self._last.get(ck, -1e9) < s["cooldown"]:
                continue
            self._last[ck] = now
            labels = dict(ALERT_TYPES)
            what = ", ".join(self._describe(k, zones, labels) for k in wanted)
            name = info["name"] if info.get("own_events") else info["name"].replace(" (Wide)", "")
            title = f"{what} – {name}"
            self._alert((dev_id, info["channel"]), title, f"{dev.title} · {time.strftime('%H:%M:%S')}")

    def _offline_notice(self, dev_id: str, offline: bool) -> None:
        dev = self.manager.get(dev_id)
        if dev is None or not self.settings()["enabled"]:
            return
        if not offline:
            self.app_notice(f"{dev.title} is back online", "Alerts for its cameras work again.")
        elif dev.status == "error":
            self.app_notice(f"{dev.title} is offline", f"There are no alerts from its cameras until this is fixed: {dev.error}")
        else:
            self.app_notice(f"{dev.title} is offline", "There are no alerts from its cameras. The app keeps trying to reconnect.")

    @staticmethod
    def _describe(kind: str, zones: dict, labels: dict) -> str:
        text = labels.get(kind.partition(":")[0], kind).replace(" (any)", "")
        zone = zones.get(kind, {}).get("name")
        return f"{text} ({zone})" if zone else text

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

    def app_notice(self, title: str, text: str) -> None:
        """A notice about the app itself; clicking it just opens the window."""
        self._notify(title, text, None)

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
