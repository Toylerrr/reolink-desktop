"""A fake Host used by --demo so the app can be tried without a camera."""
from __future__ import annotations

import asyncio
import datetime
import math
import random
import time

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter

from reolink_desktop.boxes import Box, StreamStats
from reolink_desktop.camera import LENS_OFFSET


class DemoBoxClient:
    """Stands in for boxes.BoxClient: the "person" is the red ball."""

    def __init__(self, host, on_boxes) -> None:
        self.host = host
        self.on_boxes = on_boxes
        self._wanted: dict = {}
        self._task = None

    async def watch(self, wanted) -> None:
        self._wanted = wanted
        if wanted and self._task is None:
            self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        while self._wanted:
            for ch in self._wanted:
                if ch in self.host.demo_ball:
                    self.on_boxes(ch, [Box(*self.host.demo_ball[ch], 0.87, "people")])
            await asyncio.sleep(0.2)
        self._task = None

    async def check(self, ch):
        await asyncio.sleep(0.5)
        return {"sub": StreamStats(frames=60, with_ai=60, boxes=60), "main": StreamStats(frames=60)}

    async def close(self) -> None:
        self._wanted = {}


class DemoHost:
    def __init__(self) -> None:
        self.demo_ball: dict[int, tuple[float, float, float, float]] = {}  # where it was drawn last, per channel
        self.channels = [0, 1]
        self.nvr_name = "Demo NVR"
        self.model = "RLN8-410 (demo)"
        self.hardware_version = "H3MB18"
        self.sw_version = "v3.3.0.226"
        self.mac_address = "EC:71:DB:00:00:00"
        self.is_nvr = True
        self.num_channels = 2
        self.rtsp_port = 554
        self._names = {0: "Front Door", 1: "Driveway PTZ"}
        self._caps = {
            0: {"ir_lights", "floodLight", "status_led", "siren_play", "recording", "privacy_mask", "visitor"},
            1: {"ir_lights", "pan_tilt", "zoom_basic", "ptz", "ptz_speed", "ptz_presets", "ptz_patrol", "recording", "manual_record", "autotrack_stream", "auto_track", "auto_track_method",
                "auto_track_disappear_time", "auto_track_stop_time", "auto_track_limit", "ptz_guard"},
            None: {"hdd", "reboot", "update"},
        }
        self._state = {
            0: {"ir": True, "fl": False, "flb": 80, "led": True, "rec": True},
            1: {"ir": True, "rec": True, "man": False},
        }
        self._pan = {0: 0.0, 1: 0.0}
        self._move = {0: 0, 1: 0}
        self.demo_md = {"scope": {"cols": 80, "rows": 45, "table": "1" * 80 * 45}}
        self._image = {"bright": 128, "contrast": 128, "saturation": 128, "sharpen": 128, "hue": 128}
        for ch in (0, 1):
            self._caps[ch] |= {"isp_bright", "isp_contrast", "isp_satruation", "isp_sharpen", "isp_hue", "dayNight", "md_sensitivity", "ai_sensitivity", "post_rec_time"}
        self._motion = {0: False, 1: False}
        self._visitor = False
        self._track = {"enable": True, "method": 4, "disappear_time": 20, "stop_time": 10, "left": -1, "right": -1}
        self._guard = {"enable": False, "pos": False, "time": 60}

    def demo_box_client(self, on_boxes):
        return DemoBoxClient(self, on_boxes)

    # properties / getters used by CameraService
    def serial(self, ch=None):
        return "DEMO0000001"

    def supported(self, ch, cap):
        return cap in self._caps.get(ch, set())

    def camera_name(self, ch):
        return self._names.get(ch, self.nvr_name)

    def camera_model(self, ch):
        return ["RLC-811A", "RLC-823A"][ch]

    def camera_sw_version(self, ch):
        return "v3.1.0.2368"

    def camera_hardware_version(self, ch):
        return "IPC_523SD8"

    def camera_online(self, ch):
        return True

    def ai_supported_types(self, ch):
        return ["people", "vehicle", "dog_cat"]

    def ai_detected(self, object_type, channel):
        return self._motion[channel] and object_type == "people"

    def motion_detected(self, ch):
        return self._motion[ch]

    def visitor_detected(self, ch):
        return ch == 0 and self._visitor

    def demo_smart(self, ch):
        return {"crossline:0": {"on": self._motion[ch], "name": "Gate"}} if ch == 1 else {}

    # auto-tracking and home position
    _auto_track_range = {1: {"aiTrack": [0, 2, 3, 4]}}

    def auto_track_enabled(self, ch):
        return self._track["enable"]

    def auto_track_method(self, ch):
        return self._track["method"]

    def auto_track_disappear_time(self, ch):
        return self._track["disappear_time"]

    def auto_track_stop_time(self, ch):
        return self._track["stop_time"]

    def auto_track_limit_left(self, ch):
        return self._track["left"]

    def auto_track_limit_right(self, ch):
        return self._track["right"]

    async def set_auto_tracking(self, ch, **changes):
        self._track.update(changes)

    async def set_auto_track_limit(self, ch, **changes):
        self._track.update(changes)

    def ptz_pan_position(self, ch):
        return 1200

    def ptz_guard_enabled(self, ch):
        return self._guard["enable"] and self._guard["pos"]

    def ptz_guard_time(self, ch):
        return self._guard["time"]

    def demo_guard_pos(self, ch):
        return self._guard["pos"]

    async def set_ptz_guard(self, ch, command=None, enable=None, time=None):
        if command == "setPos":
            self._guard["pos"] = True
        if enable is not None:
            self._guard["enable"] = enable
        if time is not None:
            self._guard["time"] = time

    # device health
    hdd_info = [{"capacity": 1907729, "size": 420000, "format": 1, "mount": 1, "storageType": 1}]

    def hdd_type(self, i):
        return "HDD"

    def hdd_storage(self, i):
        return 78.0

    def hdd_available(self, i):
        return True

    async def get_state(self, cmd):
        pass

    async def reboot(self, ch=None):
        pass

    async def check_new_firmware(self):
        return {None: False, 0: "v3.1.0.9999"}

    def ptz_presets(self, ch):
        return {"Gate": 1, "Garage": 2, "Street": 3} if ch == 1 else {}

    def ptz_patrols(self, ch):
        return {"Default": 0} if ch == 1 else {}

    def ir_enabled(self, ch):
        return self._state[ch].get("ir")

    def whiteled_state(self, ch):
        return self._state[ch].get("fl")

    def whiteled_brightness(self, ch):
        return self._state[ch].get("flb")

    def status_led_enabled(self, ch):
        return self._state[ch].get("led")

    def recording_enabled(self, ch):
        return self._state[ch].get("rec")

    def manual_record_enabled(self, ch):
        return self._state[ch].get("man")

    def demo_set_name(self, ch, name):
        self._names[ch] = name

    def image_brightness(self, ch):
        return self._image["bright"]

    def image_contrast(self, ch):
        return self._image["contrast"]

    def image_saturation(self, ch):
        return self._image["saturation"]

    def image_sharpness(self, ch):
        return self._image["sharpen"]

    def image_hue(self, ch):
        return self._image["hue"]

    def daynight_state(self, ch):
        return "Auto"

    def md_sensitivity(self, ch):
        return 41

    def ai_sensitivity(self, ch, t):
        return 60

    def post_recording_time(self, ch):
        return "1 Minute"

    def post_recording_time_list(self, ch):
        return ["15 Seconds", "30 Seconds", "1 Minute", "2 Minutes"]

    async def set_image(self, ch, **kw):
        self._image.update({k: v for k, v in kw.items() if v is not None})

    async def set_daynight(self, ch, v):
        pass

    async def set_md_sensitivity(self, ch, v):
        pass

    async def set_ai_sensitivity(self, ch, v, t):
        pass

    async def set_post_recording_time(self, ch, v):
        pass

    async def snapshot_past(self, ch, when, stream="sub"):
        await asyncio.sleep(0.2)
        return self._render(ch, stream, when.timestamp())

    # async API
    async def get_host_data(self):
        await asyncio.sleep(0.3)

    async def get_states(self):
        await asyncio.sleep(0.05)

    async def get_motion_state_all_ch(self):
        for ch in self.channels:
            self._motion[ch] = random.random() < 0.2
        self._visitor = random.random() < 0.05
        return True

    async def logout(self):
        pass

    async def get_snapshot(self, ch, stream="main"):
        await asyncio.sleep(0.05)
        self._pan[ch] += self._move[ch] * 0.15
        shown = ch + LENS_OFFSET if stream.startswith("autotrack") else ch
        return self._render(ch, stream, time.time(), shown)

    def _render(self, ch, stream, t, live=None):
        w, h = (1280, 720) if stream.endswith("main") else (640, 360)
        img = QImage(w, h, QImage.Format.Format_RGB32)
        p = QPainter(img)
        night = self._state[ch].get("ir") and int(t / 20) % 2
        sky = QColor(40, 40, 40) if night else QColor(90, 140, 200)
        p.fillRect(img.rect(), sky)
        p.fillRect(0, int(h * 0.65), w, h, QColor(60, 60, 60) if night else QColor(70, 120, 60))
        for i in range(8):
            x = int((i * 220 - self._pan[ch] * 50) % (w + 200)) - 100
            p.fillRect(x, int(h * 0.35), 120, int(h * 0.3), QColor(150, 110, 80) if not night else QColor(90, 90, 90))
        bx = int(w / 2 + math.sin(t) * w / 3)
        p.setBrush(QColor(230, 60, 60))
        p.drawEllipse(bx - 25, int(h * 0.7), 50, 50)
        if live is not None:
            self.demo_ball[live] = ((bx - 30) / w, (int(h * 0.7) - 5) / h, 60 / w, 60 / h)
        if self._state[ch].get("fl"):
            p.fillRect(img.rect(), QColor(255, 255, 200, 70))
        p.setPen(Qt.GlobalColor.white)
        p.setFont(QFont("Sans", int(h / 24)))
        lens = " (Tracking)" if stream.startswith("autotrack") else ""
        p.drawText(20, int(h / 12), f"{self._names[ch]}{lens}  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t))}  [DEMO]")
        p.end()
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        img.save(buf, "JPG", 80)
        return bytes(ba)

    async def get_rtsp_stream_source(self, ch, stream="main"):
        return None  # the demo only supports snapshot mode

    async def set_ir_lights(self, ch, on):
        self._state[ch]["ir"] = on

    async def set_whiteled(self, ch, state=None, brightness=None):
        if state is not None:
            self._state[ch]["fl"] = state
        if brightness is not None:
            self._state[ch]["flb"] = brightness

    def privacy_mask_enabled(self, ch, sub_channel=None):
        return self._state[ch].get("mask", False)

    async def set_privacy_mask(self, ch, enable, sub_channel=None):
        self._state[ch]["mask"] = enable

    async def set_status_led(self, ch, on):
        self._state[ch]["led"] = on

    async def set_recording(self, ch, on):
        self._state[ch]["rec"] = on

    async def set_manual_record(self, ch, on):
        self._state[ch]["man"] = on

    async def set_siren(self, ch, on, duration):
        pass

    async def set_ptz_command(self, ch, command=None, preset=None, speed=None):
        if preset is not None:
            self._pan[ch] = {"Gate": 0, "Garage": 10, "Street": 20}[preset]
            return
        self._move[ch] = {"Left": -1, "Right": 1, "LeftUp": -1, "LeftDown": -1, "RightUp": 1, "RightDown": 1}.get(command, 0)

    async def ctrl_ptz_patrol(self, ch, on):
        self._move[ch] = 1 if on else 0

    async def set_zoom(self, ch, value):
        pass

    # ---- playback (simulated) ------------------------------------------------
    async def request_vod_files(self, ch, start, end, status_only=False, stream=None, **_kw):
        from reolink_aio.typings import VOD_file, VOD_search_status

        await asyncio.sleep(0.2)
        today = datetime.date.today()
        if status_only:
            days = "".join(
                "1" if (d % 3 != 0 or d == today.day) and (start.year, start.month, d) <= (today.year, today.month, today.day) else "0"
                for d in range(1, 32)
            )
            return [VOD_search_status({"year": start.year, "mon": start.month, "table": days})], []
        rnd = random.Random(f"{ch}{start.date()}")
        files = []
        kinds = ["md", "md, people", "md, vehicle", "md, dog_cat", "md, people, vehicle"]
        t = datetime.datetime.combine(start.date(), datetime.time(6, 0))
        limit = min(end, datetime.datetime.now()) if start.date() == today else end
        while t < limit:
            t += datetime.timedelta(minutes=rnd.randint(8, 70))
            length = datetime.timedelta(seconds=rnd.randint(20, 240))
            if t + length > limit:
                break
            e = t + length

            def rt(x):
                return {"year": x.year, "mon": x.month, "day": x.day, "hour": x.hour, "min": x.minute, "sec": x.second}

            files.append(
                VOD_file(
                    {
                        "StartTime": rt(t),
                        "EndTime": rt(e),
                        "PlaybackTime": rt(t),
                        "size": str(rnd.randint(5, 80) * 1_000_000),
                        "type": stream or "main",
                        "name": f"demo/{ch}/{t:%Y%m%d%H%M%S}/{int(length.total_seconds())}",
                        "recordType": rnd.choice(kinds),
                    }
                )
            )
            t = e
        return [], files

    async def get_vod_source(self, ch, filename, stream=None, request_type=None):
        return "video/demo", f"demo://{filename}"

    async def download_vod(self, *args, **kwargs):
        raise RuntimeError("Downloads are not available for the demo device")
