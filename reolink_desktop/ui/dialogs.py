"""Add/edit device dialog and device info dialog."""
from __future__ import annotations

from concurrent.futures import Future
from typing import Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from reolink_desktop import discovery
from reolink_desktop.config import DeviceConfig
from reolink_desktop.devices import Device, DeviceManager
from reolink_desktop.ui import theme


class DeviceDialog(QDialog):
    def __init__(self, parent=None, cfg: Optional[DeviceConfig] = None, manager: Optional[DeviceManager] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit device" if cfg else "Add device")
        self.setMinimumWidth(420)
        self._cfg = cfg
        self.demo_requested = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(14)
        title = QLabel(self.windowTitle())
        title.setStyleSheet("font-size:14pt; font-weight:600;")
        lay.addWidget(title)
        hint = QLabel("Enter the IP address or hostname of a Reolink camera, NVR or Home Hub on your network.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color:{theme.MUTED};")
        lay.addWidget(hint)
        self.manager = manager
        self._scan: Optional[Future] = None
        if manager is not None:
            self._build_finder(lay)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setSpacing(10)
        self.ed_name = QLineEdit(placeholderText="Optional, e.g. Home NVR")
        self.ed_host = QLineEdit(placeholderText="192.168.1.50")
        self.sp_port = QSpinBox()
        self.sp_port.setRange(0, 65535)
        self.sp_port.setSpecialValueText("Auto")
        self.ed_user = QLineEdit("admin")
        self.ed_pass = QLineEdit(echoMode=QLineEdit.EchoMode.Password)
        self.cmb_proto = QComboBox()
        self.cmb_proto.addItem("Auto", None)
        self.cmb_proto.addItem("HTTP", False)
        self.cmb_proto.addItem("HTTPS", True)
        form.addRow("Name", self.ed_name)
        form.addRow("Host / IP", self.ed_host)
        form.addRow("Username", self.ed_user)
        form.addRow("Password", self.ed_pass)
        form.addRow("Protocol", self.cmb_proto)
        form.addRow("Port", self.sp_port)
        lay.addLayout(form)

        self.lbl_err = QLabel()
        self.lbl_err.setStyleSheet(f"color:{theme.DANGER};")
        lay.addWidget(self.lbl_err)

        buttons = QHBoxLayout()
        if cfg is None:
            demo = QPushButton("Add demo device")
            demo.setToolTip("Adds a simulated NVR so you can try the app without a camera")
            demo.clicked.connect(self._demo)
            buttons.addWidget(demo)
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Save" if cfg else "Add", objectName="primary")
        ok.setDefault(True)
        ok.clicked.connect(self._accept)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        lay.addLayout(buttons)

        if cfg:
            self.ed_name.setText(cfg.name)
            self.ed_host.setText(cfg.host)
            self.sp_port.setValue(cfg.port or 0)
            self.ed_user.setText(cfg.username)
            self.ed_pass.setText(cfg.password)
            self.cmb_proto.setCurrentIndex({None: 0, False: 1, True: 2}[cfg.use_https])

    # ---- network scan ----------------------------------------------------------
    def _build_finder(self, lay: QVBoxLayout) -> None:
        line = QHBoxLayout()
        self.btn_scan = QPushButton("Find devices on my network")
        self.btn_scan.setAutoDefault(False)
        self.btn_scan.clicked.connect(self._start_scan)
        line.addWidget(self.btn_scan)
        self.lbl_scan = QLabel()
        self.lbl_scan.setWordWrap(True)
        self.lbl_scan.setStyleSheet(f"color:{theme.MUTED};")
        line.addWidget(self.lbl_scan, 1)
        lay.addLayout(line)
        self.lst_found = QListWidget()
        self.lst_found.setFixedHeight(130)
        self.lst_found.itemClicked.connect(self._pick)
        self.lst_found.itemActivated.connect(self._pick)
        self.lst_found.hide()
        lay.addWidget(self.lst_found)

    def _start_scan(self) -> None:
        networks = discovery.local_networks()
        self.lst_found.hide()
        if not networks:
            self.lbl_scan.setText("This computer isn't connected to a home network.")
            return
        self.btn_scan.setEnabled(False)
        self.lbl_scan.setText(f"Looking in {', '.join(str(n) for n in networks)}…")
        self._scan = self.manager.bridge.submit(discovery.scan(networks), self._scanned, self._scan_failed)

    def _scan_failed(self, exc: BaseException) -> None:
        self.btn_scan.setEnabled(True)
        self.lbl_scan.setText(f"The search failed: {exc}")

    def _scanned(self, found: list[dict]) -> None:
        self.btn_scan.setEnabled(True)
        if not found:
            self.lbl_scan.setText("No Reolink devices found. If yours is on another network, enter its address below.")
            return
        self.lbl_scan.setText(f"Found {len(found)}. Pick one, then enter its password.")
        known = {d.cfg.host.lower() for d in self.manager.devices.values()}
        self.lst_found.clear()
        for dev in found:
            added = dev["host"] in known or dev["name"].lower() in known
            text = dev["host"] + (f"  ·  {dev['name']}" if dev["name"] else "") + ("  (already added)" if added else "")
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, dev["host"])
            if added:
                item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.lst_found.addItem(item)
        self.lst_found.show()
        self.adjustSize()

    def _pick(self, item: QListWidgetItem) -> None:
        self.ed_host.setText(item.data(Qt.ItemDataRole.UserRole))
        self.ed_pass.setFocus()

    def done(self, result: int) -> None:
        if self._scan is not None:
            self._scan.cancel()
        super().done(result)

    def _demo(self) -> None:
        self.demo_requested = True
        self.accept()

    def _accept(self) -> None:
        if not self.ed_host.text().strip():
            self.lbl_err.setText("Host / IP is required.")
            return
        if not self.ed_pass.text():
            self.lbl_err.setText("Password is required.")
            return
        self.accept()

    def config(self) -> DeviceConfig:
        if self.demo_requested:
            return DeviceConfig(host="demo", name="Demo NVR", demo=True)
        kwargs = dict(
            host=self.ed_host.text().strip(),
            username=self.ed_user.text().strip() or "admin",
            password=self.ed_pass.text(),
            port=self.sp_port.value() or None,
            use_https=self.cmb_proto.currentData(),
            name=self.ed_name.text().strip(),
        )
        if self._cfg:
            kwargs["id"] = self._cfg.id
            kwargs["demo"] = self._cfg.demo
        return DeviceConfig(**kwargs)


class DeviceInfoDialog(QDialog):
    def __init__(self, manager: DeviceManager, dev: Device, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.dev = dev
        self._installing = False
        self._progress_channel: Optional[int] = None
        self.setWindowTitle(f"{dev.title} – device info")
        self.resize(680, 560)
        s = dev.summary
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        form = QFormLayout()
        rows = [
            ("Name", s.get("name")),
            ("Address", dev.cfg.host),
            ("Model", s.get("model")),
            ("Type", "NVR / Hub" if s.get("is_nvr") else "Camera"),
            ("Hardware", s.get("hardware")),
            ("Firmware", s.get("firmware")),
            ("Serial", s.get("serial")),
            ("MAC", s.get("mac")),
            ("Channels", s.get("num_channels")),
            ("RTSP port", s.get("rtsp_port")),
            ("Status", dev.status + (f" ({dev.error})" if dev.error else "")),
        ]
        for k, v in rows:
            lbl = QLabel(str(v) if v not in (None, "") else "—")
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            form.addRow(f"{k}:", lbl)
        self.lbl_disks = QLabel("—")
        form.addRow("Storage:", self.lbl_disks)
        lay.addLayout(form)

        actions = QHBoxLayout()
        self.btn_firmware = QPushButton("Check for firmware updates")
        self.btn_firmware.clicked.connect(self._check_firmware)
        self.btn_reboot = QPushButton("Restart device…")
        self.btn_reboot.clicked.connect(self._reboot)
        self.btn_firmware.setEnabled(dev.status == "connected")
        self.btn_reboot.setEnabled(False)
        actions.addWidget(self.btn_firmware)
        actions.addWidget(self.btn_reboot)
        actions.addStretch(1)
        lay.addLayout(actions)
        self.lbl_firmware = QLabel()
        self.lbl_firmware.setWordWrap(True)
        self.lbl_firmware.setStyleSheet(f"color:{theme.MUTED};")
        self.lbl_firmware.hide()
        lay.addWidget(self.lbl_firmware)
        self.updates = QVBoxLayout()
        lay.addLayout(self.updates)
        self._progress_timer = QTimer(self, interval=2000)
        self._progress_timer.timeout.connect(self._poll_progress)
        if dev.status == "connected":
            manager.run(dev.cfg.id, lambda s: s.health(), on_done=self._show_health)
        chans = dev.channels
        if chans:
            table = QTableWidget(len(chans), 5)
            table.setHorizontalHeaderLabels(["Ch", "Name", "Model", "Firmware", "Online"])
            table.verticalHeader().setVisible(False)
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setStyleSheet(f"QTableWidget {{ background:{theme.PANEL}; gridline-color:{theme.HOVER}; border:none; }}"
                                f"QHeaderView::section {{ background:{theme.PANEL_2}; border:none; padding:4px; }}")
            for r, c in enumerate(chans):
                for col, val in enumerate([c.get("base", c["channel"]) + 1, c["name"], c.get("model"), c.get("firmware"), "Yes" if c.get("online", True) else "No"]):
                    table.setItem(r, col, QTableWidgetItem(str(val or "—")))
            lay.addWidget(table, 1)
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.accept)
        lay.addWidget(self.btn_close, alignment=Qt.AlignmentFlag.AlignRight)

    # ---- health ----------------------------------------------------------------
    def _show_health(self, health: dict) -> None:
        self.btn_reboot.setEnabled(health["can_reboot"])
        lines = []
        for i, d in enumerate(health["disks"], 1):
            size = f", {d['capacity_mb'] / 1024 / 1024:.1f} TB" if d["capacity_mb"] >= 1024 * 1024 else f", {d['capacity_mb'] / 1024:.0f} GB"
            state = f"{d['used']:.0f}% full" if d["ok"] else "not available, check or format it"
            lines.append(f"{d['type']} {i}{size if d['capacity_mb'] else ''}: {state}")
        self.lbl_disks.setText("\n".join(lines) or "No disk or SD card reported")
        if any(not d["ok"] for d in health["disks"]):
            self.lbl_disks.setStyleSheet(f"color:{theme.DANGER};")

    def _reboot(self) -> None:
        text = f"Restart {self.dev.title}? Live view, recording and alerts stop for a minute or two. The app reconnects by itself."
        if QMessageBox.question(self, "Restart device", text) != QMessageBox.StandardButton.Yes:
            return
        dev_id, manager = self.dev.cfg.id, self.manager
        manager.run(dev_id, lambda s: s.reboot(), on_done=lambda _: manager.reconnect_after_restart(dev_id), label="Device is restarting")
        self.accept()

    # ---- firmware ----------------------------------------------------------------
    def _say(self, text: str, error: bool = False) -> None:
        self.lbl_firmware.setStyleSheet(f"color:{theme.DANGER if error else theme.MUTED};")
        self.lbl_firmware.setText(text)
        self.lbl_firmware.show()

    def _check_firmware(self) -> None:
        self._clear_updates()
        self.btn_firmware.setEnabled(False)
        self._say("Checking reolink.com…")

        def done(found: list[dict]) -> None:
            self.btn_firmware.setEnabled(True)
            self._say(f"{len(found)} update{'s' if len(found) != 1 else ''} available" if found else "No newer firmware found.")
            for item in found:
                self._add_update(item)

        def fail(exc: BaseException) -> None:
            self.btn_firmware.setEnabled(True)
            self._say(f"Could not check for updates: {exc}", True)

        self.manager.run(self.dev.cfg.id, lambda s: s.check_firmware(), on_done=done, on_error=fail)

    def _clear_updates(self) -> None:
        while self.updates.count():
            w = self.updates.takeAt(0).widget()
            if w:
                w.deleteLater()

    def _add_update(self, item: dict) -> None:
        box = QWidget()
        line = QHBoxLayout(box)
        line.setContentsMargins(0, 0, 0, 0)
        text = QLabel(f"{item['name']}: {item['version']} (now {item['current'] or 'unknown'})")
        text.setTextFormat(Qt.TextFormat.PlainText)
        line.addWidget(text, 1)
        if item["can_install"]:
            b = QPushButton("Install…")
            b.clicked.connect(lambda: self._install(item))
            line.addWidget(b)
        else:
            line.addWidget(QLabel("Install it from the Reolink app"))
        self.updates.addWidget(box)

    def _install(self, item: dict) -> None:
        box = QMessageBox(QMessageBox.Icon.Warning, "Install firmware", f"Install {item['version']} on {item['name']}?", parent=self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setInformativeText("This takes several minutes and restarts the device. Don't turn off its power or close this app until it has finished.")
        if item["notes"]:
            box.setDetailedText(str(item["notes"]))
        install = box.addButton("Install", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
        box.exec()
        if box.clickedButton() is not install:
            return
        dev_id, ch, manager = self.dev.cfg.id, item["channel"], self.manager

        def finish() -> None:
            self._installing = False
            self._progress_timer.stop()
            self.btn_close.setEnabled(True)

        def done(_) -> None:
            finish()
            self._say(f"{item['name']} is now on the new firmware.")
            manager.disconnect_device(dev_id)
            manager.connect_device(dev_id)

        def fail(exc: BaseException) -> None:
            finish()
            self.btn_firmware.setEnabled(True)
            self._say(f"The update did not finish: {exc}", True)

        if manager.run(dev_id, lambda s: s.install_firmware(ch), on_done=done, on_error=fail):
            self._installing = True
            self._progress_channel = ch
            self._clear_updates()
            for b in (self.btn_firmware, self.btn_reboot, self.btn_close):
                b.setEnabled(False)
            self._say(f"Updating {item['name']}…")
            self._progress_timer.start()

    def _poll_progress(self) -> None:
        def show(percent: int) -> None:
            if self._installing:
                self._say(f"Updating… {percent}%. Keep the device powered on.")

        ch = self._progress_channel
        self.manager.run(self.dev.cfg.id, lambda s: s.firmware_progress(ch), on_done=show)

    def reject(self) -> None:
        if not self._installing:  # Esc and the window's close button
            super().reject()
