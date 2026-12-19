"""Checks GitHub for a newer release and installs it.

The check reads the latest release from the GitHub API. Installing works for the standalone app
(PyInstaller folder) on Windows and Linux:

1. The release zip / tar.gz for this OS is downloaded next to the app folder and checked against
   the SHA-256 digest GitHub publishes for it.
2. It is unpacked there, into a hidden staging folder on the same drive.
3. A small helper script is started, then the app quits. The helper waits for the app to exit,
   renames the old folder aside, moves the new folder into its place, starts the app again
   and deletes the old folder. If the swap fails, the old folder is put back.

Running from source can't update itself, so it only links to the download page.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from reolink_desktop import __version__

_LOG = logging.getLogger(__name__)

REPO = "Toylerrr/reolink-desktop"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
APP_DIR_NAME = "ReolinkDesktop"
LOG_NAME = "update.log"


# ---- versions and assets ---------------------------------------------------------------
def parse_version(text: str) -> Optional[tuple[int, ...]]:
    """'v1.2.3' -> (1, 2, 3). None for anything that isn't a plain release number."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", (text or "").strip())
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()  # 1.0 == 1.0.0
    return tuple(parts)


def is_newer(latest: str, current: Optional[str] = None) -> bool:
    a, b = parse_version(latest), parse_version(current or __version__)
    return a is not None and b is not None and a > b


def asset_name() -> Optional[str]:
    """The release file built for this OS, or None if there is no build for it."""
    machine = platform.machine().lower()
    if machine not in ("amd64", "x86_64", "x64"):
        return None
    if sys.platform == "win32":
        return "ReolinkDesktop-windows-x64.zip"
    if sys.platform.startswith("linux"):
        return "ReolinkDesktop-linux-x64.tar.gz"
    return None


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def install_dir() -> Path:
    return Path(sys.executable).resolve().parent


def can_self_update() -> bool:
    return is_frozen() and asset_name() is not None


def staging_dir(app_dir: Optional[Path] = None) -> Path:
    app_dir = app_dir or install_dir()
    return app_dir.parent / f".{app_dir.name}-update"


def update_log_path() -> Path:
    return staging_dir() / LOG_NAME


@dataclass
class Release:
    version: str
    tag: str
    notes: str
    page_url: str
    asset_url: str = ""
    asset_name: str = ""
    asset_size: int = 0
    sha256: str = ""


def parse_release(data: dict) -> Optional[Release]:
    if data.get("draft") or data.get("prerelease"):
        return None
    tag = str(data.get("tag_name") or "")
    if parse_version(tag) is None:
        return None
    rel = Release(
        version=tag.lstrip("v"),
        tag=tag,
        notes=str(data.get("body") or ""),
        page_url=str(data.get("html_url") or RELEASES_PAGE),
    )
    want = asset_name()
    for a in data.get("assets") or []:
        if a.get("name") == want:
            rel.asset_name = want
            rel.asset_url = str(a.get("browser_download_url") or "")
            rel.asset_size = int(a.get("size") or 0)
            digest = str(a.get("digest") or "")
            if digest.startswith("sha256:"):
                rel.sha256 = digest.split(":", 1)[1].lower()
            break
    return rel


# ---- unpacking -------------------------------------------------------------------------
def extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            root = dest.resolve()
            for name in z.namelist():
                target = (dest / name).resolve()
                if root != target and root not in target.parents:
                    raise ValueError(f"Unsafe path in update archive: {name}")
            z.extractall(dest)
    else:
        with tarfile.open(archive, "r:gz") as t:
            try:
                t.extractall(dest, filter="data")
            except TypeError:  # Python without extraction filters
                root = dest.resolve()
                for m in t.getmembers():
                    target = (dest / m.name).resolve()
                    if (root != target and root not in target.parents) or m.isdev():
                        raise ValueError(f"Unsafe path in update archive: {m.name}")
                t.extractall(dest)


def find_app_dir(root: Path, exe_name: str) -> Optional[Path]:
    """The unpacked folder that holds the app's executable (normally root/ReolinkDesktop)."""
    for cand in (root / APP_DIR_NAME, root, *sorted(p for p in root.iterdir() if p.is_dir())):
        if (cand / exe_name).is_file():
            return cand
    return None


def cleanup_leftovers() -> None:
    """Remove staging and old-version folders left by an earlier update."""
    if not is_frozen():
        return
    app = install_dir()
    for p in [staging_dir(app), *app.parent.glob(f".{app.name}.old-*")]:
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)


# ---- helper scripts --------------------------------------------------------------------
_PS1 = r"""param([int]$ProcId, [string]$Install, [string]$New, [string]$Old, [string]$Exe, [string]$Log)
function Log($m) { try { Add-Content -LiteralPath $Log -Value ("{0:s} {1}" -f (Get-Date), $m) } catch {} }
$deadline = (Get-Date).AddMinutes(2)
while (Get-Process -Id $ProcId -ErrorAction SilentlyContinue) {
    if ((Get-Date) -gt $deadline) { Log "The app did not exit; update cancelled."; exit 1 }
    Start-Sleep -Milliseconds 300
}
# Antivirus or a just-closed process can keep files open for a moment, so retry.
$moved = $false
for ($i = 0; $i -lt 60 -and -not $moved; $i++) {
    try { Rename-Item -LiteralPath $Install -NewName (Split-Path $Old -Leaf) -ErrorAction Stop; $moved = $true }
    catch { $err = $_; Start-Sleep -Milliseconds 500 }
}
if (-not $moved) {
    Log "Could not move the old version aside: $err"
    Start-Process -FilePath $Exe -WorkingDirectory $Install
    exit 1
}
try {
    Move-Item -LiteralPath $New -Destination $Install -ErrorAction Stop
    Log "Installed."
} catch {
    Log "Could not move the new version in place: $_"
    if (Test-Path -LiteralPath $Install) { Remove-Item -LiteralPath $Install -Recurse -Force -ErrorAction SilentlyContinue }
    Rename-Item -LiteralPath $Old -NewName (Split-Path $Install -Leaf)
}
Start-Process -FilePath $Exe -WorkingDirectory $Install
Start-Sleep -Seconds 3
Remove-Item -LiteralPath $Old -Recurse -Force -ErrorAction SilentlyContinue
"""

_SH = r"""#!/bin/sh
pid="$1"; install="$2"; new="$3"; old="$4"; exe="$5"; log="$6"
say() { echo "$(date '+%Y-%m-%dT%H:%M:%S') $*" >> "$log"; }
i=0
while kill -0 "$pid" 2>/dev/null; do
    i=$((i + 1))
    if [ "$i" -gt 400 ]; then say "The app did not exit; update cancelled."; exit 1; fi
    sleep 0.3
done
if mv "$install" "$old"; then
    if mv "$new" "$install"; then
        say "Installed."
    else
        say "Could not move the new version in place."
        rm -rf "$install"
        mv "$old" "$install"
    fi
else
    say "Could not move the old version aside."
fi
cd "$install" && nohup "$exe" >/dev/null 2>&1 &
sleep 3
rm -rf "$old"
"""


def _child_env() -> dict:
    """Environment for the relaunched app, without the library paths PyInstaller set for this process."""
    env = os.environ.copy()
    for var in ("LD_LIBRARY_PATH",):
        orig = env.pop(f"{var}_ORIG", None)
        if orig is not None:
            env[var] = orig
        else:
            env.pop(var, None)
    return env


def launch_swap(new_app: Path) -> None:
    """Start the helper that replaces the app folder once this process exits. Raises on failure."""
    app = install_dir()
    stage = staging_dir(app)
    old = app.parent / f".{app.name}.old-{time.strftime('%Y%m%d%H%M%S')}"
    exe = app / Path(sys.executable).name
    log = stage / LOG_NAME
    if sys.platform == "win32":
        script = stage / "install-update.ps1"
        script.write_text(_PS1, encoding="utf-8-sig")
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-WindowStyle", "Hidden", "-File", str(script),
               "-ProcId", str(os.getpid()), "-Install", str(app), "-New", str(new_app),
               "-Old", str(old), "-Exe", str(exe), "-Log", str(log)]
        subprocess.Popen(cmd, cwd=str(stage), creationflags=flags, close_fds=True, env=_child_env(),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        script = stage / "install-update.sh"
        script.write_text(_SH, encoding="utf-8")
        cmd = ["/bin/sh", str(script), str(os.getpid()), str(app), str(new_app), str(old), str(exe), str(log)]
        subprocess.Popen(cmd, cwd=str(stage), start_new_session=True, close_fds=True, env=_child_env(),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _LOG.info("Update helper started; the app will restart as %s", exe)


# ---- Qt side ---------------------------------------------------------------------------
class Updater(QObject):
    """Checks for and downloads updates. All signals arrive on the GUI thread."""

    checked = Signal(object, bool)  # Release or None if up to date, manual
    check_failed = Signal(str, bool)  # message, manual
    progress = Signal(int, int)  # bytes received, total
    ready = Signal(object, object)  # Release, Path of the unpacked app folder
    failed = Signal(str)
    _unpacked = Signal(object, object, str)  # from the worker thread

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.net = QNetworkAccessManager(self)
        self._check_reply: Optional[QNetworkReply] = None
        self._dl_reply: Optional[QNetworkReply] = None
        self._file = None
        self._hash = None
        self._release: Optional[Release] = None
        self._cancelled = False
        self._unpacking = False
        self._unpacked.connect(self._on_unpacked)

    @property
    def busy(self) -> bool:
        return self._dl_reply is not None or self._unpacking

    def _request(self, url: str, accept: str) -> QNetworkRequest:
        req = QNetworkRequest(QUrl(url))
        req.setRawHeader(b"User-Agent", f"ReolinkDesktop/{__version__}".encode())
        req.setRawHeader(b"Accept", accept.encode())
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                         QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy)
        return req

    # ---- check -----------------------------------------------------------------
    def check(self, manual: bool = False) -> None:
        if self._check_reply is not None:
            return
        req = self._request(API_LATEST, "application/vnd.github+json")
        req.setTransferTimeout(20000)
        reply = self.net.get(req)
        self._check_reply = reply
        reply.finished.connect(lambda: self._on_checked(reply, manual))

    def _on_checked(self, reply: QNetworkReply, manual: bool) -> None:
        self._check_reply = None
        reply.deleteLater()
        if reply.error() != QNetworkReply.NetworkError.NoError:
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            msg = f"HTTP {status}" if status else reply.errorString()
            _LOG.info("Update check failed: %s", msg)
            self.check_failed.emit(msg, manual)
            return
        try:
            rel = parse_release(json.loads(bytes(reply.readAll().data()).decode("utf-8")))
        except Exception as exc:  # noqa: BLE001
            self.check_failed.emit(f"Unexpected answer from GitHub ({exc})", manual)
            return
        if rel is None or not is_newer(rel.version):
            _LOG.info("No update (latest %s, running %s)", rel.version if rel else "?", __version__)
            self.checked.emit(None, manual)
            return
        _LOG.info("Update available: %s (running %s)", rel.version, __version__)
        self.checked.emit(rel, manual)

    # ---- download -------------------------------------------------------------
    def download(self, rel: Release) -> None:
        if self.busy:
            return
        if not can_self_update() or not rel.asset_url:
            self.failed.emit("This copy of the app can't update itself.")
            return
        app = install_dir()
        stage = staging_dir(app)
        try:
            shutil.rmtree(stage, ignore_errors=True)
            stage.mkdir(parents=True)
            free = shutil.disk_usage(stage).free
        except OSError as exc:
            self.failed.emit(f"Can't write next to the app folder ({app.parent}): {exc.strerror or exc}")
            return
        if rel.asset_size and free < rel.asset_size * 4:
            self.failed.emit(f"Not enough free disk space in {app.parent} for the update.")
            return
        try:
            self._file = open(stage / rel.asset_name, "wb")  # noqa: SIM115
        except OSError as exc:
            self.failed.emit(f"Can't save the update: {exc}")
            return
        self._hash = hashlib.sha256()
        self._release = rel
        self._cancelled = False
        reply = self.net.get(self._request(rel.asset_url, "application/octet-stream"))
        self._dl_reply = reply
        reply.readyRead.connect(self._on_data)
        reply.downloadProgress.connect(lambda got, total: self.progress.emit(int(got), int(total if total > 0 else rel.asset_size)))
        reply.finished.connect(self._on_downloaded)

    def cancel(self) -> None:
        if self._dl_reply is not None:
            self._cancelled = True
            self._dl_reply.abort()

    def _on_data(self) -> None:
        reply = self._dl_reply
        if reply is None or self._file is None:
            return
        chunk = bytes(reply.readAll().data())
        if not chunk:
            return
        try:
            self._file.write(chunk)
        except OSError as exc:
            self._fail_download(f"Can't save the update: {exc}")
            return
        self._hash.update(chunk)

    def _fail_download(self, msg: str) -> None:
        reply, self._dl_reply = self._dl_reply, None
        if reply is not None:
            reply.finished.disconnect()
            reply.abort()
            reply.deleteLater()
        if self._file is not None:
            self._file.close()
            self._file = None
        if self._release is not None:
            shutil.rmtree(staging_dir(), ignore_errors=True)
        self.failed.emit(msg)

    def _on_downloaded(self) -> None:
        reply = self._dl_reply
        if reply is None:
            return
        self._on_data()
        if self._dl_reply is None:  # writing failed
            return
        rel = self._release
        if self._cancelled:
            self._fail_download("Update cancelled.")
            return
        if reply.error() != QNetworkReply.NetworkError.NoError:
            self._fail_download(f"Download failed: {reply.errorString()}")
            return
        self._dl_reply = None
        reply.deleteLater()
        path = Path(self._file.name)
        self._file.close()
        self._file = None
        digest = self._hash.hexdigest()
        if rel.sha256 and digest != rel.sha256:
            shutil.rmtree(staging_dir(), ignore_errors=True)
            self.failed.emit("The downloaded update is damaged (checksum mismatch). Try again later.")
            return
        if rel.asset_size and path.stat().st_size != rel.asset_size:
            shutil.rmtree(staging_dir(), ignore_errors=True)
            self.failed.emit("The download was incomplete. Try again later.")
            return
        self.progress.emit(-1, -1)  # unpacking
        self._unpacking = True
        threading.Thread(target=self._unpack, args=(rel, path), name="update-unpack", daemon=True).start()

    def _unpack(self, rel: Release, archive: Path) -> None:
        try:
            dest = archive.parent / "new"
            extract(archive, dest)
            archive.unlink(missing_ok=True)
            app = find_app_dir(dest, Path(sys.executable).name)
            if app is None:
                raise ValueError("the app was not found in the downloaded file")
            if sys.platform != "win32":
                exe = app / Path(sys.executable).name
                exe.chmod(exe.stat().st_mode | 0o755)
            self._unpacked.emit(rel, app, "")
        except Exception as exc:  # noqa: BLE001
            _LOG.exception("Unpacking the update failed")
            self._unpacked.emit(rel, None, str(exc))

    def _on_unpacked(self, rel: Release, app: Optional[Path], error: str) -> None:
        self._unpacking = False
        if error or app is None:
            shutil.rmtree(staging_dir(), ignore_errors=True)
            self.failed.emit(f"Could not unpack the update: {error}")
            return
        self.ready.emit(rel, app)
