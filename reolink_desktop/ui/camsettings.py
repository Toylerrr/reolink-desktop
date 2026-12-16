"""Camera settings window (the gear icon): name, image, detection, motion zone, recording, lights."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from reolink_desktop.devices import DeviceManager
from reolink_desktop.ui import theme
from reolink_desktop.ui.common import ToggleSwitch


class ZoneEditor(QWidget):
    """Paint the motion detection area on top of a snapshot. Left drag adds, right drag removes."""

    def __init__(self, scope: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.cols = int(scope["cols"])
        self.rows = int(scope["rows"])
        table = scope["table"].ljust(self.cols * self.rows, "0")
        self.cells = [c == "1" for c in table[: self.cols * self.rows]]
        self.image: Optional[QImage] = None
        self._paint_value: Optional[bool] = None
        self.changed = False
        self.setMinimumSize(480, 270)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def table(self) -> str:
        return "".join("1" if c else "0" for c in self.cells)

    def set_all(self, on: bool) -> None:
        self.cells = [on] * len(self.cells)
        self.changed = True
        self.update()

    def _rect(self) -> QRectF:
        w, h = self.width(), self.height()
        aspect = 16 / 9 if self.image is None else self.image.width() / max(1, self.image.height())
        if w / h > aspect:
            rw, rh = h * aspect, h
        else:
            rw, rh = w, w / aspect
        return QRectF((w - rw) / 2, (h - rh) / 2, rw, rh)

    def _cell_at(self, pos: QPointF) -> Optional[int]:
        r = self._rect()
        if not r.contains(pos):
            return None
        c = int((pos.x() - r.left()) / r.width() * self.cols)
        row = int((pos.y() - r.top()) / r.height() * self.rows)
        return min(row, self.rows - 1) * self.cols + min(c, self.cols - 1)

    def _apply(self, pos: QPointF) -> None:
        i = self._cell_at(pos)
        if i is None or self._paint_value is None:
            return
        # brush of about 3x3 cells so painting is quick
        r0, c0 = divmod(i, self.cols)
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < self.rows and 0 <= c < self.cols:
                    self.cells[r * self.cols + c] = self._paint_value
        self.changed = True
        self.update()

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self._paint_value = e.button() == Qt.MouseButton.LeftButton
        self._apply(e.position())

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        self._apply(e.position())

    def mouseReleaseEvent(self, _e) -> None:  # noqa: N802
        self._paint_value = None

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#000"))
        r = self._rect()
        if self.image is not None:
            p.drawImage(r, self.image)
        cw, ch = r.width() / self.cols, r.height() / self.rows
        fill = QColor(255, 77, 79, 90)
        p.setPen(Qt.PenStyle.NoPen)
        for i, on in enumerate(self.cells):
            if on:
                row, col = divmod(i, self.cols)
                p.fillRect(QRectF(r.left() + col * cw, r.top() + row * ch, cw + 0.5, ch + 0.5), fill)
        p.setPen(QPen(QColor(255, 255, 255, 120), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(r)


class CameraSettingsDialog(QDialog):
    def __init__(self, manager: DeviceManager, dev_id: str, ch: int, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.dev_id, self.ch = dev_id, ch
        dev = manager.get(dev_id)
        info = dev.channel(ch) if dev else None
        self.setWindowTitle(f"Settings – {info['name'] if info else 'camera'}")
        self.resize(720, 560)
        self.data: dict = {}
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(18, 14, 18, 14)
        self.loading = QLabel("Loading settings…")
        self.loading.setStyleSheet(f"color:{theme.MUTED};")
        self.lay.addWidget(self.loading)
        manager.run(dev_id, lambda s: s.get_settings(ch), on_done=self._loaded,
                    on_error=lambda e: self.loading.setText(f"Could not load settings: {e}"))

    # ---- build ---------------------------------------------------------------
    def _slider(self, value, lo=0, hi=255) -> QSlider:
        s = QSlider(Qt.Orientation.Horizontal)
        s.setRange(lo, hi)
        s.setValue(int(value or 0))
        s.setMinimumWidth(260)
        return s

    def _loaded(self, data: dict) -> None:
        self.data = data
        caps = data["caps"]
        self.loading.hide()
        tabs = QTabWidget()
        tabs.setStyleSheet(
            f"QTabWidget::pane {{ border:none; }} QTabBar::tab {{ background:transparent; padding:8px 14px; color:{theme.MUTED}; }}"
            f"QTabBar::tab:selected {{ color:{theme.TEXT}; border-bottom:2px solid {theme.ACCENT}; }}"
        )
        self.lay.addWidget(tabs, 1)

        # General
        g = QWidget()
        gf = QFormLayout(g)
        self.ed_name = QLineEdit(data["name"])
        self.ed_name.setMaxLength(31)
        gf.addRow("Camera name", self.ed_name)
        self.toggles: dict[str, ToggleSwitch] = {}
        for key, label, cap in (("ir", "Infrared (auto)", "ir_lights"), ("status_led", "Status LED", "status_led"), ("recording", "Scheduled recording", "recording"),
                                 ("privacy_mask", "Privacy mask", "privacy_mask")):
            if caps.get(cap) and data.get(key) is not None:
                t = ToggleSwitch()
                t.setChecked(bool(data[key]))
                self.toggles[key] = t
                gf.addRow(label, t)
        self.cmb_post = None
        if caps.get("post_rec_time") and data["post_rec_list"]:
            self.cmb_post = QComboBox()
            self.cmb_post.addItems(data["post_rec_list"])
            if data["post_rec"]:
                self.cmb_post.setCurrentText(str(data["post_rec"]))
            gf.addRow("Keep recording after motion", self.cmb_post)
        self.cmb_flood = None
        if caps.get("floodLight") and data["floodlight_modes"]:
            self.cmb_flood = QComboBox()
            self.cmb_flood.addItems(data["floodlight_modes"])
            gf.addRow("Floodlight mode", self.cmb_flood)
        tabs.addTab(g, "General")

        # Image
        im = QWidget()
        imf = QFormLayout(im)
        self.image_sliders: dict[str, QSlider] = {}
        for key, label, cap in (("bright", "Brightness", "isp_bright"), ("contrast", "Contrast", "isp_contrast"),
                                ("saturation", "Saturation", "isp_satruation"), ("sharpen", "Sharpness", "isp_sharpen"), ("hue", "Hue", "isp_hue")):
            if caps.get(cap) and data["image"].get(key) is not None:
                self.image_sliders[key] = self._slider(data["image"][key])
                imf.addRow(label, self.image_sliders[key])
        self.cmb_daynight = None
        if caps.get("dayNight"):
            self.cmb_daynight = QComboBox()
            self.cmb_daynight.addItems(["Auto", "Color", "Black&White"])
            if data["daynight"]:
                self.cmb_daynight.setCurrentText(data["daynight"])
            imf.addRow("Day / night", self.cmb_daynight)
        self.cmb_hdr = None
        if caps.get("HDR"):
            self.cmb_hdr = QComboBox()
            for text, val in (("Off", 0), ("Auto", 1), ("On", 2)):
                self.cmb_hdr.addItem(text, val)
            self.cmb_hdr.setCurrentIndex(max(0, self.cmb_hdr.findData(data["hdr"])))
            imf.addRow("HDR", self.cmb_hdr)
        if imf.rowCount() == 0:
            imf.addRow(QLabel("This camera does not offer image settings."))
        tabs.addTab(im, "Image")

        # Detection
        de = QWidget()
        df = QFormLayout(de)
        self.sld_md = None
        if caps.get("md_sensitivity"):
            self.sld_md = self._slider(data["md_sensitivity"], 1, 50)
            df.addRow("Motion sensitivity", self.sld_md)
        self.ai_sliders: dict[str, QSlider] = {}
        for t, v in data["ai_sensitivity"].items():
            self.ai_sliders[t] = self._slider(v, 0, 100)
            df.addRow(f"{t.replace('_', '/').title()} sensitivity", self.ai_sliders[t])
        if df.rowCount() == 0:
            df.addRow(QLabel("This camera does not offer detection settings."))
        tabs.addTab(de, "Detection")

        # Motion zone
        self.zone: Optional[ZoneEditor] = None
        zw = QWidget()
        zl = QVBoxLayout(zw)
        if data["zone"]:
            hint = QLabel("Red cells trigger motion. Drag with the left button to add area, right button to remove.")
            hint.setStyleSheet(f"color:{theme.MUTED};")
            hint.setWordWrap(True)
            zl.addWidget(hint)
            self.zone = ZoneEditor(data["zone"])
            zl.addWidget(self.zone, 1)
            row = QHBoxLayout()
            for text, on in (("Select all", True), ("Clear", False)):
                b = QPushButton(text)
                b.clicked.connect(lambda _=False, v=on: self.zone.set_all(v))
                row.addWidget(b)
            row.addStretch(1)
            zl.addLayout(row)
            self.manager.run(self.dev_id, lambda s: s.snapshot(self.ch, "sub"), on_done=self._snap, on_error=lambda _e: None)
        else:
            zl.addWidget(QLabel("This camera does not report an editable motion area."))
            zl.addStretch(1)
        tabs.addTab(zw, "Motion zone")

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton("Save", objectName="primary")
        self.btn_save.clicked.connect(self._save)
        buttons.addWidget(cancel)
        buttons.addWidget(self.btn_save)
        self.lay.addLayout(buttons)

    def _snap(self, data: Optional[bytes]) -> None:
        if data and self.zone is not None:
            img = QImage.fromData(data)
            if not img.isNull():
                self.zone.image = img
                self.zone.update()

    # ---- save ------------------------------------------------------------------
    def changes(self) -> dict:
        d = self.data
        out: dict = {}
        if self.ed_name.text().strip() and self.ed_name.text().strip() != d["name"]:
            out["name"] = self.ed_name.text().strip()
        for key, t in self.toggles.items():
            if bool(d.get(key)) != t.isChecked():
                out[key] = t.isChecked()
        if self.cmb_post is not None and self.cmb_post.currentText() != str(d["post_rec"]):
            out["post_rec"] = self.cmb_post.currentText()
        if self.cmb_flood is not None and self.cmb_flood.currentIndex() >= 0:
            modes = d["floodlight_modes"]
            current = d["floodlight_mode"]
            chosen = self.cmb_flood.currentText()
            if not (isinstance(current, int) and current < len(modes) and modes[current] == chosen):
                out["floodlight_mode"] = chosen
        image = {k: s.value() for k, s in self.image_sliders.items() if s.value() != d["image"].get(k)}
        if image:
            out["image"] = image
        if self.cmb_daynight is not None and self.cmb_daynight.currentText() != d["daynight"]:
            out["daynight"] = self.cmb_daynight.currentText()
        if self.cmb_hdr is not None and self.cmb_hdr.currentData() != d["hdr"]:
            out["hdr"] = self.cmb_hdr.currentData()
        if self.sld_md is not None and self.sld_md.value() != d["md_sensitivity"]:
            out["md_sensitivity"] = self.sld_md.value()
        ai = {t: s.value() for t, s in self.ai_sliders.items() if s.value() != d["ai_sensitivity"].get(t)}
        if ai:
            out["ai_sensitivity"] = ai
        if self.zone is not None and self.zone.changed:
            out["zone"] = {"cols": self.zone.cols, "rows": self.zone.rows, "table": self.zone.table()}
        return out

    def _save(self) -> None:
        changes = self.changes()
        if not changes:
            self.accept()
            return
        self.btn_save.setEnabled(False)
        self.btn_save.setText("Saving…")

        def done(failed: list[str]) -> None:
            if failed:
                QMessageBox.warning(self, "Some settings were not saved", "\n".join(failed))
                self.btn_save.setEnabled(True)
                self.btn_save.setText("Save")
            else:
                self.manager.message.emit("Camera settings saved", False)
                self.accept()
            self.manager.refresh_now(self.dev_id)

        def fail(_e) -> None:
            self.btn_save.setEnabled(True)
            self.btn_save.setText("Save")

        self.manager.run(self.dev_id, lambda s: s.apply_settings(self.ch, changes), on_done=done, on_error=fail)
