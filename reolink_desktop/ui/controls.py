"""Right-hand drawer with PTZ, lights, siren and recording controls for one channel."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import icons, theme
from reolink_desktop.ui.common import Dot, ToggleSwitch, hline, row, section_label, tool_button

PAD = [
    ("LeftUp", "↖"), ("Up", "▲"), ("RightUp", "↗"),
    ("Left", "◀"), (None, ""), ("Right", "▶"),
    ("LeftDown", "↙"), ("Down", "▼"), ("RightDown", "↘"),
]


class ControlPanel(QWidget):
    closed = Signal()

    def __init__(self, manager: DeviceManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setFixedWidth(300)
        self.manager = manager
        self.slot: Optional[tuple[str, int]] = None
        self._sig: tuple = ()
        self._toggles: dict[str, ToggleSwitch] = {}
        self._ai_dots: dict[str, Dot] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        head.setContentsMargins(16, 12, 8, 4)
        self.lbl_title = QLabel("Controls", objectName="panelTitle")
        head.addWidget(self.lbl_title, 1)
        btn_close = tool_button("x", "Close")
        btn_close.clicked.connect(lambda: (self.hide(), self.closed.emit()))
        head.addWidget(btn_close)
        outer.addLayout(head)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        outer.addWidget(self.scroll, 1)
        self.body: Optional[QWidget] = None
        self._build_empty("Select a camera tile to see its controls.")

    # ---- public --------------------------------------------------------------
    def set_channel(self, slot: Optional[tuple[str, int]]) -> None:
        self.slot = slot
        self._sig = ()
        self.refresh()

    def refresh(self) -> None:
        if not self.isVisible():
            return
        info = self._info()
        if info is None:
            self._sig = ()
            self.lbl_title.setText("Controls")
            self._build_empty("Select a camera tile to see its controls." if self.slot is None else "Camera is not connected.")
            return
        sig = (self.slot, tuple(sorted(k for k, v in info["caps"].items() if v)), tuple(info["presets"]), tuple(info["ai_types"]))
        if sig != self._sig:
            self._sig = sig
            self._build(info)
        self._update_values(info)

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self._sig = ()
        self.refresh()

    # ---- helpers ---------------------------------------------------------------
    def _info(self) -> Optional[dict]:
        if self.slot is None:
            return None
        dev = self.manager.get(self.slot[0])
        if dev is None or dev.status != "connected":
            return None
        return dev.channel(self.slot[1])

    def _run(self, make, label: str = "", refresh: bool = True) -> None:
        if self.slot:
            dev_id, ch = self.slot
            self.manager.run(dev_id, lambda s: make(s, ch), label=label, refresh=refresh)

    def _new_body(self) -> QVBoxLayout:
        self.body = QWidget()
        lay = QVBoxLayout(self.body)
        lay.setContentsMargins(16, 8, 16, 16)
        lay.setSpacing(8)
        self.scroll.setWidget(self.body)
        self._toggles.clear()
        self._ai_dots.clear()
        self.sld_bright: Optional[QSlider] = None
        self.sld_speed: Optional[QSlider] = None
        self.lbl_info: Optional[QLabel] = None
        return lay

    def _build_empty(self, text: str) -> None:
        lay = self._new_body()
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setStyleSheet(f"color:{theme.MUTED};")
        lay.addWidget(lbl)
        lay.addStretch(1)

    def _toggle(self, lay: QVBoxLayout, key: str, label: str, setter) -> None:
        sw = ToggleSwitch()
        sw.clicked.connect(lambda on: self._run(lambda s, ch: setter(s, ch, on), f"{label}: {'on' if on else 'off'}"))
        self._toggles[key] = sw
        lay.addWidget(row(label, sw))

    def _build(self, info: dict) -> None:
        caps = info["caps"]
        lay = self._new_body()
        self.lbl_title.setText(info["name"])

        # ---- PTZ
        if caps.get("pan_tilt") or caps.get("zoom_basic") or caps.get("ptz"):
            lay.addWidget(section_label("PTZ"))
            grid = QGridLayout()
            grid.setSpacing(6)
            for i, (cmd, glyph) in enumerate(PAD):
                if cmd is None:
                    continue
                b = QPushButton(glyph, objectName="ptz")
                b.setEnabled(bool(caps.get("pan_tilt") or caps.get("ptz")))
                b.pressed.connect(lambda c=cmd: self._ptz(c))
                b.released.connect(lambda: self._ptz("Stop"))
                grid.addWidget(b, i // 3, i % 3, alignment=Qt.AlignmentFlag.AlignCenter)
            box = QWidget()
            box.setLayout(grid)
            lay.addWidget(box, alignment=Qt.AlignmentFlag.AlignHCenter)
            zoom = QHBoxLayout()
            for name, cmd, tip in (("zoom-out", "ZoomDec", "Zoom out"), ("zoom-in", "ZoomInc", "Zoom in")):
                b = QPushButton()
                b.setIcon(icons.icon(name))
                b.setIconSize(QSize(18, 18))
                b.setToolTip(tip + " (hold)")
                b.pressed.connect(lambda c=cmd: self._ptz(c))
                b.released.connect(lambda: self._ptz("Stop"))
                zoom.addWidget(b)
            lay.addLayout(zoom)
            if caps.get("ptz_speed"):
                self.sld_speed = QSlider(Qt.Orientation.Horizontal)
                self.sld_speed.setRange(1, 64)
                self.sld_speed.setValue(32)
                self.sld_speed.setFixedWidth(150)
                lay.addWidget(row("Speed", self.sld_speed))
            if info["presets"]:
                pr = QHBoxLayout()
                self.cmb_preset = QComboBox()
                self.cmb_preset.addItems(info["presets"])
                go = QPushButton("Go")
                go.clicked.connect(lambda: self._run(lambda s, ch: s.ptz_preset(ch, self.cmb_preset.currentText()), "Moving to preset", refresh=False))
                pr.addWidget(self.cmb_preset, 1)
                pr.addWidget(go)
                lay.addWidget(QLabel("Presets"))
                lay.addLayout(pr)
            if caps.get("ptz_patrol"):
                self._toggle(lay, "patrol", "Patrol", lambda s, ch, on: s.ptz_patrol(ch, on))
            if caps.get("ptz_guard"):
                self._toggle(lay, "guard", "Return to home position", lambda s, ch, on: s.set_guard(ch, on))
                self._toggles["guard"].setToolTip("Go back to the home position by itself after the camera was moved")
                home = QHBoxLayout()
                go_home = QPushButton("Go home")
                go_home.clicked.connect(lambda: self._run(lambda s, ch: s.guard_go(ch), "Moving to the home position", refresh=False))
                set_home = QPushButton("Set as home")
                set_home.setToolTip("Use where the camera points now as its home position")
                set_home.clicked.connect(lambda: self._run(lambda s, ch: s.guard_save(ch), "Home position saved"))
                home.addWidget(go_home)
                home.addWidget(set_home)
                lay.addLayout(home)
            lay.addWidget(hline())

        if caps.get("auto_track"):
            lay.addWidget(section_label("Tracking"))
            self._toggle(lay, "auto_track", "Auto-tracking", lambda s, ch, on: s.set_auto_track(ch, on))
            lay.addWidget(hline())

        # ---- lights
        if caps.get("ir_lights") or caps.get("floodLight") or caps.get("status_led"):
            lay.addWidget(section_label("Lights"))
            if caps.get("ir_lights"):
                self._toggle(lay, "ir", "Infrared (auto)", lambda s, ch, on: s.set_ir(ch, on))
            if caps.get("floodLight"):
                self._toggle(lay, "floodlight", "Floodlight", lambda s, ch, on: s.set_floodlight(ch, on=on))
                self.sld_bright = QSlider(Qt.Orientation.Horizontal)
                self.sld_bright.setRange(1, 100)
                self.sld_bright.setFixedWidth(150)
                self.sld_bright.sliderReleased.connect(
                    lambda: self._run(lambda s, ch: s.set_floodlight(ch, brightness=self.sld_bright.value()), "Floodlight brightness set")
                )
                lay.addWidget(row("Brightness", self.sld_bright))
            if caps.get("status_led"):
                self._toggle(lay, "status_led", "Status LED", lambda s, ch, on: s.set_status_led(ch, on))
            lay.addWidget(hline())

        # ---- recording & alarm
        if caps.get("recording") or caps.get("manual_record") or caps.get("siren_play"):
            lay.addWidget(section_label("Recording & alarm"))
            if caps.get("recording"):
                self._toggle(lay, "recording", "Scheduled recording", lambda s, ch, on: s.set_recording(ch, on))
            if caps.get("manual_record"):
                self._toggle(lay, "manual_record", "Manual record", lambda s, ch, on: s.set_manual_record(ch, on))
            if caps.get("siren_play"):
                b = QPushButton("  Sound siren", objectName="danger")
                b.setIcon(icons.icon("siren"))
                b.clicked.connect(self._siren)
                lay.addWidget(b)
            lay.addWidget(hline())

        # ---- detection
        lay.addWidget(section_label("Detection"))
        for key in ["motion", *info["ai_types"]]:
            d = Dot(theme.OFFLINE, 8)
            self._ai_dots[key] = d
            r = QHBoxLayout()
            r.addWidget(d)
            r.addWidget(QLabel("Doorbell press" if key == "visitor" else key.replace("_", "/").title()))
            r.addStretch(1)
            lay.addLayout(r)
        lay.addWidget(hline())

        # ---- info
        lay.addWidget(section_label("Camera"))
        self.lbl_info = QLabel()
        self.lbl_info.setWordWrap(True)
        self.lbl_info.setStyleSheet(f"color:{theme.MUTED};")
        self.lbl_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.lbl_info)
        lay.addStretch(1)

    def _update_values(self, info: dict) -> None:
        state = info.get("state", {})
        mapping = {
            "ir": state.get("ir"),
            "floodlight": state.get("floodlight"),
            "status_led": state.get("status_led"),
            "recording": state.get("recording"),
            "manual_record": state.get("manual_record"),
            "auto_track": state.get("auto_track"),
            "guard": state.get("guard"),
        }
        for key, val in mapping.items():
            sw = self._toggles.get(key)
            if sw is not None and val is not None and not sw.isDown():
                sw.blockSignals(True)
                sw.setChecked(bool(val))
                sw.blockSignals(False)
        if self.sld_bright is not None and state.get("floodlight_brightness") is not None:
            if not self.sld_bright.isSliderDown():
                self.sld_bright.setValue(int(state["floodlight_brightness"]))
        detections = {"motion": state.get("motion"), **state.get("ai", {})}
        for key, dot in self._ai_dots.items():
            dot.set_color(theme.DANGER if detections.get(key) else theme.OFFLINE)
        lines = [f"Model: {info.get('model') or '—'}", f"Firmware: {info.get('firmware') or '—'}"]
        if info.get("hardware"):
            lines.append(f"Hardware: {info['hardware']}")
        if state.get("battery") is not None:
            lines.append(f"Battery: {state['battery']}%")
        lines.append(f"Channel: {info.get('base', info['channel']) + 1}" + (f" ({info['lens']} lens)" if info.get("lens") else ""))
        if self.lbl_info is not None:
            self.lbl_info.setText("\n".join(lines))

    def _ptz(self, cmd: str) -> None:
        speed = None
        if cmd != "Stop" and self.sld_speed is not None:
            speed = self.sld_speed.value()
        self._run(lambda s, ch: s.ptz(ch, cmd, speed), refresh=False)

    def _siren(self) -> None:
        if QMessageBox.question(self, "Sound siren", "Sound the camera siren for 3 seconds?") == QMessageBox.StandardButton.Yes:
            self._run(lambda s, ch: s.siren(ch, 3), "Siren triggered", refresh=False)
