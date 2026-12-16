"""Saved devices. Passwords go to the OS keyring when one is available."""
from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QStandardPaths

_LOG = logging.getLogger(__name__)
KEYRING_SERVICE = "ReolinkDesktop"

try:
    import keyring  # type: ignore
    from keyring.errors import KeyringError  # type: ignore
except Exception:  # noqa: BLE001
    keyring = None
    KeyringError = Exception


@dataclass
class DeviceConfig:
    host: str
    username: str = "admin"
    port: Optional[int] = None
    use_https: Optional[bool] = None
    name: str = ""
    demo: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    password: str = field(default="", repr=False)

    @property
    def label(self) -> str:
        return self.name or self.host


def config_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppConfigLocation)
    path = Path(base or Path.home() / ".reolink-desktop")
    path.mkdir(parents=True, exist_ok=True)
    return path


class DeviceStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or config_dir() / "devices.json"

    def load(self) -> list[DeviceConfig]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            _LOG.error("Could not read %s: %s", self.path, exc)
            return []
        devices = []
        for item in raw.get("devices", []):
            stored_pw = item.pop("password", "")
            cfg = DeviceConfig(**{k: v for k, v in item.items() if k in DeviceConfig.__dataclass_fields__})
            cfg.password = self._get_password(cfg.id) or stored_pw
            devices.append(cfg)
        return devices

    def save(self, devices: list[DeviceConfig]) -> None:
        out = []
        for cfg in devices:
            item = asdict(cfg)
            pw = item.pop("password")
            if not cfg.demo and not self._set_password(cfg.id, pw):
                item["password"] = pw  # fallback: no keyring backend available
            out.append(item)
        self.path.write_text(json.dumps({"devices": out}, indent=2), encoding="utf-8")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def forget(self, cfg: DeviceConfig) -> None:
        if keyring is not None:
            try:
                keyring.delete_password(KEYRING_SERVICE, cfg.id)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _get_password(dev_id: str) -> str:
        if keyring is None:
            return ""
        try:
            return keyring.get_password(KEYRING_SERVICE, dev_id) or ""
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _set_password(dev_id: str, password: str) -> bool:
        if keyring is None:
            return False
        try:
            keyring.set_password(KEYRING_SERVICE, dev_id, password)
            return True
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("Keyring unavailable, storing password in config file: %s", exc)
            return False


class Prefs:
    """Small JSON store for UI preferences (layouts, alerts, tour)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or config_dir() / "prefs.json"
        try:
            self.data: dict = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        except Exception:  # noqa: BLE001
            self.data = {}

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        self.data[key] = value
        try:
            self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        except OSError as exc:
            _LOG.warning("Could not save preferences: %s", exc)


PREFS: Optional[Prefs] = None


def prefs() -> Prefs:
    global PREFS
    if PREFS is None:
        PREFS = Prefs()
    return PREFS
