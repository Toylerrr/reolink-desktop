"""Live decoding with PyAV: RTSP over TCP or Reolink's Baichuan protocol, low latency, automatic reconnect.

Qt's media player uses RTSP over UDP, which drops packets on busy networks (smeared or frozen
video). PyAV lets us force TCP and reconnect on our own terms. Frames are scaled to the tile size
in the decoder thread and handed to the GUI as QImages.
"""
from __future__ import annotations

import logging
import sys
import threading
from typing import Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

from reolink_desktop.bcstream import BaichuanReader, BaichuanSource

_LOG = logging.getLogger(__name__)

try:
    import av  # type: ignore

    AV_AVAILABLE = True
except Exception:  # noqa: BLE001
    av = None
    AV_AVAILABLE = False

RTSP_OPTIONS = {
    "rtsp_transport": "tcp",
    "fflags": "nobuffer",
    "flags": "low_delay",
    "timeout": "10000000",  # socket timeout, microseconds
    "max_delay": "500000",
}
# The first keyframe says all there is to know, so don't wait to measure the frame rate. No "nobuffer" here:
# it throws away what was read for the analysis, so the first picture would have to wait for the next keyframe.
BAICHUAN_OPTIONS = {"analyzeduration": "200000", "fpsprobesize": "0"}
GIVE_UP_AFTER = 3  # failed reconnects before trying another source for a stream that did work


# ---- hardware decoding ---------------------------------------------------------------------------------
# Tried in this order; anything the installed FFmpeg doesn't offer is skipped, and a type that fails
# once is not tried again this session (the stream falls back to the next one, then to the CPU).
HW_PREFERENCE = {
    "win32": ["d3d11va", "dxva2", "cuda", "qsv"],
    "linux": ["vaapi", "cuda", "qsv", "vdpau"],
    "darwin": ["videotoolbox"],
}
HW = {"enabled": True, "failed": set(), "active": None}  # active: last type that decoded a frame, or "cpu"


def hw_candidates() -> list[str]:
    if not AV_AVAILABLE or not HW["enabled"]:
        return []
    try:
        from av.codec.hwaccel import hwdevices_available

        available = set(hwdevices_available())
    except Exception:  # noqa: BLE001  (old PyAV without hwaccel support)
        return []
    order = HW_PREFERENCE.get(sys.platform, HW_PREFERENCE["linux"])
    return [t for t in order if t in available and t not in HW["failed"]]


def hw_status() -> str:
    if not AV_AVAILABLE:
        return "unavailable"
    if not HW["enabled"]:
        return "off (CPU)"
    if HW["active"]:
        return "CPU (no supported GPU decoder found)" if HW["active"] == "cpu" else HW["active"].upper()
    return "auto: " + (", ".join(hw_candidates()) or "no GPU decoders available, using CPU")


def grab_picture(source: BaichuanSource, stop: threading.Event) -> QImage:
    """The first picture of a stream, at most 1920 pixels wide. Blocks, so not for the GUI thread."""
    reader = source.open(stop)
    try:
        with av.open(reader, format="mpegts", options=BAICHUAN_OPTIONS) as container:
            for frame in container.decode(video=0):
                w = min(1920, frame.width // 2 * 2)
                h = max(2, frame.height * w // frame.width // 2 * 2)
                plane = frame.reformat(width=w, height=h, format="rgb24").planes[0]
                return QImage(bytes(plane), w, h, plane.line_size, QImage.Format.Format_RGB888).copy()
        raise reader.error or ValueError("No picture")
    except av.error.FFmpegError as exc:
        raise reader.error or exc
    finally:
        reader.close()


class AvStream(QObject):
    frame = Signal(QImage)
    first_frame = Signal()
    status = Signal(str)
    recording_changed = Signal(bool, str)  # recording?, file path or error text

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._stop: Optional[threading.Event] = None
        self._pending = False
        self.target = (1280, 720)
        self.source_name = ""  # where the picture comes from, for the tile menu
        self._rec_path: Optional[str] = None  # set from the GUI; the decoder thread opens/closes the file

    def start_recording(self, path: str) -> None:
        self._rec_path = path

    def stop_recording(self) -> None:
        self._rec_path = None

    @property
    def recording(self) -> bool:
        return self._rec_path is not None

    def play(self, url: str | list[str | BaichuanSource]) -> None:
        """Play a stream. Given several sources, try them in order and stay on the first that works."""
        self.stop()
        stop = threading.Event()
        self._stop = stop
        self._pending = False
        urls = [url] if isinstance(url, str) else [u for u in url if u]
        threading.Thread(target=self._run, args=(urls, stop), name="live-decoder", daemon=True).start()

    def stop(self) -> None:
        self.source_name = ""
        if self._stop is not None:
            self._stop.set()
            self._stop = None

    def set_target(self, width: int, height: int) -> None:
        self.target = (max(64, width), max(36, height))

    def frame_consumed(self) -> None:
        self._pending = False

    def _size_for(self, w: int, h: int) -> tuple[int, int]:
        tw, th = self.target
        scale = min(1.0, tw / w, th / h)
        return max(2, int(w * scale) // 2 * 2), max(2, int(h * scale) // 2 * 2)

    def _run(self, urls: list[str | BaichuanSource], stop: threading.Event) -> None:
        backoff = 1.0
        index = 0  # which URL is in use; moves on while none has produced a picture yet
        working = False
        misses = 0  # connections in a row without a picture
        seen_errors: set[str] = set()
        while not stop.is_set() and urls:
            url = urls[index]
            container = None
            reader: Optional[BaichuanReader] = None
            out = None
            hw_type = None
            first = True
            try:
                if isinstance(url, BaichuanSource):
                    reader = url.open(stop)
                container, hw_type = self._open(reader or url)
                vs = container.streams.video[0]
                if hw_type is None:
                    vs.codec_context.thread_type = "AUTO"
                for packet in container.demux(vs):
                    if stop.is_set():
                        break
                    frames = packet.decode()
                    out = self._record(packet, vs, out)
                    for frame in frames:
                        if self._pending:
                            continue  # GUI still busy with the previous frame: drop this one
                        w, h = self._size_for(frame.width, frame.height)
                        rgb = frame.reformat(width=w, height=h, format="rgb24")
                        plane = rgb.planes[0]
                        img = QImage(bytes(plane), w, h, plane.line_size, QImage.Format.Format_RGB888).copy()
                        self._pending = True
                        self.frame.emit(img)
                        if first:
                            first = False
                            working = True
                            misses = 0
                            backoff = 1.0
                            self.source_name = "Baichuan (port 9000)" if reader else str(url).partition("://")[0].upper()
                            HW["active"] = hw_type or "cpu"
                            self.first_frame.emit()
                if reader is not None and reader.error is not None:
                    raise reader.error
                if not stop.is_set():
                    self.status.emit("Stream ended, reconnecting…")
            except Exception as exc:  # noqa: BLE001
                if stop.is_set():
                    break
                # log each distinct error once per stream; the retries that follow go to the debug log
                text = f"{exc}"
                (_LOG.debug if text in seen_errors else _LOG.info)("Stream error: %s", text)
                seen_errors.add(text)
                if first:
                    misses += 1
                    if misses >= GIVE_UP_AFTER:
                        working = False
                lost = isinstance(url, BaichuanSource) and (reader is None or reader.error is not None)
                if hw_type and first and not lost:
                    # the GPU decoder never produced a picture: stop using it, retry straight away
                    _LOG.warning("Hardware decoding with %s failed (%s), falling back", hw_type, exc)
                    HW["failed"].add(hw_type)
                    backoff = 0.2
                elif first and not working and index + 1 < len(urls):
                    index += 1  # this URL never worked: try the next way of getting the stream
                    _LOG.info("Trying another stream source (%d of %d)", index + 1, len(urls))
                    backoff = 0.2
                elif first and not working:
                    index = 0
                self.status.emit("Reconnecting…")
            finally:
                out = self._close_recording(out)
                if container is not None:
                    try:
                        container.close()
                    except Exception:  # noqa: BLE001
                        pass
                if reader is not None:
                    reader.close()
            if stop.wait(backoff):
                break
            backoff = min(backoff * 2, 10.0)

    def _open(self, url: str | BaichuanReader):
        """Open the stream with the first GPU decoder that works, else on the CPU."""
        reader = url if isinstance(url, BaichuanReader) else None
        args = {"options": BAICHUAN_OPTIONS, "format": "mpegts"} if reader else {"options": RTSP_OPTIONS, "timeout": (15, 10)}
        for hw_type in hw_candidates():
            try:
                from av.codec.hwaccel import HWAccel

                container = av.open(
                    url, hwaccel=HWAccel(device_type=hw_type, allow_software_fallback=True), **args,
                )
            except Exception as exc:  # noqa: BLE001
                if reader is not None:
                    if reader.error is not None:
                        raise reader.error
                    reader.rewind()
                msg = str(exc).lower()
                if any(k in msg for k in ("connection", "timed out", "refused", "401", "404", "unauthorized", "input/output", "immediate exit")):
                    raise  # a network problem, not a GPU problem
                _LOG.warning("Hardware decoder %s unavailable (%s)", hw_type, exc)
                HW["failed"].add(hw_type)
                continue
            if reader is not None:
                reader.settled()
            if not getattr(container.streams.video[0].codec_context, "is_hwaccel", True):
                container.streams.video[0].codec_context.thread_type = "AUTO"
                return container, None
            return container, hw_type
        container = av.open(url, **args)
        if reader is not None:
            reader.settled()
        return container, None

    # ---- recording (runs on the decoder thread) ---------------------------------
    def _record(self, packet, vs, out):
        """Copy the compressed packets into an MP4 file (no re-encoding)."""
        path = self._rec_path
        if out is not None and (path is None or out[3] != path):
            out = self._close_recording(out)
        if path is None:
            return out
        if out is None:
            if not packet.is_keyframe or packet.dts is None:
                return None  # start the file on a keyframe
            try:
                container = av.open(path, mode="w")
                ostream = container.add_stream_from_template(vs)
            except Exception as exc:  # noqa: BLE001
                self._rec_path = None
                self.recording_changed.emit(False, f"Could not record: {exc}")
                return None
            out = [container, ostream, packet.dts, path]
            self.recording_changed.emit(True, path)
        container, ostream, base, _ = out
        if packet.dts is None or packet.pts is None:
            return out
        packet.pts -= base
        packet.dts -= base
        packet.stream = ostream
        try:
            container.mux(packet)
        except Exception as exc:  # noqa: BLE001
            _LOG.debug("Skipping packet while recording: %s", exc)
        return out

    def _close_recording(self, out):
        if out is not None:
            try:
                out[0].close()
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("Closing recording failed: %s", exc)
            if self._rec_path == out[3]:
                self._rec_path = None  # stream dropped: finish this file rather than overwrite it later
            self.recording_changed.emit(False, out[3])
        return None
