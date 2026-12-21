"""Thin async service around reolink_aio.Host.

Every public coroutine returns plain Python data (dicts, bytes) so the GUI
thread never reads Host internals while the asyncio thread is mutating them.
"""
from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from reolink_aio.api import Host
from reolink_aio.enums import VodRequestType

from reolink_desktop.config import DeviceConfig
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
]

# A dual-lens camera (e.g. TrackMix on an NVR) is shown as two channels. The tracking lens gets a
# virtual channel number LENS_OFFSET + channel; its streams are the "autotrack_*" streams of the real channel.
LENS_OFFSET = 100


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
        await self.host.get_host_data()
        await self.host.get_states()
        await self._subscribe_push()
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
                wide = dict(info, name=f"{info['name']} (Wide)", lens="wide", base=ch)
                tele = dict(info, channel=ch + LENS_OFFSET, name=f"{info['name']} (Tracking)", lens="tracking", base=ch)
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
        }

    def _channel_summary(self, ch: int) -> dict:
        h = self.host
        caps = {c: bool(_m(h, "supported", ch, c, default=False)) for c in CAPABILITIES}
        info: dict[str, Any] = {
            "channel": ch,
            "name": _m(h, "camera_name", ch, default=f"Channel {ch}"),
            "model": _m(h, "camera_model", ch, default=""),
            "firmware": _m(h, "camera_sw_version", ch, default=""),
            "hardware": _m(h, "camera_hardware_version", ch, default=""),
            "online": _m(h, "camera_online", ch, default=True),
            "wifi": bool(_m(h, "wifi_connection", ch, default=False)),
            "caps": caps,
            "ai_types": _m(h, "ai_supported_types", ch, default=[]) or [],
            "presets": list((_m(h, "ptz_presets", ch, default={}) or {}).keys()),
            "patrols": list((_m(h, "ptz_patrols", ch, default={}) or {}).keys()),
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
            "ai": {t: bool(_safe(lambda t=t: h.ai_detected(object_type=t, channel=ch), default=False)) for t in ai_types},
        }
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

    async def refresh(self, full: bool = False) -> dict:
        """Poll motion/AI state; with full=True also refresh all settings."""
        if full:
            await self.host.get_states()
        try:
            await self.host.get_motion_state_all_ch()
        except Exception as exc:  # noqa: BLE001
            _LOG.debug("Motion poll failed: %s", exc)
        return self._device_summary()

    async def snapshot(self, ch: int, stream: str = "main") -> Optional[bytes]:
        ch, prefix = split_channel(ch)
        stream = prefix + stream
        return await self.host.get_snapshot(ch, stream=stream)

    async def rtsp_url(self, ch: int, stream: str = "main") -> Optional[str | list[str]]:
        """Live stream URL, or a list of URLs to try in order.

        Usually RTSP. The tracking lens sub stream is not offered over RTSP, so it gets FLV over the
        device's own protocol, then FLV over plain HTTP (FFmpeg's HTTPS can fail against the device's
        TLS), then RTMP.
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
        ch, _ = split_channel(ch)
        await self.host.set_ptz_command(ch, command=command, speed=speed)

    async def ptz_preset(self, ch: int, preset: str) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_ptz_command(ch, preset=preset)

    async def ptz_patrol(self, ch: int, on: bool) -> None:
        ch, _ = split_channel(ch)
        await self.host.ctrl_ptz_patrol(ch, on)

    async def set_zoom(self, ch: int, value: int) -> None:
        ch, _ = split_channel(ch)
        await self.host.set_zoom(ch, value)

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

    # ---- camera settings ----------------------------------------------------------
    SETTING_CAPS = [
        "isp_bright", "isp_contrast", "isp_satruation", "isp_sharpen", "isp_hue", "dayNight", "HDR",
        "md_sensitivity", "ai_sensitivity", "post_rec_time", "recording", "ir_lights", "floodLight", "status_led",
        "privacy_mask",
    ]

    async def get_settings(self, ch: int) -> dict:
        ch, _ = split_channel(ch)
        h = self.host
        caps = {c: bool(_m(h, "supported", ch, c, default=False)) for c in self.SETTING_CAPS}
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
            "privacy_mask": _m(h, "privacy_mask_enabled", ch),
            "floodlight_mode": _m(h, "whiteled_mode", ch),
            "floodlight_modes": _m(h, "whiteled_mode_list", ch, default=[]) or [],
            "zone": dict(scope) if isinstance(scope, dict) and scope.get("table") else None,
        }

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
        if "ir" in changes:
            await attempt("infrared", h.set_ir_lights(ch, changes["ir"]))
        if "status_led" in changes:
            await attempt("status LED", h.set_status_led(ch, changes["status_led"]))
        if "privacy_mask" in changes:
            await attempt("privacy mask", h.set_privacy_mask(ch, changes["privacy_mask"]))
        if "floodlight_mode" in changes:
            await attempt("floodlight mode", h.set_whiteled(ch, mode=changes["floodlight_mode"]))
        if "zone" in changes:
            await attempt("motion zone", self._set_zone(ch, changes["zone"]))
        try:
            await h.get_states()
        except Exception:  # noqa: BLE001
            pass
        return failed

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
