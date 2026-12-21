"""Keeps track of every configured device, its connection and its polled state."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from PySide6.QtCore import QObject, QTimer, Signal

from reolink_desktop.bridge import AsyncBridge
from reolink_desktop.camera import CameraService
from reolink_desktop.config import DeviceConfig, DeviceStore

_LOG = logging.getLogger(__name__)

POLL_MS = 3000
FULL_REFRESH_EVERY = 10  # polls
RESTART_WAIT_MS = 60_000  # how long a device needs before it answers again after a restart
RETRY_MS = 20_000
RESTART_RETRIES = 12


@dataclass
class Device:
    cfg: DeviceConfig
    service: Optional[CameraService] = None
    status: str = "disconnected"  # disconnected | connecting | connected | error
    error: str = ""
    summary: dict = field(default_factory=dict)
    polling: bool = False
    poll_count: int = 0
    retries: int = 0  # connection attempts left after a restart

    @property
    def channels(self) -> list[dict]:
        return self.summary.get("channels", [])

    def channel(self, ch: int) -> Optional[dict]:
        for c in self.channels:
            if c["channel"] == ch:
                return c
        return None

    @property
    def is_nvr(self) -> bool:
        return bool(self.summary.get("is_nvr")) or len(self.channels) > 1

    @property
    def title(self) -> str:
        return self.cfg.name or self.summary.get("name") or self.cfg.host


class DeviceManager(QObject):
    devices_changed = Signal()          # list added/removed/reordered
    device_updated = Signal(str)        # status or summary changed
    message = Signal(str, bool)         # text, is_error
    _pushed = Signal(str)               # event pushed by a device (emitted from the asyncio thread)

    def __init__(self, bridge: AsyncBridge, store: DeviceStore | None = None) -> None:
        super().__init__()
        self.bridge = bridge
        self.store = store or DeviceStore()
        self.devices: dict[str, Device] = {}
        for cfg in self.store.load():
            self.devices[cfg.id] = Device(cfg)
        self._pushed.connect(self._on_pushed)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(POLL_MS)

    # ---- device list -------------------------------------------------------
    def get(self, dev_id: str) -> Optional[Device]:
        return self.devices.get(dev_id)

    def add(self, cfg: DeviceConfig) -> Device:
        dev = Device(cfg)
        self.devices[cfg.id] = dev
        self.save()
        self.devices_changed.emit()
        self.connect_device(cfg.id)
        return dev

    def update_config(self, cfg: DeviceConfig) -> None:
        dev = self.devices[cfg.id]
        self.disconnect_device(cfg.id)
        dev.cfg = cfg
        self.save()
        self.devices_changed.emit()
        self.connect_device(cfg.id)

    def remove(self, dev_id: str) -> None:
        dev = self.devices.pop(dev_id, None)
        if dev is None:
            return
        self._logout(dev)
        self.store.forget(dev.cfg)
        self.save()
        self.devices_changed.emit()

    def save(self) -> None:
        self.store.save([d.cfg for d in self.devices.values()])

    # ---- connections -------------------------------------------------------
    def connect_all(self) -> None:
        for dev_id in self.devices:
            self.connect_device(dev_id)

    def connect_device(self, dev_id: str) -> None:
        dev = self.devices.get(dev_id)
        if dev is None or dev.status == "connecting":
            return
        try:
            dev.service = CameraService.from_config(dev.cfg)
        except Exception as exc:  # noqa: BLE001
            dev.status, dev.error = "error", _describe(exc)
            self.device_updated.emit(dev_id)
            return
        dev.status, dev.error = "connecting", ""
        self.device_updated.emit(dev_id)
        service = dev.service
        service.on_push = lambda: self._pushed.emit(dev_id)

        def ok(summary: dict) -> None:
            if dev.service is not service:
                return
            dev.summary = summary
            dev.status = "connected"
            dev.retries = 0
            self.device_updated.emit(dev_id)
            self.message.emit(f"Connected to {dev.title}", False)

        def fail(exc: BaseException) -> None:
            if dev.service is not service:
                return
            dev.status, dev.error = "error", _describe(exc)
            if dev.retries > 0:
                dev.retries -= 1
                dev.error = "Waiting for the device to come back…"
                self.device_updated.emit(dev_id)
                QTimer.singleShot(RETRY_MS, lambda: self._retry(dev, service))
                return
            self.device_updated.emit(dev_id)
            self.message.emit(f"{dev.cfg.label}: {dev.error}", True)

        self.bridge.submit(service.connect(), ok, fail)

    def _retry(self, dev: Device, service: CameraService) -> None:
        # nothing to do if the user reconnected, edited or removed the device in the meantime
        if self.devices.get(dev.cfg.id) is dev and dev.service is service and dev.status == "error":
            self.connect_device(dev.cfg.id)

    def reconnect_after_restart(self, dev_id: str) -> None:
        """Disconnect now, and connect again once the device has had time to start up."""
        dev = self.devices.get(dev_id)
        if dev is None:
            return
        self._logout(dev)
        dev.status, dev.error = "error", "Restarting…"
        dev.retries = RESTART_RETRIES
        self.device_updated.emit(dev_id)
        QTimer.singleShot(RESTART_WAIT_MS, lambda: self._retry(dev, None))

    def disconnect_device(self, dev_id: str) -> None:
        dev = self.devices.get(dev_id)
        if dev:
            self._logout(dev)
            dev.status = "disconnected"
            dev.retries = 0
            self.device_updated.emit(dev_id)

    def _logout(self, dev: Device) -> None:
        if dev.service is not None:
            self.bridge.submit(dev.service.disconnect())
            dev.service = None

    def shutdown(self) -> None:
        self._timer.stop()
        for dev in self.devices.values():
            if dev.service is not None:
                try:
                    self.bridge.run_sync(dev.service.disconnect(), timeout=3)
                except Exception:  # noqa: BLE001
                    pass

    # ---- polling -----------------------------------------------------------
    def _poll(self) -> None:
        for dev_id, dev in self.devices.items():
            if dev.status != "connected" or dev.polling or dev.service is None:
                continue
            dev.polling = True
            dev.poll_count += 1
            full = dev.poll_count % FULL_REFRESH_EVERY == 0
            self.bridge.submit(dev.service.refresh(full), self._poll_ok(dev_id), self._poll_fail(dev_id))

    def _poll_ok(self, dev_id: str):
        def cb(summary: dict) -> None:
            dev = self.devices.get(dev_id)
            if dev:
                dev.polling = False
                dev.summary = summary
                self.device_updated.emit(dev_id)
        return cb

    def _poll_fail(self, dev_id: str):
        def cb(exc: BaseException) -> None:
            dev = self.devices.get(dev_id)
            if dev:
                dev.polling = False
                _LOG.debug("Poll %s failed: %s", dev.cfg.label, exc)
        return cb

    def _on_pushed(self, dev_id: str) -> None:
        dev = self.devices.get(dev_id)
        if dev and dev.service and dev.status == "connected":
            self.bridge.submit(dev.service.summary(), self._poll_ok(dev_id), self._poll_fail(dev_id))

    def refresh_now(self, dev_id: str) -> None:
        dev = self.devices.get(dev_id)
        if dev and dev.service and dev.status == "connected":
            self.bridge.submit(dev.service.refresh(True), self._poll_ok(dev_id), self._poll_fail(dev_id))

    # ---- commands ----------------------------------------------------------
    def run(
        self,
        dev_id: str,
        make_coro: Callable[[CameraService], Awaitable[Any]],
        on_done: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[BaseException], None]] = None,
        label: str = "",
        refresh: bool = False,
    ) -> bool:
        dev = self.devices.get(dev_id)
        if dev is None or dev.service is None or dev.status != "connected":
            self.message.emit("Device is not connected", True)
            return False

        def ok(result: Any) -> None:
            if label:
                self.message.emit(label, False)
            if refresh:
                self.refresh_now(dev_id)
            if on_done:
                on_done(result)

        def fail(exc: BaseException) -> None:
            self.message.emit(f"{dev.title}: {_describe(exc)}", True)
            if on_error:
                on_error(exc)

        self.bridge.submit(make_coro(dev.service), ok, fail)
        return True


def _describe(exc: BaseException) -> str:
    text = str(exc) or exc.__class__.__name__
    return text if len(text) < 200 else text[:200] + "…"
