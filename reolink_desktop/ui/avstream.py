"""Live RTSP decoding with PyAV: RTSP over TCP, low latency, automatic reconnect.

Qt's media player uses RTSP over UDP, which drops packets on busy networks (smeared or frozen
video). PyAV lets us force TCP and reconnect on our own terms. Frames are scaled to the tile size
in the decoder thread and handed to the GUI as QImages.
"""
from __future__ import annotations

import logging
import threading
from typing import Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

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
        self._rec_path: Optional[str] = None  # set from the GUI; the decoder thread opens/closes the file

    def start_recording(self, path: str) -> None:
        self._rec_path = path

    def stop_recording(self) -> None:
        self._rec_path = None

    @property
    def recording(self) -> bool:
        return self._rec_path is not None

    def play(self, url: str) -> None:
        self.stop()
        stop = threading.Event()
        self._stop = stop
        self._pending = False
        threading.Thread(target=self._run, args=(url, stop), name="rtsp-decoder", daemon=True).start()

    def stop(self) -> None:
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

    def _run(self, url: str, stop: threading.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            container = None
            out = None
            try:
                container = av.open(url, options=RTSP_OPTIONS, timeout=(15, 10))
                vs = container.streams.video[0]
                vs.codec_context.thread_type = "AUTO"
                first = True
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
                            backoff = 1.0
                            self.first_frame.emit()
                if not stop.is_set():
                    self.status.emit("Stream ended, reconnecting…")
            except Exception as exc:  # noqa: BLE001
                if stop.is_set():
                    break
                _LOG.info("RTSP stream error: %s", exc)
                self.status.emit("Reconnecting…")
            finally:
                out = self._close_recording(out)
                if container is not None:
                    try:
                        container.close()
                    except Exception:  # noqa: BLE001
                        pass
            if stop.wait(backoff):
                break
            backoff = min(backoff * 2, 10.0)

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
