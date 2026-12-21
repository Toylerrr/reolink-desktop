"""Keeps track of every configured device, its connection and its polled state."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from PySide6.QtCore import QObject, QTimer, Signal

from reolink_desktop.bridge import AsyncBridge
from reolink_desktop.camera import CameraService, is_rejected, is_unreachable, no_connection
from reolink_desktop.config import DeviceConfig, DeviceStore

_LOG = logging.getLogger(__name__)

POLL_MS = 3000
FULL_REFRESH_EVERY = 10  # polls
RESTART_WAIT_MS = 60_000  # how long a device needs before it answers again after a restart
LOST_AFTER = 20  # seconds without a successful poll before a device counts as lost
RETRY_S = (5, 10, 20, 30, 60)  # pause before each new attempt; the last one repeats until the device is back
NOTICE_AFTER = 180  # seconds offline before the user gets a notification


@dataclass
class Device:
    cfg: DeviceConfig
    service: Optional[CameraService] = None
    # reconnecting: offline, and trying again by itself; error: offline until the user does something
    status: str = "disconnected"  # disconnected | connecting | connected | reconnecting | error
    error: str = ""
    summary: dict = field(default_factory=dict)
    polling: bool = False
    poll_count: int = 0
    attempt: int = 0  # goes up with every connection attempt, so late answers to older ones can be ignored
    retries: int = 0  # failed attempts since the device was last connected
    last_ok: float = 0.0  # time.monotonic() of the last successful poll
    offline_since: float = 0.0
    noticed: bool = False  # the user was told that this device is offline
    reloaded_for: list[int] = field(default_factory=list)  # new cameras we already reconnected for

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
    offline_notice = Signal(str, bool)  # device id, offline? (long outages only, and when they end)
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
        """Connect now, with a clean slate. If it fails, the app keeps trying by itself."""
        dev = self.devices.get(dev_id)
        if dev is None or dev.status == "connecting":
            return
        self._logout(dev)
        dev.retries = 0
        dev.reloaded_for = []
        dev.offline_since = time.monotonic()
        dev.status, dev.error = "connecting", ""
        self.device_updated.emit(dev_id)
        self._attempt(dev)

    def _attempt(self, dev: Device) -> None:
        """Try to connect once. dev.status stays "connecting" or "reconnecting" until it works."""
        dev_id = dev.cfg.id
        dev.attempt += 1
        attempt = dev.attempt
        if dev.service is not None:
            # Lost connection: carry on with the same session. It logs in again when needed, doesn't use up
            # another of the device's few login sessions, and still knows cameras that are slower to come back.
            coro = dev.service.refresh(True)
        else:
            try:
                dev.service = CameraService.from_config(dev.cfg)
            except Exception as exc:  # noqa: BLE001
                self._give_up(dev, _describe(exc))
                return
            dev.service.on_push = lambda: self._pushed.emit(dev_id)
            coro = dev.service.connect()

        def ok(summary: dict) -> None:
            if dev.attempt == attempt:
                self._connected(dev, summary)

        def fail(exc: BaseException) -> None:
            if dev.attempt == attempt:
                self._attempt_failed(dev, exc)

        self.bridge.submit(coro, ok, fail)

    def _connected(self, dev: Device, summary: dict) -> None:
        again = dev.status == "reconnecting"
        dev.summary = summary
        dev.status, dev.error = "connected", ""
        dev.retries = 0
        dev.polling = False
        dev.last_ok = time.monotonic()
        self.device_updated.emit(dev.cfg.id)
        self.message.emit(f"{'Reconnected' if again else 'Connected'} to {dev.title}", False)
        if dev.noticed:
            dev.noticed = False
            self.offline_notice.emit(dev.cfg.id, False)

    def _attempt_failed(self, dev: Device, exc: BaseException) -> None:
        _LOG.info("Connecting to %s failed (attempt %d): %s", dev.cfg.label, dev.retries + 1, exc)
        if is_rejected(exc):
            self._logout(dev)
            self._give_up(dev, "The device refused the user name or password. Choose Edit from the gear menu to change it.")
            return
        if dev.service is None or not dev.service.ready or not is_unreachable(exc):
            self._logout(dev)  # never got going, or something is wrong with the session: start over next time
        if dev.status == "connecting":
            why = f"No answer from {dev.cfg.host}" if no_connection(exc) else _describe(exc)
            dev.status, dev.error = "reconnecting", why
            self.message.emit(f"{dev.cfg.label}: {dev.error}", True)
            self.device_updated.emit(dev.cfg.id)
        self._retry_later(dev, RETRY_S[min(dev.retries, len(RETRY_S) - 1)])
        dev.retries += 1

    def _give_up(self, dev: Device, error: str) -> None:
        """Stop trying: only the user can fix this."""
        was_retrying = dev.status == "reconnecting"
        dev.status, dev.error = "error", error
        self.device_updated.emit(dev.cfg.id)
        self.message.emit(f"{dev.cfg.label}: {error}", True)
        if was_retrying and not dev.noticed:
            dev.noticed = True
            self.offline_notice.emit(dev.cfg.id, True)

    def _retry_later(self, dev: Device, seconds: float) -> None:
        attempt = dev.attempt

        def retry() -> None:
            # nothing to do if the user reconnected, edited or removed the device in the meantime
            if self.devices.get(dev.cfg.id) is dev and dev.attempt == attempt and dev.status == "reconnecting":
                self._attempt(dev)

        QTimer.singleShot(int(seconds * 1000), retry)

    def _lost(self, dev: Device, exc: BaseException) -> None:
        """A connected device stopped answering."""
        _LOG.warning("Lost connection to %s: %s", dev.cfg.label, exc)
        dev.attempt += 1
        dev.retries = 0
        dev.offline_since = dev.last_ok
        dev.status, dev.error = "reconnecting", "Connection lost. Waiting for the device to come back…"
        self.device_updated.emit(dev.cfg.id)
        self.message.emit(f"Lost connection to {dev.title}, reconnecting…", True)
        self._retry_later(dev, RETRY_S[0])

    def reconnect_after_restart(self, dev_id: str) -> None:
        """Disconnect now, and connect again once the device has had time to start up."""
        dev = self.devices.get(dev_id)
        if dev is None:
            return
        self._logout(dev)
        dev.retries = 0
        dev.offline_since = time.monotonic()
        dev.status, dev.error = "reconnecting", "Restarting. Waiting for the device to come back…"
        self.device_updated.emit(dev_id)
        self._retry_later(dev, RESTART_WAIT_MS / 1000)

    def disconnect_device(self, dev_id: str) -> None:
        dev = self.devices.get(dev_id)
        if dev:
            self._logout(dev)
            dev.status, dev.error = "disconnected", ""
            self.device_updated.emit(dev_id)

    def _logout(self, dev: Device) -> None:
        dev.attempt += 1  # ignore whatever is still under way
        dev.polling = False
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
        now = time.monotonic()
        for dev_id, dev in list(self.devices.items()):
            if dev.status == "reconnecting" and not dev.noticed and now - dev.offline_since >= NOTICE_AFTER:
                dev.noticed = True
                self.offline_notice.emit(dev_id, True)
            if dev.status != "connected" or dev.polling or dev.service is None:
                continue
            dev.polling = True
            dev.poll_count += 1
            full = dev.poll_count % FULL_REFRESH_EVERY == 0
            self._refresh(dev, full)

    def _refresh(self, dev: Device, full: bool) -> None:
        attempt = dev.attempt

        def ok(summary: dict) -> None:
            if dev.attempt != attempt:
                return
            dev.polling = False
            dev.last_ok = time.monotonic()
            dev.summary = summary
            self.device_updated.emit(dev.cfg.id)
            new = summary.get("unknown_cameras") or []
            if set(new) - set(dev.reloaded_for):
                self._reload(dev, new)

        def fail(exc: BaseException) -> None:
            if dev.attempt != attempt:
                return
            dev.polling = False
            _LOG.debug("Poll %s failed: %s", dev.cfg.label, exc)
            if is_unreachable(exc) and time.monotonic() - dev.last_ok >= LOST_AFTER:
                self._lost(dev, exc)

        self.bridge.submit(dev.service.refresh(full), ok, fail)

    def _reload(self, dev: Device, new: list[int]) -> None:
        """Connect again to pick up cameras that joined the NVR later, e.g. while it was still starting."""
        _LOG.info("%s has new cameras on channels %s, connecting again", dev.cfg.label, new)
        tried = sorted({*dev.reloaded_for, *new})
        self.connect_device(dev.cfg.id)
        dev.reloaded_for = tried  # once per camera, in case one stays unknown

    def _on_pushed(self, dev_id: str) -> None:
        dev = self.devices.get(dev_id)
        if dev is None or dev.service is None or dev.status != "connected":
            return
        attempt = dev.attempt

        def ok(summary: dict) -> None:
            if dev.attempt == attempt:
                dev.summary = summary
                self.device_updated.emit(dev_id)

        self.bridge.submit(dev.service.summary(), ok)

    def refresh_now(self, dev_id: str) -> None:
        dev = self.devices.get(dev_id)
        if dev and dev.service and dev.status == "connected":
            self._refresh(dev, True)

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
    text = str(exc) or ("The device did not answer in time" if isinstance(exc, TimeoutError) else exc.__class__.__name__)
    return text if len(text) < 200 else text[:200] + "…"
