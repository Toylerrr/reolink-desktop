"""Add/edit device dialog and device info dialog."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from reolink_desktop.config import DeviceConfig
from reolink_desktop.devices import Device
from reolink_desktop.ui import theme


class DeviceDialog(QDialog):
    def __init__(self, parent=None, cfg: Optional[DeviceConfig] = None) -> None:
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
    def __init__(self, dev: Device, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"{dev.title} – device info")
        self.resize(640, 460)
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
        lay.addLayout(form)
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
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        lay.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
