"""Main window and entry point."""
from __future__ import annotations

import argparse
import logging
import sys

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QMenu,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from reolink_desktop import __version__, autostart, logsafe
from reolink_desktop.bridge import AsyncBridge
from reolink_desktop.config import DeviceConfig, prefs
from reolink_desktop.devices import DeviceManager
from reolink_desktop.media import hide_subprocess_windows
from reolink_desktop.ui import icons, theme
from reolink_desktop.ui.common import tool_button
from reolink_desktop.ui.alerts import Alerts
from reolink_desktop.ui.camsettings import CameraSettingsDialog
from reolink_desktop.ui.dialogs import DeviceDialog, DeviceInfoDialog
from reolink_desktop.ui.events import EventFeed
from reolink_desktop.ui.liveview import LiveView, snapshot_dir
from reolink_desktop.ui.playback import PlaybackView
from reolink_desktop.ui.popout import Popouts
from reolink_desktop.ui.sidebar import Sidebar
from reolink_desktop.ui.update import UpdateController

APP_NAME = "Reolink Desktop"


class MainWindow(QMainWindow):
    def __init__(self, manager: DeviceManager, hidden: bool = False) -> None:
        super().__init__()
        self.manager = manager
        self._quitting = False
        self._paused_live = False
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(QIcon(icons.pixmap("camera", theme.ACCENT, 64, 1)))
        self.resize(1440, 860)
        self.setMinimumSize(980, 600)

        central = QWidget(objectName="central")
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.top = self._build_top_bar()
        root.addWidget(self.top)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        self.sidebar = Sidebar(manager)
        body.addWidget(self.sidebar)
        self.stack = QStackedWidget()
        self.live = LiveView(manager)
        self.playback = PlaybackView(manager)
        self.stack.addWidget(self.live)
        self.events = EventFeed(manager)
        self.stack.addWidget(self.playback)
        self.stack.addWidget(self.events)
        body.addWidget(self.stack, 1)
        root.addLayout(body, 1)
        self.setCentralWidget(central)

        self.sidebar.channel_activated.connect(self._channel_activated)
        self.sidebar.channel_settings.connect(self._channel_settings)
        self.sidebar.add_requested.connect(self.add_device)
        self.sidebar.device_action.connect(self._device_action)
        self.live.selection_changed.connect(self._live_selection)
        self.live.fullscreen_toggled.connect(self.toggle_fullscreen)
        self.live.settings_requested.connect(self._channel_settings)
        self.popouts = Popouts(manager, self)
        self.live.popout_requested.connect(self.popouts.open)
        self.events.open_event.connect(self._open_event)
        self.events.solo_changed.connect(lambda: self.sidebar.set_selected(self.events.solo))
        manager.message.connect(self._message)

        self.alerts = Alerts(manager, self)
        self.alerts.open_camera.connect(self._open_camera)
        self.bell_menu.aboutToShow.connect(lambda: self.alerts.build_menu(self.bell_menu))
        self.updates = UpdateController(self)

        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self._exit_fullscreen)
        QShortcut(QKeySequence(Qt.Key.Key_F11), self, activated=self.toggle_fullscreen)
        self.statusBar().showMessage("Ready")
        QTimer.singleShot(0, self.updates.report_previous_install)

        if not manager.devices and not hidden:
            QTimer.singleShot(300, self.add_device)

    # ---- top bar ---------------------------------------------------------------
    def _build_top_bar(self) -> QWidget:
        bar = QWidget(objectName="topBar")
        bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        bar.setFixedHeight(64)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(24, 0, 16, 0)
        brand = QLabel(APP_NAME, objectName="brand")
        brand.setFixedWidth(250)
        lay.addWidget(brand)
        lay.addStretch(1)
        self.tabs = QButtonGroup(self)
        for i, text in enumerate(("Live View", "Playback", "Events")):
            b = QPushButton(text, objectName="navTab")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setChecked(i == 0)
            self.tabs.addButton(b, i)
            lay.addWidget(b)
        self.tabs.idClicked.connect(self.switch_tab)
        lay.addStretch(1)
        right = QWidget()
        right.setFixedWidth(290)
        rl = QHBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addStretch(1)
        bell = tool_button("bell", "Desktop alerts", size=22)
        bell.setPopupMode(bell.ToolButtonPopupMode.InstantPopup)
        bell.setStyleSheet("QToolButton::menu-indicator { image: none; }")
        self.bell_menu = QMenu(bell)
        bell.setMenu(self.bell_menu)
        rl.addWidget(bell)
        gear = tool_button("gear", "App settings", size=22)
        gear.setPopupMode(gear.ToolButtonPopupMode.InstantPopup)
        gear.setStyleSheet("QToolButton::menu-indicator { image: none; }")
        self.settings_menu = QMenu(gear)
        self.settings_menu.aboutToShow.connect(self._fill_settings_menu)
        gear.setMenu(self.settings_menu)
        rl.addWidget(gear)
        for name, tip, slot in (
            ("plus", "Add device", self.add_device),
            ("image", "Open snapshots folder", self._open_snapshots),
            ("info", "About", self._about),
        ):
            b = tool_button(name, tip, size=22)
            b.clicked.connect(slot)
            rl.addWidget(b)
        lay.addWidget(right)
        return bar

    def _fill_settings_menu(self) -> None:
        from reolink_desktop.ui import avstream

        m = self.settings_menu
        m.clear()
        act = m.addAction("Hardware video decoding (Live View)")
        act.setCheckable(True)
        act.setChecked(avstream.HW["enabled"])
        act.setToolTip("Decode live video on the graphics card. Turn off if video looks broken.")
        act.toggled.connect(self._set_hw_decode)
        info = m.addAction(f"Live decoder: {avstream.hw_status()}")
        info.setEnabled(False)
        hd = m.addAction("HD live video over Baichuan (port 9000)")
        hd.setCheckable(True)
        hd.setChecked(bool(prefs().get("hd_baichuan", True)))
        hd.setToolTip("Get HD video the way the official app does. Turn off to use RTSP.")
        hd.toggled.connect(self._set_hd_baichuan)
        m.addSeparator()
        login = m.addAction("Start at login, hidden in the tray")
        login.setCheckable(True)
        login.setEnabled(autostart.supported())
        login.setChecked(autostart.supported() and autostart.is_enabled())
        login.setToolTip("Start in the background when you sign in, so alerts work without opening the app.")
        login.toggled.connect(self._set_autostart)
        tray_ok = QSystemTrayIcon.isSystemTrayAvailable()
        for key, label, tip in (
            ("minimize_to_tray", "Minimize to system tray", "Minimizing hides the window; the app keeps running in the tray."),
            ("close_to_tray", "Close to system tray", "The close button hides the window; quit from the tray icon menu."),
        ):
            a = m.addAction(label)
            a.setCheckable(True)
            a.setChecked(self._tray_pref(key))
            a.setEnabled(tray_ok)
            a.setToolTip(tip if tray_ok else "No system tray available on this desktop")
            a.toggled.connect(lambda on, k=key: prefs().set(k, on))
        m.addSeparator()
        upd = m.addAction("Check for updates automatically")
        upd.setCheckable(True)
        upd.setChecked(self.updates.auto_enabled())
        upd.setToolTip("Look for a new version at start-up and twice a day.")
        upd.toggled.connect(self.updates.set_auto)
        m.addAction("Check for updates now…", self.updates.check_now)
        m.addSeparator()
        m.addAction("Quit Reolink Desktop", self.quit_app)

    def _set_hw_decode(self, on: bool) -> None:
        from reolink_desktop.ui import avstream

        prefs().set("hw_decode", on)
        avstream.HW.update(enabled=on, active=None)
        avstream.HW["failed"].clear()
        self.live.restart_streams()
        self.popouts.restart_streams()

    def _set_autostart(self, on: bool) -> None:
        try:
            autostart.set_enabled(on)
        except OSError as exc:
            self._message(f"Could not change start at login: {exc.strerror or exc}", True)

    def _set_hd_baichuan(self, on: bool) -> None:
        prefs().set("hd_baichuan", on)
        self.live.restart_streams()
        self.popouts.restart_streams()

    def switch_tab(self, index: int) -> None:
        self.tabs.button(index).setChecked(True)
        self.stack.setCurrentIndex(index)
        if index == 1:
            self.live.stop_all()
            slot = self.live.selected_tile().slot
            if slot and self.playback.slot is None:
                self.playback.set_channel(*slot)
                self.sidebar.set_selected(slot)
        elif index == 2:
            self.live.stop_all()
            self.playback.stop(keep_current=True)
            self.sidebar.set_selected(self.events.solo)
        else:
            self.playback.stop(keep_current=True)
            self.live.resume()
            self.sidebar.set_selected(self.live.selected_tile().slot)

    # ---- sidebar actions -----------------------------------------------------------
    def _channel_activated(self, dev_id: str, ch: int) -> None:
        if self.stack.currentIndex() == 0:
            self.live.show_channel(dev_id, ch)
        elif self.stack.currentIndex() == 2:
            self.events.toggle_solo(dev_id, ch)
        elif self.playback.sync_enabled() and self.playback.slot is not None:
            self.playback.add_sync(dev_id, ch)
        else:
            self.playback.set_channel(dev_id, ch)

    def _channel_settings(self, dev_id: str, ch: int) -> None:
        CameraSettingsDialog(self.manager, dev_id, ch, self).exec()

    def _open_camera(self, dev_id: str, ch: int) -> None:
        self.switch_tab(0)
        self.live.show_channel(dev_id, ch)
        if (dev_id, ch) in self.live.slots:
            idx = self.live.slots.index((dev_id, ch))
            self.live.page = idx // self.live.layout_n
            self.live._apply_page()
            self.live.select_tile(idx % self.live.layout_n)
        if self.live.layout_n != 1:
            self.live._tile_double_clicked(self.live.selected_index)

    def _open_event(self, dev_id: str, ch: int, when) -> None:
        self.playback.open_at(dev_id, ch, when)
        self.switch_tab(1)
        self.sidebar.set_selected((dev_id, ch))

    def _live_selection(self, slot) -> None:
        if self.stack.currentIndex() == 0:
            self.sidebar.set_selected(slot)

    def add_device(self) -> None:
        dlg = DeviceDialog(self, manager=self.manager)
        if dlg.exec():
            cfg: DeviceConfig = dlg.config()
            self.manager.add(cfg)

    def _device_action(self, action: str, dev_id: str) -> None:
        dev = self.manager.get(dev_id)
        if dev is None:
            return
        if action == "reconnect":
            self.manager.disconnect_device(dev_id)
            self.manager.connect_device(dev_id)
        elif action == "info":
            DeviceInfoDialog(self.manager, dev, self).exec()
        elif action == "edit":
            dlg = DeviceDialog(self, dev.cfg)
            if dlg.exec():
                self.manager.update_config(dlg.config())
        elif action == "remove":
            if QMessageBox.question(self, "Remove device", f"Remove {dev.title} from this app?") == QMessageBox.StandardButton.Yes:
                self.manager.remove(dev_id)

    # ---- misc ------------------------------------------------------------------------
    def _message(self, text: str, error: bool) -> None:
        self.statusBar().setStyleSheet(f"color:{theme.DANGER if error else theme.MUTED};")
        self.statusBar().showMessage(text, 8000)

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self._exit_fullscreen()
        else:
            self.top.hide()
            self.sidebar.hide()
            self.statusBar().hide()
            self.showFullScreen()

    def _exit_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
            self.top.show()
            self.sidebar.show()
            self.statusBar().show()

    def _open_snapshots(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(str(snapshot_dir())))

    def _about(self) -> None:
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<b>{APP_NAME}</b> {__version__}<br>An unofficial desktop client for Reolink cameras and NVRs, "
            "built on <a href='https://github.com/starkillerOG/reolink_aio'>reolink_aio</a> and Qt (PySide6).<br><br>"
            "Not affiliated with Reolink.",
        )

    # ---- system tray -------------------------------------------------------------------
    def _tray_pref(self, key: str) -> bool:
        return bool(prefs().get(key, True))

    def _tray_usable(self) -> bool:
        return QSystemTrayIcon.isSystemTrayAvailable() and self.alerts.tray.isVisible()

    def start_hidden(self) -> None:
        """Start in the tray without showing the window. Without a tray, open normally so the app can be reached."""
        if self._tray_usable():
            self.live.stop_all()
            self._paused_live = True
        else:
            self.show()

    def hide_to_tray(self, explain: bool = False) -> None:
        """Hide the window but keep devices connected so alerts keep working."""
        if self.isFullScreen():
            self._exit_fullscreen()
        self.hide()
        # Live video is not needed while hidden; keep it running only if a clip is being recorded.
        if self.stack.currentIndex() == 0 and not any(t.rec_path for t in self.live.tiles):
            self.live.stop_all()
            self._paused_live = True
        if explain and not prefs().get("tray_hint_shown", False):
            prefs().set("tray_hint_shown", True)
            self.alerts.tray.showMessage(
                APP_NAME,
                "Still running in the system tray, and alerts stay on. Right-click the tray icon and choose Quit to exit.",
                QSystemTrayIcon.MessageIcon.Information,
                6000,
            )

    def restore_from_tray(self) -> None:
        state = self.windowState() & ~Qt.WindowState.WindowMinimized
        self.setWindowState(state | Qt.WindowState.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()
        if self._paused_live:
            self._paused_live = False
            if self.stack.currentIndex() == 0:
                self.live.resume()
        self.updates.show_pending()

    def quit_app(self) -> None:
        self._quitting = True
        self.close()

    def changeEvent(self, e) -> None:  # noqa: N802
        super().changeEvent(e)
        if (
            e.type() == QEvent.Type.WindowStateChange
            and self.isMinimized()
            and self.isVisible()
            and self._tray_pref("minimize_to_tray")
            and self._tray_usable()
        ):
            QTimer.singleShot(0, self.hide_to_tray)

    def closeEvent(self, e) -> None:  # noqa: N802
        if not self._quitting and self._tray_pref("close_to_tray") and self._tray_usable():
            e.ignore()
            self.hide_to_tray(explain=True)
            return
        self.alerts.tray.hide()
        self.alerts.pip.dismiss()
        self.popouts.close_all()
        self.live.stop_all()
        self.playback.stop()
        self.manager.shutdown()
        super().closeEvent(e)
        QApplication.quit()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reolink-desktop", description="Desktop client for Reolink cameras and NVRs")
    parser.add_argument("--demo", action="store_true", help="add a simulated NVR so you can try the app without hardware")
    parser.add_argument("--debug", action="store_true", help="verbose logging")
    parser.add_argument(autostart.HIDDEN_FLAG, action="store_true", help="start in the system tray without opening the window")
    args = parser.parse_args(argv)
    logsafe.install(logging.DEBUG if args.debug else logging.INFO, "%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.debug:
        logging.getLogger("reolink_aio").setLevel(logging.WARNING)

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("ReolinkDesktop")
    # The window can hide to the tray, and the alert pop-up is its own window,
    # so quit only when the main window really closes (see MainWindow.closeEvent).
    app.setQuitOnLastWindowClosed(False)

    # Only one copy per user: a second launch brings the running window forward and exits.
    from reolink_desktop.single import SingleInstance

    instance = SingleInstance()
    if not instance.acquire(show_other=not args.hidden):
        return 0
    from reolink_desktop.ui import avstream

    avstream.HW["enabled"] = bool(prefs().get("hw_decode", True))
    theme.apply(app)

    autostart.repair()
    hidden = args.hidden
    if hidden:
        opened: list[bool] = []  # the user started the app by hand while this copy was waiting
        instance.on_activate = lambda: opened.append(True)
        autostart.wait_for_tray(lambda: bool(opened))
        hidden = not opened

    hide_subprocess_windows()
    bridge = AsyncBridge()
    manager = DeviceManager(bridge)
    if args.demo and not any(d.cfg.demo for d in manager.devices.values()):
        manager.add(DeviceConfig(host="demo", name="Demo NVR", demo=True))
    win = MainWindow(manager, hidden)
    instance.on_activate = win.restore_from_tray
    if hidden:
        win.start_hidden()
    else:
        win.show()
    manager.connect_all()
    code = app.exec()
    bridge.stop()
    instance.release()
    return code
