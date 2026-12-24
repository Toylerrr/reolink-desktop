"""Thin async service around reolink_aio.Host.

Every public coroutine returns plain Python data (dicts, bytes) so the GUI
thread never reads Host internals while the asyncio thread is mutating them.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from reolink_aio.api import Host
from reolink_aio.enums import ConnectionEnum, VodRequestType
from reolink_aio.exceptions import (
    CredentialsInvalidError,
    LoginError,
    LoginPrivacyModeError,
    ReolinkConnectionError,
    ReolinkTimeoutError,
)

from reolink_desktop import schedule
from reolink_desktop.config import DeviceConfig
from reolink_desktop.export import export_range
from reolink_desktop.media import HLS, find_ffmpeg

_LOG = logging.getLogger(__name__)

# Capabilities (reolink_aio "supported" keys) the GUI cares about.
CAPABILITIES = [
    "ir_lights",
    "floodLight",
    "status_led",
    "siren_play",
    "recording",
    "manual_record",
    "pan_tilt",
    "zoom_basic",
    "zoom",
    "ptz",
    "ptz_speed",
    "ptz_presets",
    "ptz_patrol",
    "battery",
    "autotrack_stream",
    "auto_track",
    "ptz_guard",
    "privacy_mask",
]

# Smart detection rules (drawn in the Reolink app), as named by reolink_aio.
SMART_TYPES = ("crossline", "intrusion", "loitering", "legacy", "loss")
# AI tracking methods, reolink_aio TrackMethodEnum
TRACK_METHODS = {2: "Digital zoom only", 3: "Digital zoom first", 4: "Pan and tilt first"}
WIDE, TELE = 0, 1  # sub channels of a dual-lens camera

# A dual-lens camera (e.g. TrackMix on an NVR) is shown as two channels. The tracking lens gets a
# virtual channel number LENS_OFFSET + channel; its streams are the "autotrack_*" streams of the real channel.
LENS_OFFSET = 100


# Upper limits for one attempt (seconds), so a device that stops answering halfway can't stall the app.
CONNECT_TIMEOUT = 180
STATES_TIMEOUT = 90
MOTION_TIMEOUT = 45
BC_KEEPALIVE = 93  # Baichuan command that only checks that the device answers


def is_rejected(exc: BaseException) -> bool:
    """The device refused the user name or password. Trying again could lock the account."""
    return isinstance(exc, CredentialsInvalidError)


def no_connection(exc: BaseException) -> bool:
    """Nothing answered at the device's address (reolink_aio may wrap this in a login error)."""
    kinds = (ReolinkConnectionError, ReolinkTimeoutError, OSError)
    return isinstance(exc, kinds) or isinstance(exc.__cause__, kinds)


def is_unreachable(exc: BaseException) -> bool:
    """The device can't be used right now, as opposed to one command that failed."""
    if isinstance(exc, LoginPrivacyModeError):
        return False  # it answers, but the lens is switched off
    return isinstance(exc, (ReolinkConnectionError, ReolinkTimeoutError, LoginError, CredentialsInvalidError, OSError))


def split_channel(ch: int) -> tuple[int, str]:
    """Return (real channel, stream prefix) for a possibly virtual channel."""
    if ch >= LENS_OFFSET:
        return ch - LENS_OFFSET, "autotrack_"
    return ch, ""


def trigger_names(vod_file: Any) -> list[str]:
    try:
        trig = vod_file.triggers
        return [t.name.replace("_", " ").title() for t in type(trig) if t in trig and t.value]
    except Exception:  # noqa: BLE001
        return []


def attach_events(clips: list[dict], events: list[dict]) -> None:
    """Add each event to the clips it overlaps, cut to the clip's start and end."""
    for clip in clips:
        tz = clip["start"].tzinfo
        for ev in events:
            # both are the camera's local time, but events come without a time zone
            start = max(clip["start"], ev["start"].replace(tzinfo=tz))
            end = min(clip["end"], ev["end"].replace(tzinfo=tz))
            if start < end:
                clip["events"].append({"start": start, "end": end, "triggers": ev["triggers"]})


PLAY_LEAD = dt.timedelta(seconds=3)  # start playing an event a little before it was detected
MERGE_GAP = dt.timedelta(seconds=2)


def feed_events(clips: list[dict], day: dt.date) -> list[dict]:
    """The detections in a day's recordings, oldest first.

    "exact" is False when the device only says that something was detected somewhere in the recording.
    "play" is the moment to start playing from.
    """
    out: list[dict] = []
    for clip in sorted(clips, key=lambda c: c["start"]):
        found = clip["events"] or [clip]
        for ev in sorted(found, key=lambda e: e["start"]):
            triggers = [t for t in ev["triggers"] if t not in ("Timer", "Manual")]
            if not triggers or ev["start"].date() != day:
                continue
            last = out[-1] if out else None
            if last and ev is not clip and last["exact"] and last["triggers"] == triggers and ev["start"] - last["end"] <= MERGE_GAP:
                last["end"] = max(last["end"], ev["end"])  # one event that continues in the next recording
                continue
            out.append(
                {
                    "start": ev["start"],
                    "end": ev["end"],
                    "triggers": triggers,
                    "exact": ev is not clip,
                    "play": max(clip["start"], ev["start"] - PLAY_LEAD),
                }
            )
    return out


def _m(obj: Any, name: str, *args, default=None):
    """Call obj.name(*args), returning default if missing or failing."""
    fn = getattr(obj, name, None)
    if fn is None:
        return default
    return _safe(fn, *args, default=default)


def _safe(fn, *args, default=None):
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 - properties raise various errors on unsupported devices
        return default


class CameraService:
    def __init__(self, host: Any = None, cfg: Optional[DeviceConfig] = None) -> None:
        self.host = host
        self.cfg = cfg
        self._bc_access: Any = None  # BaichuanAccess, once HD video over port 9000 is wanted
        self.ready = False  # connect() has finished once, so refresh() can also bring back a lost connection

    @classmethod
    def from_config(cls, cfg: DeviceConfig) -> "CameraService":
        if cfg.demo:
            from reolink_desktop.demo import DemoHost

            return cls(DemoHost())
        # reolink_aio.Host must be created inside the running asyncio loop, so it is built in connect().
        return cls(cfg=cfg)

    # ---- connection -----------------------------------------------------
    async def connect(self) -> dict:
        if self.host is None:
            cfg = self.cfg
            self.host = Host(cfg.host, cfg.username, cfg.password, port=cfg.port or None, use_https=cfg.use_https)
        async with asyncio.timeout(CONNECT_TIMEOUT):
            await self.host.get_host_data()
            await self.host.get_states()
            await self._subscribe_push()
        self.ready = True
        return self._device_summary()

    # Called (on the asyncio thread) when the device pushes an event; set by DeviceManager.
    on_push: Optional[Callable[[], None]] = None

    async def _subscribe_push(self) -> None:
        """Ask the device to push motion/AI events over Baichuan, so alerts are instant instead of polled."""
        bc = getattr(self.host, "baichuan", None)
        if bc is None:
            return
        try:
            bc.register_callback("reolink-desktop", self._pushed)
            await bc.subscribe_events()
        except Exception as exc:  # noqa: BLE001
            _LOG.debug("Event push not available: %s", exc)

    def _pushed(self) -> None:
        if self.on_push:
            self.on_push()

    async def summary(self) -> dict:
        return self._device_summary()

    # ---- dual-lens cameras --------------------------------------------------
    def _lenses_with(self, ch: int, cap: str) -> list[int]:
        """The lenses (sub channels) that have a feature, when it is not listed for the camera as a whole."""
        subs = _m(self.host, "sub_channels", ch, default=None) or ()
        return sorted(s for s in subs if s is not None and _m(self.host, "supported", ch, cap, s, default=False))

    def _has(self, ch: int, cap: str) -> bool:
        return bool(_m(self.host, "supported", ch, cap, default=False)) or bool(self._lenses_with(ch, cap))

    def _lens_args(self, ch: int, cap: str, virtual: int | None = None) -> dict:
        """The sub_channel argument for a feature: none for the whole camera, else the lens that has it."""
        if _m(self.host, "supported", ch, cap, default=False):
            return {}
        lenses = self._lenses_with(ch, cap)
        if not lenses:
            return {}
        wanted = TELE if virtual is not None and virtual >= LENS_OFFSET else WIDE
        return {"sub_channel": wanted if wanted in lenses else lenses[0]}

    async def disconnect(self) -> None:
        if self.host is None:
            return
        bc = getattr(self.host, "baichuan", None)
        if bc is not None:
            try:
                bc.unregister_callback("reolink-desktop")
                await bc.unsubscribe_events()
            except Exception:  # noqa: BLE001
                pass
        try:
            await self.host.logout()
        except Exception as exc:  # noqa: BLE001
            _LOG.debug("Logout failed: %s", exc)

    # ---- data snapshots ---------------------------------------------------
    def _device_summary(self) -> dict:
        h = self.host
        channels = []
        for ch in h.channels:
            info = self._channel_summary(ch)
            if info["caps"].get("autotrack_stream"):
                own = len(self._lenses_with(ch, "motion_detection")) > 1
                wide = dict(info, name=f"{info['name']} (Wide)", lens="wide", base=ch, own_events=own)
                tele = dict(info, channel=ch + LENS_OFFSET, name=f"{info['name']} (Tracking)", lens="tracking", base=ch, own_events=own)
                if own:
                    wide["state"] = self._lens_state(ch, WIDE, info["state"])
                    tele["state"] = self._lens_state(ch, TELE, info["state"])
                channels.extend([wide, tele])
            else:
                channels.append(dict(info, base=ch))
        return {
            "name": _safe(lambda: h.nvr_name, default="") or _m(h, "camera_name", None, default=""),
            "model": _safe(lambda: h.model, default=""),
            "hardware": _safe(lambda: h.hardware_version, default=""),
            "firmware": _safe(lambda: h.sw_version, default=""),
            "serial": _m(h, "serial", None, default="") or "",
            "mac": _safe(lambda: h.mac_address, default=""),
            "is_nvr": _safe(lambda: h.is_nvr, default=False),
            "num_channels": _safe(lambda: h.num_channels, default=len(channels)),
            "rtsp_port": _safe(lambda: h.rtsp_port, default=None),
            "channels": channels,
            "unknown_cameras": self._unknown_cameras(),
        }

    def _channel_summary(self, ch: int) -> dict:
        h = self.host
        caps = {c: self._has(ch, c) for c in CAPABILITIES}
        ai_types = list(_m(h, "ai_supported_types", ch, default=[]) or [])
        if self._has(ch, "visitor") and "visitor" not in ai_types:
            ai_types.append("visitor")
        info: dict[str, Any] = {
            "channel": ch,
            "name": _m(h, "camera_name", ch, default=f"Channel {ch}"),
            "model": _m(h, "camera_model", ch, default=""),
            "firmware": _m(h, "camera_sw_version", ch, default=""),
            "hardware": _m(h, "camera_hardware_version", ch, default=""),
            "online": _m(h, "camera_online", ch, default=True),
            "wifi": bool(_m(h, "wifi_connection", ch, default=False)),
            "caps": caps,
            "ai_types": ai_types,
            "presets": list((_safe(lambda: h.ptz_presets(ch, **self._lens_args(ch, "ptz_presets")), default={}) or {}).keys()),
            "patrols": list((_safe(lambda: h.ptz_patrols(ch, **self._lens_args(ch, "ptz_patrol")), default={}) or {}).keys()),
        }
        info["state"] = self._channel_state(ch, caps, info["ai_types"])
        if caps["zoom"]:
            zr = _m(h, "zoom_range", ch, default={}) or {}
            info["zoom_range"] = zr.get("zoom")
        return info

    def _channel_state(self, ch: int, caps: dict, ai_types: list[str]) -> dict:
        h = self.host
        state: dict[str, Any] = {
            "motion": bool(_m(h, "motion_detected", ch, default=False)),
            "ai": {t: self._ai_state(ch, t) for t in ai_types},
            "smart": self._smart_state(ch),
        }
        if caps.get("auto_track"):
            state["auto_track"] = _m(h, "auto_track_enabled", ch)
        if caps.get("ptz_guard"):
            state["guard"] = _safe(lambda: h.ptz_guard_enabled(ch, **self._lens_args(ch, "ptz_guard")))
        if caps.get("ir_lights"):
            state["ir"] = _m(h, "ir_enabled", ch)
        if caps.get("floodLight"):
            state["floodlight"] = _m(h, "whiteled_state", ch)
            state["floodlight_brightness"] = _m(h, "whiteled_brightness", ch)
        if caps.get("status_led"):
            state["status_led"] = _m(h, "status_led_enabled", ch)
        if caps.get("recording"):
            state["recording"] = _m(h, "recording_enabled", ch)
        if caps.get("manual_record"):
            state["manual_record"] = _m(h, "manual_record_enabled", ch)
        if caps.get("battery"):
            state["battery"] = _m(h, "battery_percentage", ch)
        return state

    def _ai_state(self, ch: int, kind: str, **lens) -> bool:
        if kind == "visitor":
            return bool(_m(self.host, "visitor_detected", ch, default=False))
        return bool(_safe(lambda: self.host.ai_detected(object_type=kind, channel=ch, **lens), default=False))

    def _smart_state(self, ch: int, lens: int | None = None) -> dict[str, dict]:
        """Smart detection zones as {"crossline:0": {"on": bool, "name": str}}; lens=None combines all lenses."""
        if hasattr(self.host, "demo_smart"):
            return self.host.demo_smart(ch)
        bc = getattr(self.host, "baichuan", None)
        if bc is None:
            return {}
        subs = [lens] if lens is not None else (_m(self.host, "sub_channels", ch, default=None) or [None])
        out: dict[str, dict] = {}
        for kind in _m(bc, "smart_type_list", ch, default=[]):
            if kind not in SMART_TYPES:
                continue
            for zone in _m(bc, "smart_location_list", ch, kind, default=[]):
                targets = {"state", *_m(bc, "smart_ai_type_list", ch, kind, zone, default=[])}
                on = any(_m(bc, "smart_ai_state", ch, kind, zone, t, sub, default=False) for t in targets for sub in subs)
                out[f"{kind}:{zone}"] = {"on": on, "name": _m(bc, "smart_ai_name", ch, kind, zone, default="") or ""}
        return out

    def _lens_state(self, ch: int, lens: int, state: dict) -> dict:
        """The camera's state with only the motion and detections that this lens reported."""
        h = self.host
        ai = {}
        for kind, on in state["ai"].items():
            if self._lenses_with(ch, f"ai_{kind}"):
                on = _m(h, "supported", ch, f"ai_{kind}", lens, default=False) and self._ai_state(ch, kind, sub_channel=lens)
            elif lens != WIDE:
                on = False  # known only for the camera as a whole, so show it once
            ai[kind] = bool(on)
        return dict(state, motion=bool(_m(h, "motion_detected", ch, lens, default=False)), ai=ai, smart=self._smart_state(ch, lens))

    async def refresh(self, full: bool = False) -> dict:
        """Poll motion/AI state; with full=True also refresh all settings.

        Raises when the device can't be reached (see is_unreachable). After an outage this also logs in
        again, and the event push restores itself.
        """
        h = self.host
        if full or not h.channels:  # without cameras the motion poll below doesn't contact the device
            async with asyncio.timeout(STATES_TIMEOUT):
                await h.get_states()
        async with asyncio.timeout(MOTION_TIMEOUT):
            if getattr(h, "baichuan_only", False) and not h.is_battery:
                await h.baichuan.send(cmd_id=BC_KEEPALIVE)  # the motion poll hides timeouts on these devices
            try:
                await h.get_motion_state_all_ch()
            except Exception as exc:  # noqa: BLE001
                if is_unreachable(exc):
                    raise
                _LOG.debug("Motion poll failed: %s", exc)
        return self._device_summary()

    def _unknown_cameras(self) -> list[int]:
        """Online channels that didn't answer yet when we connected, e.g. because the NVR was still starting.

        reolink_aio reads a camera's features only while connecting, so these need a new connection.
        """
        h = self.host
        if not _safe(lambda: h.is_nvr, default=False):
            return []
        answered = getattr(h, "_channel_online_check", {})
        known = {ch for ch in h.channels if answered.get(ch, True)} | set(getattr(h, "_other_brand_channels", ()))
        return sorted(ch for ch, on in getattr(h, "_channel_online", {}).items() if on and ch not in known)

    async def snapshot(self, ch: int, stream: str = "main") -> Optional[bytes]:
        ch, prefix = split_channel(ch)
        stream = prefix + stream
        return await self.host.get_snapshot(ch, stream=stream)

    def _baichuan_access(self) -> Any:
        """The login for video over port 9000, or None if the device doesn't answer there."""
        bc = getattr(self.host, "baichuan", None)
        if bc is None or bc.connection_type != ConnectionEnum.tcp:
            return None
        if self._bc_access is None:
            from reolink_desktop.bcstream import BaichuanAccess

            self._bc_access = BaichuanAccess(self.host.host, bc.port, self.cfg.username, self.cfg.password)
        return self._bc_access

    def lens_candidates(self, ch: int) -> dict[str, dict[str, Any]]:
        """The ways to ask for the tracking lens of a camera over Baichuan: quality -> name -> BaichuanSource."""
        from reolink_desktop.bcstream import LENS_STREAMS, BaichuanSource

        access = self._baichuan_access()
        if access is None:
            return {}
        return {quality: {name: BaichuanSource(access, ch, name) for name in names} for quality, names in LENS_STREAMS.items()}

    async def live_sources(self, ch: int, stream: str = "main", native: bool = True, lens: str | None = None) -> list:
        """What to play for live view, in the order to try: BaichuanSource (if native is True) and URLs.

        Only HD video goes over Baichuan, because that is what some NVRs damage over RTSP. The tracking lens
        uses it for both qualities, but only when "lens" (a name in LENS_STREAMS) says how to ask for it: devices
        differ, and could send the wide lens instead.
        """
        sources: list = []
        real, prefix = split_channel(ch)
        access = self._baichuan_access() if native and (lens if prefix else stream == "main") else None
        if access is not None:
            from reolink_desktop.bcstream import LENS_STREAMS, BaichuanSource

            if not prefix:
                sources.append(BaichuanSource(access, real))
            elif lens in LENS_STREAMS[stream]:
                sources.append(BaichuanSource(access, real, lens))
        try:
            urls = await self.rtsp_url(ch, stream)
        except Exception as exc:  # noqa: BLE001
            if not sources:
                raise
            _LOG.debug("No RTSP address to fall back to: %s", exc)
            urls = None
        return sources + ([urls] if isinstance(urls, str) else list(urls or []))

    async def rtsp_url(self, ch: int, stream: str = "main") -> Optional[str | list[str]]:
        """Live stream URL, or a list of URLs to try in order.

        Usually RTSP. The tracking lens sub stream is not offered over RTSP, so it gets FLV over the
        device's own protocol, then FLV over plain HTTP (FFmpeg's HTTPS can fail against the device's
        TLS), then RTMP. If all of these are switched off, its HD stream over RTSP still beats snapshots.
        """
        ch, prefix = split_channel(ch)
        stream = prefix + stream
        if stream == "autotrack_sub" and hasattr(self.host, "get_flv_stream_source"):
            urls: list[str] = []
            flv = self.host.get_flv_stream_source(ch, stream=stream)
            if flv:
                urls.append(flv)
                if flv.startswith("https://"):
                    rest = flv[len("https://"):]
                    netloc, _, path = rest.partition("/")
                    hostname = netloc.rsplit(":", 1)[0] if not netloc.endswith("]") else netloc
                    urls.append(f"http://{hostname}/{path}")
            if hasattr(self.host, "get_rtmp_stream_source"):
                try:
                    rtmp = self.host.get_rtmp_stream_source(ch, stream=stream)
                except Exception:  # noqa: BLE001
                    rtmp = None
                if rtmp:
                    urls.append(rtmp)
            try:
                hd = await self.host.get_rtsp_stream_source(ch, stream="autotrack_main")
            except Exception:  # noqa: BLE001
                hd = None
            if hd:
                urls.append(hd)
            return urls or None
        return await self.host.get_rtsp_stream_source(ch, stream=stream)

    # ---- controls ---------------------------------------------------------
    async def set_ir(self, ch: int, on: bool) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_ir_lights(ch, on)

    async def set_floodlight(self, ch: int, on: bool | None = None, brightness: int | None = None) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_whiteled(ch, state=on, brightness=brightness)

    async def set_status_led(self, ch: int, on: bool) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_status_led(ch, on)

    async def set_recording(self, ch: int, on: bool) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_recording(ch, on)

    async def set_manual_record(self, ch: int, on: bool) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_manual_record(ch, on)

    async def siren(self, ch: int, seconds: int = 2) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_siren(ch, True, seconds)

    async def ptz(self, ch: int, command: str, speed: int | None = None) -> None:
        real, _ = split_channel(ch)
        cap = "pan_tilt" if self._has(real, "pan_tilt") else "zoom_basic"
        await self.host.set_ptz_command(real, command=command, speed=speed, **self._lens_args(real, cap, ch))

    async def ptz_preset(self, ch: int, preset: str) -> None:
        real, _ = split_channel(ch)
        await self.host.set_ptz_command(real, preset=preset, **self._lens_args(real, "ptz_presets"))

    async def ptz_patrol(self, ch: int, on: bool) -> None:
        real, _ = split_channel(ch)
        await self.host.ctrl_ptz_patrol(real, on, **self._lens_args(real, "ptz_patrol"))

    async def set_auto_track(self, ch: int, on: bool) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_auto_tracking(ch, enable=on)

    def _guard_has_position(self, ch: int) -> bool:
        if hasattr(self.host, "demo_guard_pos"):
            return self.host.demo_guard_pos(ch)
        lens = self._lens_args(ch, "ptz_guard").get("sub_channel")
        return self.host._ptz_guard_settings.get(ch, {}).get(lens, {}).get("bexistPos") == 1

    async def set_guard(self, ch: int, on: bool) -> None:
        """Return to the home position by itself. The current position becomes home if none was saved yet."""
        ch, _ = split_channel(ch)
        command = "setPos" if on and not self._guard_has_position(ch) else None
        await self.host.set_ptz_guard(ch, command=command, enable=on, **self._lens_args(ch, "ptz_guard"))

    async def guard_save(self, ch: int) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_ptz_guard(ch, command="setPos", **self._lens_args(ch, "ptz_guard"))

    async def guard_go(self, ch: int) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_ptz_guard(ch, command="toPos", **self._lens_args(ch, "ptz_guard"))

    async def set_zoom(self, ch: int, value: int) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_zoom(ch, value)

    # ---- device health ----------------------------------------------------
    async def health(self) -> dict:
        h = self.host
        if _m(h, "supported", None, "hdd", default=False):
            try:
                await h.get_state("GetHddInfo")
            except Exception as exc:  # noqa: BLE001
                _LOG.debug("Could not refresh disk info: %s", exc)
        info = _safe(lambda: h.hdd_info, default=[]) or []
        disks = [
            {
                "type": _m(h, "hdd_type", i, default=""),
                "used": _m(h, "hdd_storage", i),
                "ok": bool(_m(h, "hdd_available", i, default=False)),
                "capacity_mb": disk.get("capacity") or 0,
            }
            for i, disk in enumerate(info)
        ]
        return {"disks": disks, "can_reboot": bool(_m(h, "supported", None, "reboot", default=False))}

    async def reboot(self, ch: int | None = None) -> None:
        if ch is not None:
            ch, _ = split_channel(ch)
        await self.host.reboot(ch)

    async def check_firmware(self) -> list[dict]:
        """Ask the device and reolink.com for new firmware. Returns only what has an update."""
        h = self.host
        found = await h.check_new_firmware()
        out = []
        for ch, new in found.items():
            if not new:
                continue
            if isinstance(new, str):  # the device knows of an update, but not which files belong to it
                version, notes, files = new, "", False
            else:
                version, notes, files = new.version_string, new.release_notes, bool(new.download_url)
            online = ch is None and _safe(lambda: h._new_online_firmware == 1, default=False)
            out.append(
                {
                    "channel": ch,
                    "name": _m(h, "camera_name", ch, default="") or "This device",
                    "current": _m(h, "camera_sw_version", ch, default=""),
                    "version": version,
                    "notes": notes,
                    "can_install": bool(_m(h, "supported", ch, "update", default=False)) and (files or online),
                }
            )
        return out

    async def install_firmware(self, ch: int | None) -> None:
        await self.host.update_firmware(ch)

    async def firmware_progress(self, ch: int | None) -> int:
        return _m(self.host, "sw_upload_progress", ch, default=0)

    # ---- playback ---------------------------------------------------------
    async def recording_days(self, ch: int, year: int, month: int, stream: str = "sub") -> list[dt.date]:
        """Days in the given month that have recordings."""
        ch, prefix = split_channel(ch)
        stream = prefix + stream
        start = dt.datetime(year, month, 1)
        end = (start + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(seconds=1)
        statuses, _ = await self.host.request_vod_files(ch, start, end, status_only=True, stream=stream)
        days: set[dt.date] = set()
        for status in statuses:
            days.update(d for d in status if d.year == year and d.month == month)
        return sorted(days)

    async def recordings(self, ch: int, day: dt.date, stream: str = "main") -> list[dict]:
        ch, prefix = split_channel(ch)
        stream = prefix + stream
        start = dt.datetime.combine(day, dt.time.min)
        end = dt.datetime.combine(day, dt.time.max).replace(microsecond=0)
        _, files = await self.host.request_vod_files(ch, start, end, stream=stream)
        out = []
        for f in files:
            out.append(
                {
                    "file_name": f.file_name,
                    "start": f.start_time,
                    "end": f.end_time,
                    "start_id": f.start_time_id,
                    "end_id": f.end_time_id,
                    "size": _safe(lambda: f.size, default=0),
                    "triggers": trigger_names(f),
                    "events": [],
                    "stream": stream,
                }
            )
        attach_events(out, await self._event_times(ch, start, end, stream))
        out.sort(key=lambda r: r["start"], reverse=True)
        return out

    async def day_events(self, ch: int, day: dt.date) -> list[dict]:
        """Everything a camera detected on a day, see feed_events()."""
        return feed_events(await self.recordings(ch, day), day)

    async def _event_times(self, ch: int, start: dt.datetime, end: dt.datetime, stream: str) -> list[dict]:
        """When each detection happened, or [] if the device can't tell.

        A recording's own triggers cover the whole file, which is an hour or so with continuous recording.
        """
        baichuan = getattr(self.host, "baichuan", None)
        if baichuan is None or not _m(self.host, "supported", None, "replay_trigger", default=False):
            return []
        try:
            _, by_trigger = await baichuan.search_vod_type(ch, start, end, stream)
            # an event with several triggers is listed once under each of them
            found = {id(f): f for files in by_trigger.values() for f in files}
            return [{"start": f.start_time, "end": f.end_time, "triggers": trigger_names(f)} for f in found.values()]
        except Exception as err:  # noqa: BLE001
            _LOG.debug("Could not get event times: %s", err)
            return []

    def _baichuan_ok(self) -> bool:
        return getattr(self.host, "baichuan", None) is not None and find_ffmpeg() is not None

    async def vod_url(self, ch: int, clip: dict, method: str = "auto") -> str:
        """Return a URL Qt's media player can play for a recording.

        auto: download through the Baichuan protocol and serve it locally as HLS (most reliable).
        FLV / Playback / RTMP: the device's own HTTP/RTMP playback URLs.
        """
        ch, _ = split_channel(ch)  # clip['stream'] already carries the lens prefix
        if method == "auto" and self._baichuan_ok():
            files = self.host.baichuan.stream_hls(ch, clip["start"], clip["end"], clip["stream"], find_ffmpeg())
            return await HLS.start(files)
        if method == "auto":
            method = "Playback" if clip["file_name"].lower().endswith(".mp4") and not self.host.is_nvr else "FLV"
        await HLS.stop()
        _, url = await self.host.get_vod_source(ch, clip["file_name"], clip["stream"], VodRequestType(method))
        return url

    async def stop_playback(self) -> None:
        await HLS.stop()

    async def download(self, ch: int, clip: dict, target: Path, progress: Callable[[int, int], None] | None = None) -> Path:
        """Save a recording as MP4. Uses Baichuan + ffmpeg when possible, else the HTTP download API."""
        ch, _ = split_channel(ch)  # clip['stream'] already carries the lens prefix
        if self._baichuan_ok():
            await HLS.stop()  # the device allows one recording download at a time
            done = 0
            total = 0
            with open(target, "wb") as fh:
                async for part in self.host.baichuan.stream_mp4(ch, clip["start"], clip["end"], clip["stream"], find_ffmpeg()):
                    fh.write(part)
                    done += len(part)
                    if progress:
                        progress(done, total)
            return target
        dl = await self.host.download_vod(
            clip["file_name"],
            start_time=clip["start_id"],
            end_time=clip["end_id"],
            channel=ch,
            stream=clip["stream"],
        )
        done = 0
        try:
            with open(target, "wb") as fh:
                async for chunk in dl.stream.iter_chunked(256 * 1024):
                    fh.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, dl.length)
        finally:
            dl.close()
        return target

    async def export(self, ch: int, clips: list[dict], start: dt.datetime, end: dt.datetime, target: Path,
                     progress: Callable[[int, int], None] | None = None) -> float:
        """Save start..end as one MP4, also across recordings. Returns the length of the video in seconds."""
        if not self._baichuan_ok():
            raise RuntimeError("Exporting a range is not available for this device")
        ch, _ = split_channel(ch)  # clip['stream'] already carries the lens prefix
        await HLS.stop()  # the device allows one recording download at a time
        return await export_range(self.host.baichuan, ch, clips, start, end, target, find_ffmpeg(), progress)

    # ---- camera settings ----------------------------------------------------------
    SETTING_CAPS = [
        "isp_bright", "isp_contrast", "isp_satruation", "isp_sharpen", "isp_hue", "dayNight", "HDR",
        "md_sensitivity", "ai_sensitivity", "post_rec_time", "recording", "ir_lights", "floodLight", "status_led",
        "privacy_mask", "auto_track", "auto_track_method", "auto_track_disappear_time", "auto_track_stop_time",
        "auto_track_limit", "ptz_guard",
    ]

    async def get_settings(self, ch: int) -> dict:
        ch, _ = split_channel(ch)
        h = self.host
        caps = {c: self._has(ch, c) for c in self.SETTING_CAPS}
        methods = _safe(lambda: h._auto_track_range[ch]["aiTrack"], default=[]) or []
        guard = self._lens_args(ch, "ptz_guard")
        position = self._lens_args(ch, "ptz_pan_position")
        ai_types = _m(h, "ai_supported_types", ch, default=[]) or []
        md = getattr(h, "_md_alarm_settings", {}).get(ch, {}) if not hasattr(h, "demo_md") else h.demo_md
        scope = md.get("scope") if isinstance(md, dict) else None
        return {
            "caps": caps,
            "name": _m(h, "camera_name", ch, default=""),
            "image": {
                "bright": _m(h, "image_brightness", ch),
                "contrast": _m(h, "image_contrast", ch),
                "saturation": _m(h, "image_saturation", ch),
                "sharpen": _m(h, "image_sharpness", ch),
                "hue": _m(h, "image_hue", ch),
            },
            "daynight": _m(h, "daynight_state", ch),
            "hdr": _m(h, "HDR_state", ch),
            "md_sensitivity": _m(h, "md_sensitivity", ch),
            "ai_sensitivity": {t: _m(h, "ai_sensitivity", ch, t) for t in ai_types} if caps["ai_sensitivity"] else {},
            "post_rec": _m(h, "post_recording_time", ch),
            "post_rec_list": _m(h, "post_recording_time_list", ch, default=[]) or [],
            "recording": _m(h, "recording_enabled", ch),
            "ir": _m(h, "ir_enabled", ch),
            "status_led": _m(h, "status_led_enabled", ch),
            "privacy_mask": _safe(lambda: h.privacy_mask_enabled(ch, **self._lens_args(ch, "privacy_mask"))),
            "can_reboot": bool(_m(h, "supported", ch, "reboot", default=False)),
            "track": {
                "enable": _m(h, "auto_track_enabled", ch),
                "method": _m(h, "auto_track_method", ch),
                "disappear_time": _m(h, "auto_track_disappear_time", ch),
                "stop_time": _m(h, "auto_track_stop_time", ch),
                "left": _m(h, "auto_track_limit_left", ch),
                "right": _m(h, "auto_track_limit_right", ch),
            },
            "track_methods": {v: TRACK_METHODS[v] for v in methods if v in TRACK_METHODS} if isinstance(methods, list) else {},
            "pan_position": _safe(lambda: h.ptz_pan_position(ch, **position)),
            "guard_time": _safe(lambda: h.ptz_guard_time(ch, **guard)),
            "floodlight_mode": _m(h, "whiteled_mode", ch),
            "floodlight_modes": _m(h, "whiteled_mode_list", ch, default=[]) or [],
            "zone": dict(scope) if isinstance(scope, dict) and scope.get("table") else None,
        }

    async def pan_position(self, ch: int) -> Optional[int]:
        """Where the camera points right now; the regular refresh can be half a minute behind."""
        ch, _ = split_channel(ch)
        lens = self._lens_args(ch, "ptz_pan_position")
        bc = getattr(self.host, "baichuan", None)
        if bc is not None:
            await bc.get_ptz_position(ch, **lens)
        return self.host.ptz_pan_position(ch, **lens)

    async def apply_settings(self, ch: int, changes: dict) -> list[str]:
        """Apply changed settings one by one; returns the names of settings that failed."""
        ch, _ = split_channel(ch)
        h = self.host
        failed: list[str] = []

        async def attempt(label: str, coro) -> None:
            try:
                await coro
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("Setting %s failed: %s", label, exc)
                failed.append(f"{label} ({exc})")

        if "name" in changes:
            await attempt("name", self._set_name(ch, changes["name"]))
        if "image" in changes:
            await attempt("image", h.set_image(ch, **changes["image"]))
        if "daynight" in changes:
            await attempt("day/night", h.set_daynight(ch, changes["daynight"]))
        if "hdr" in changes:
            await attempt("HDR", h.set_HDR(ch, changes["hdr"]))
        if "md_sensitivity" in changes:
            await attempt("motion sensitivity", h.set_md_sensitivity(ch, changes["md_sensitivity"]))
        for ai_type, value in changes.get("ai_sensitivity", {}).items():
            await attempt(f"{ai_type} sensitivity", h.set_ai_sensitivity(ch, value, ai_type))
        if "post_rec" in changes:
            await attempt("post-recording time", h.set_post_recording_time(ch, changes["post_rec"]))
        if "recording" in changes:
            await attempt("recording", h.set_recording(ch, changes["recording"]))
        if "schedule" in changes:
            await attempt("recording schedule", self._set_schedule(ch, changes["schedule"]))
        if "ir" in changes:
            await attempt("infrared", h.set_ir_lights(ch, changes["ir"]))
        if "status_led" in changes:
            await attempt("status LED", h.set_status_led(ch, changes["status_led"]))
        if "privacy_mask" in changes:
            await attempt("privacy mask", h.set_privacy_mask(ch, changes["privacy_mask"], **self._lens_args(ch, "privacy_mask")))
        if "floodlight_mode" in changes:
            await attempt("floodlight mode", h.set_whiteled(ch, mode=changes["floodlight_mode"]))
        track = changes.get("track", {})
        main = {k: track[k] for k in ("enable", "method", "disappear_time", "stop_time") if k in track}
        if main:
            await attempt("auto-tracking", h.set_auto_tracking(ch, **main))
        limits = {k: track[k] for k in ("left", "right") if k in track}
        if limits:
            await attempt("tracking limits", h.set_auto_track_limit(ch, **limits))
        if "guard_time" in changes:
            await attempt("home position delay", h.set_ptz_guard(ch, time=changes["guard_time"], **self._lens_args(ch, "ptz_guard")))
        if "zone" in changes:
            await attempt("motion zone", self._set_zone(ch, changes["zone"]))
        try:
            await h.get_states()
        except Exception:  # noqa: BLE001
            pass
        return failed

    async def get_schedule(self, ch: int) -> dict[str, str]:
        """The weekly recording schedule per recording type (see schedule.py), or {} if it can't be edited."""
        ch, _ = split_channel(ch)
        if hasattr(self.host, "demo_schedule"):
            return dict(self.host.demo_schedule[ch])
        bc = getattr(self.host, "baichuan", None)
        if bc is None:
            return {}
        return schedule.read_tables(await bc.send(cmd_id=schedule.GET_CMD, channel=ch))

    async def _set_schedule(self, ch: int, tables: dict[str, str]) -> None:
        h = self.host
        if hasattr(h, "demo_schedule"):
            h.demo_schedule[ch].update(tables)
            return
        # start from the device's current settings, so everything else in them stays as it is
        current = await h.baichuan.send(cmd_id=schedule.GET_CMD, channel=ch)
        await h.baichuan.send(cmd_id=schedule.SET_CMD, channel=ch, body=schedule.replace_tables(current, tables))
        saved = await self.get_schedule(ch)
        if any(saved.get(kind) != table for kind, table in tables.items()):
            raise RuntimeError("the device did not keep the new schedule")

    async def _set_name(self, ch: int, name: str) -> None:
        h = self.host
        if hasattr(h, "demo_set_name"):
            h.demo_set_name(ch, name)
            return
        await h.get_state("GetOsd")
        osd = h._osd_settings.get(ch)
        if not osd or "Osd" not in osd:
            raise RuntimeError("renaming is not supported by this device")
        body = [{"cmd": "SetOsd", "action": 0, "param": osd}]
        body[0]["param"]["Osd"]["osdChannel"]["name"] = name[:31]
        await h.send_setting(body)

    async def _set_zone(self, ch: int, scope: dict) -> None:
        """Write the motion detection area (grid of cells as a '0'/'1' table string)."""
        h = self.host
        if hasattr(h, "demo_md"):
            h.demo_md["scope"] = scope
            return
        if h.api_version("GetMdAlarm") >= 1:
            body = [{"cmd": "SetMdAlarm", "action": 0, "param": {"MdAlarm": {"channel": ch, "scope": scope}}}]
        else:
            alarm = dict(h._md_alarm_settings[ch])
            alarm["scope"] = scope
            body = [{"cmd": "SetAlarm", "action": 0, "param": {"Alarm": alarm}}]
        await h.send_setting(body)

    async def past_snapshot(self, ch: int, when: dt.datetime, stream: str = "sub") -> Optional[bytes]:
        """A still frame from the recording of a channel at a moment in the past (for synced playback)."""
        ch, prefix = split_channel(ch)
        bc = getattr(self.host, "baichuan", None)
        if bc is not None and find_ffmpeg():
            return await bc.snapshot_past(ch, when, prefix + stream, find_ffmpeg())
        if hasattr(self.host, "snapshot_past"):
            return await self.host.snapshot_past(ch, when, prefix + stream)
        return None
