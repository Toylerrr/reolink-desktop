"""Update notice, download progress and the settings that control update checks."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)

from reolink_desktop import __version__, updater
from reolink_desktop.config import prefs
from reolink_desktop.ui import theme

_LOG = logging.getLogger(__name__)

FIRST_CHECK_MS = 20_000
CHECK_EVERY_MS = 12 * 60 * 60 * 1000


class UpdateDialog(QDialog):
    def __init__(self, ctl: "UpdateController", rel: updater.Release, parent=None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self.rel = rel
        self.setWindowTitle("Update available")
        self.resize(560, 420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(10)
        head = QLabel(f"<b>Reolink Desktop {rel.version}</b> is available. You have {__version__}.")
        lay.addWidget(head)
        notes = QTextBrowser()
        notes.setOpenExternalLinks(True)
        notes.setMarkdown(rel.notes.strip() or "No release notes.")
        notes.setStyleSheet(f"QTextBrowser {{ background:{theme.PANEL}; border:none; padding:6px; }}")
        lay.addWidget(notes, 1)
        self.self_update = updater.can_self_update() and bool(rel.asset_url)
        if self.self_update:
            hint = "The app will close, install the update and open again. Live view and recordings stop for a moment."
        else:
            hint = "This copy can't update itself (it runs from source or there is no build for this system)."
        self.hint = QLabel(hint, wordWrap=True)
        self.hint.setStyleSheet(f"color:{theme.MUTED};")
        lay.addWidget(self.hint)
        self.bar = QProgressBar()
        self.bar.setTextVisible(True)
        self.bar.hide()
        lay.addWidget(self.bar)

        row = QHBoxLayout()
        self.skip = QPushButton("Skip this version")
        self.skip.clicked.connect(self._skip)
        row.addWidget(self.skip)
        row.addStretch(1)
        self.later = QPushButton("Later")
        self.later.clicked.connect(self.reject)
        row.addWidget(self.later)
        self.go = QPushButton("Install and restart" if self.self_update else "Open download page", objectName="primary")
        self.go.setDefault(True)
        self.go.clicked.connect(self._go)
        row.addWidget(self.go)
        lay.addLayout(row)

        up = ctl.updater
        up.progress.connect(self._progress)
        up.failed.connect(self._failed)
        up.ready.connect(self._ready)

    def _skip(self) -> None:
        prefs().set("update_skipped", self.rel.version)
        self.reject()

    def _go(self) -> None:
        if not self.self_update:
            QDesktopServices.openUrl(QUrl(self.rel.page_url))
            self.accept()
            return
        self.go.setEnabled(False)
        self.skip.setEnabled(False)
        self.later.setText("Cancel")
        self.bar.setRange(0, 0)
        self.bar.setFormat("Starting download…")
        self.bar.show()
        self.hint.setText("Downloading the update. You can keep using the app.")
        self.ctl.updater.download(self.rel)

    def _progress(self, got: int, total: int) -> None:
        if got < 0:
            self.bar.setRange(0, 0)
            self.bar.setFormat("Unpacking…")
            self.later.setEnabled(False)
            return
        if total > 0:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(got * 1000 / total))
            self.bar.setFormat(f"{got / 1e6:.0f} of {total / 1e6:.0f} MB")

    def _failed(self, msg: str) -> None:
        self.bar.hide()
        self.hint.setText(msg)
        self.hint.setStyleSheet(f"color:{theme.DANGER};")
        self.go.setEnabled(True)
        self.go.setText("Try again")
        self.skip.setEnabled(True)
        self.later.setEnabled(True)
        self.later.setText("Later")

    def _ready(self, rel: updater.Release, app: Path) -> None:
        self.bar.setFormat("Restarting…")
        self.later.setEnabled(False)
        self.ctl.install(rel, app, self)

    def reject(self) -> None:
        if self.ctl.updater.busy:
            self.ctl.updater.cancel()
            return  # the dialog stays open and shows "Update cancelled."
        super().reject()

    def done(self, r: int) -> None:
        up = self.ctl.updater
        for sig, slot in ((up.progress, self._progress), (up.failed, self._failed), (up.ready, self._ready)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        super().done(r)


class UpdateController(QObject):
    """Owns the updater, the automatic check timer and the update prompt."""

    def __init__(self, window) -> None:
        super().__init__(window)
        self.window = window
        self.updater = updater.Updater(self)
        self.updater.checked.connect(self._checked)
        self.updater.check_failed.connect(self._check_failed)
        self._dialog: Optional[UpdateDialog] = None
        self._pending: Optional[updater.Release] = None
        self._dismissed: set[str] = set()
        self.timer = QTimer(self)
        self.timer.setInterval(CHECK_EVERY_MS)
        self.timer.timeout.connect(self.auto_check)
        self.timer.start()
        QTimer.singleShot(FIRST_CHECK_MS, self._first_check)

    # ---- settings ------------------------------------------------------------
    @staticmethod
    def auto_enabled() -> bool:
        return bool(prefs().get("auto_update_check", True))

    @staticmethod
    def set_auto(on: bool) -> None:
        prefs().set("auto_update_check", on)

    # ---- after a restart --------------------------------------------------------
    def report_previous_install(self) -> None:
        """Tell the user whether the update started in the last session went in."""
        target = prefs().get("update_pending")
        if not target:
            return
        prefs().set("update_pending", None)
        if not updater.is_newer(target):
            self.window.statusBar().showMessage(f"Updated to Reolink Desktop {__version__}", 15000)
            return
        log = updater.update_log_path()
        detail = ""
        try:
            detail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
        except OSError:
            pass
        QMessageBox.warning(
            self.window,
            "Update not installed",
            f"The update to {target} could not be installed, so {__version__} is still running."
            + (f"<br><br>{detail}" if detail else "")
            + f"<br><br>You can download it from <a href='{updater.RELEASES_PAGE}'>the releases page</a>.",
        )

    # ---- checking ------------------------------------------------------------
    def _first_check(self) -> None:
        if self.updater.busy:
            return
        updater.cleanup_leftovers()
        self.auto_check()

    def auto_check(self) -> None:
        if self.auto_enabled() and not self.updater.busy and self._dialog is None:
            self.updater.check(manual=False)

    def check_now(self) -> None:
        if self._dialog is not None:
            self._dialog.raise_()
            self._dialog.activateWindow()
            return
        self.window.statusBar().showMessage("Checking for updates…", 5000)
        self.updater.check(manual=True)

    def _checked(self, rel: Optional[updater.Release], manual: bool) -> None:
        if rel is None:
            if manual:
                QMessageBox.information(self.window, "No updates", f"Reolink Desktop {__version__} is the latest version.")
            return
        if not manual and (rel.version == prefs().get("update_skipped") or rel.version in self._dismissed):
            return
        if self.window.isVisible() or manual:
            self.show_dialog(rel)
        else:
            self._pending = rel
            self.window.alerts.app_notice("Update available", f"Reolink Desktop {rel.version} is ready to install. Open the app to update.")

    def _check_failed(self, msg: str, manual: bool) -> None:
        if manual:
            QMessageBox.warning(self.window, "Update check failed", f"Could not check for updates: {msg}")

    def show_pending(self) -> None:
        """Called when the window comes back from the tray."""
        rel, self._pending = self._pending, None
        if rel is not None:
            QTimer.singleShot(400, lambda: self.show_dialog(rel))

    def show_dialog(self, rel: updater.Release) -> None:
        if self._dialog is not None:
            return
        dlg = UpdateDialog(self, rel, self.window)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._dialog = dlg
        dlg.finished.connect(lambda r: self._closed(rel, r))
        dlg.show()

    def _closed(self, rel: updater.Release, result: int) -> None:
        self._dialog = None
        if result != QDialog.DialogCode.Accepted:
            self._dismissed.add(rel.version)

    # ---- installing ---------------------------------------------------------------
    def install(self, rel: updater.Release, app: Path, dlg: UpdateDialog) -> None:
        try:
            updater.launch_swap(app)
        except Exception as exc:  # noqa: BLE001
            _LOG.exception("Could not start the update helper")
            dlg._failed(f"Could not start the installer: {exc}")
            return
        prefs().set("update_pending", rel.version)
        dlg.accept()
        self.window.quit_app()
