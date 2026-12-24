"""EXPERIMENTAL detection boxes: where in the picture the camera saw a person, vehicle or animal.

Neither the HTTP API nor RTSP carries these positions. The camera puts them in a small extra header in
front of every video frame it sends over Reolink's own Baichuan protocol (port 9000), which is what the
official app reads. So while something is being detected, we open that stream next to the RTSP one, read
the headers and throw the video itself away. It needs its own login, so that a busy video stream can't
delay events and commands on the main connection.

The format is reverse-engineered and may break with firmware updates. It was worked out by:
  nodelink-js (MIT), https://github.com/apocaliss92/nodelink-js
  reolink-unifi-protect (MIT), https://github.com/woutersteegers/reolink-unifi-protect
  Neolink, https://github.com/QuantumEntangledAndy/neolink (how to start a stream)
"""
from __future__ import annotations

import asyncio
import logging
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from reolink_aio.api import Host
from reolink_aio.enums import ConnectionEnum
from reolink_aio.exceptions import ApiError, CredentialsInvalidError, ReolinkError, ReolinkTimeoutError, UnexpectedDataError

from reolink_desktop.camera import split_channel

_LOG = logging.getLogger(__name__)

CMD_VIDEO = 3
CMD_VIDEO_STOP = 4

PREVIEW_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<body>
<Preview version="1.1">
<channelId>{channel}</channelId>
<handle>{handle}</handle>{stream}
</Preview>
</body>
"""

# stream name -> (number in the message header, handle, name in the XML)
STREAMS = {
    "sub": (1, 256, "subStream"),
    "main": (0, 0, "mainStream"),
    "autotrack_sub": (3, 256, "subStream"),
    "autotrack_main": (2, 0, "mainStream"),
}

PEOPLE, VEHICLE, ANIMAL = "people", "vehicle", "dog_cat"  # as reolink_aio names them
KINDS = {1: PEOPLE, 2: VEHICLE, 3: ANIMAL}


# ---- LZ4 (the camera compresses the detection data) -------------------------------------------------------
LZ4_MAGIC = b"\x04\x22\x4d\x18"
LZ4_LIMIT = 256 * 1024


def _lz4_block(src: bytes, out: bytearray) -> None:
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        length = token >> 4
        if length == 15:
            while True:
                more = src[i]
                i += 1
                length += more
                if more != 255:
                    break
        if i + length > n:
            raise ValueError("truncated LZ4 data")
        out += src[i:i + length]
        i += length
        if i >= n:
            return  # the last sequence has no match
        offset = src[i] | src[i + 1] << 8
        i += 2
        length = token & 15
        if length == 15:
            while True:
                more = src[i]
                i += 1
                length += more
                if more != 255:
                    break
        length += 4
        start = len(out) - offset
        if offset == 0 or start < 0 or len(out) + length > LZ4_LIMIT:
            raise ValueError("invalid LZ4 data")
        while length > 0:  # source and target may overlap
            piece = out[start:start + length]
            out += piece
            start += len(piece)
            length -= len(piece)


def lz4_decompress(data: bytes) -> bytes:
    """Decompress one LZ4 frame. Raises ValueError if it is damaged."""
    try:
        if data[:4] != LZ4_MAGIC:
            raise ValueError("not an LZ4 frame")
        flags = data[4]
        pos = 7 + (8 if flags & 0x08 else 0) + (4 if flags & 0x01 else 0)
        out = bytearray()
        while True:
            (size,) = struct.unpack_from("<I", data, pos)
            pos += 4
            if size == 0:
                return bytes(out)
            stored, size = size & 0x80000000, size & 0x7FFFFFFF
            block = data[pos:pos + size]
            if len(block) < size:
                raise ValueError("truncated LZ4 data")
            if stored:
                out += block
            else:
                _lz4_block(block, out)
            pos += size + (4 if flags & 0x10 else 0)
    except (IndexError, struct.error) as exc:
        raise ValueError("truncated LZ4 data") from exc


# ---- the extra header --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class RawBox:
    """A box in fractions (0 to 1) of the picture. The camera lists each object several times."""

    x: float
    y: float
    w: float
    h: float
    confidence: float
    groups: frozenset[tuple[int, int]]  # the (outer, inner) list numbers it was found in


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    w: float
    h: float
    confidence: float
    kind: str


@dataclass
class Header:
    has_ai: bool = False  # this stream carries detection data, even if nothing is detected right now
    boxes: list[RawBox] = field(default_factory=list)


_DEFAULT_SIZE = (896, 480)  # the picture size most cameras run their detection on


def _marker_at(raw: bytes) -> int:
    """Where the detection data starts: keyframes have 8 bytes in front of it. -1 if there is none."""
    for off in (0, 8):
        if len(raw) >= off + 8 and raw[off] == 0xFF and raw[off + 3:off + 8] == b"\x01\x0b\x00\x01\x08":
            return off
    return -1


class _Walker:
    """Reads the nested type/length/value records."""

    def __init__(self) -> None:
        self.found: list[tuple[int, int, int, int, int, int, int]] = []
        self.size: Optional[tuple[int, int]] = None

    def walk(self, buf: bytes, pos: int, end: int, outer: int = 0, inner: int = 0, depth: int = 0) -> None:
        if depth > 12:
            return
        while pos + 3 <= end:
            kind = buf[pos]
            length = buf[pos + 1] | buf[pos + 2] << 8
            start = pos + 3
            stop = min(start + length, end)
            pos = stop
            if kind == 0 and length == 0:
                return  # padding
            if kind == 3 and length == 4 and self.size is None and stop - start == 4:
                w, h = struct.unpack_from("<HH", buf, start)
                if 64 <= w <= 8192 and 64 <= h <= 8192:
                    self.size = (w, h)
                    continue
            if outer and inner and ((kind == 4 and length in (10, 13, 14)) or (kind == 2 and length == 10)):
                if stop - start >= 10:
                    self.found.append((*struct.unpack_from("<5H", buf, start), outer, inner))
                continue
            if outer == 255 and inner == 2 and kind == 2 and buf[start:start + 4] == LZ4_MAGIC:
                try:
                    data = lz4_decompress(buf[start:stop])
                except ValueError as exc:
                    _LOG.debug("Detection data could not be unpacked: %s", exc)
                    continue
                self.walk(data, 0, len(data), 0, 0, depth + 1)
                continue
            if length:
                self.walk(buf, start, stop, outer or kind, inner or (kind if outer else 0), depth + 1)


def decode_header(raw: bytes) -> Header:
    off = _marker_at(raw)
    if off < 0:
        return Header()
    walker = _Walker()
    walker.walk(raw, off, len(raw))
    fw, fh = walker.size or _DEFAULT_SIZE
    merged: dict[tuple[int, int, int, int], tuple[int, set[tuple[int, int]]]] = {}
    for x1, y1, x2, y2, conf, outer, inner in walker.found:
        if x1 < x2 <= fw and y1 < y2 <= fh:
            best, groups = merged.setdefault((x1, y1, x2, y2), (conf, set()))
            groups.add((outer, inner))
            merged[(x1, y1, x2, y2)] = (max(best, conf), groups)
    return Header(True, [
        RawBox(x1 / fw, y1 / fh, (x2 - x1) / fw, (y2 - y1) / fh, min(conf, 100) / 100, frozenset(groups))
        for (x1, y1, x2, y2), (conf, groups) in merged.items()
    ])


class KindReader:
    """Works out what a box is.

    Older firmware uses the outer list number for the kind of object and the inner one (3 or 5) for the
    view. Newer firmware has them the other way around. An inner number of 3 fits both, so until this
    camera has sent something that settles it, prefer the kind that it reports as detected.
    """

    def __init__(self) -> None:
        self.kind_is_inner: Optional[bool] = None

    def kind(self, box: RawBox, detected: Iterable[str] = ()) -> str:
        inner = {i for _o, i in box.groups}
        if inner & {1, 2}:
            self.kind_is_inner = True
        elif any(i > 3 for i in inner):
            self.kind_is_inner = False
        detected = set(detected)
        by_inner = next((KINDS[i] for i in sorted(inner) if i in KINDS), "")
        # older firmware repeats an animal in the people and vehicle lists, and a person in the vehicle list
        order = [k for k in (3, 1, 2) if any(o == k for o, _i in box.groups)]
        by_outer = next((KINDS[k] for k in order if KINDS[k] in detected), KINDS[order[0]] if order else "")
        if self.kind_is_inner is None:
            use_inner = by_inner in detected and by_outer not in detected
        else:
            use_inner = self.kind_is_inner
        return (by_inner if use_inner else by_outer) or by_outer or by_inner


# ---- the video stream ------------------------------------------------------------------------------------
_VIDEO = (b"00dc", b"01dc")
_AUDIO = (b"05wb", b"01wb")
_INFO = (b"1001", b"1002")
_MAGICS = (*_VIDEO, *_AUDIO, *_INFO)
_MAX_HEADER = 64 * 1024
_MAX_FRAME = 16 * 1024 * 1024


class HeaderReader:
    """Picks the extra headers out of a Baichuan media stream without keeping the video."""

    def __init__(self, on_header: Callable[[bytes], None]) -> None:
        self.on_header = on_header
        self._buf = b""
        self._skip = 0

    def feed(self, data: bytes) -> None:
        if self._skip:
            if len(data) <= self._skip:
                self._skip -= len(data)
                return
            data = data[self._skip:]
            self._skip = 0
        buf = self._buf + data if self._buf else data
        pos, end = 0, len(buf)
        while end - pos >= 8:
            magic = buf[pos:pos + 4]
            if magic in _VIDEO and buf[pos + 4:pos + 7] == b"H26":
                if end - pos < 24:
                    break
                size, extra = struct.unpack_from("<II", buf, pos + 8)
                if size <= _MAX_FRAME and extra <= _MAX_HEADER:
                    if end - pos < 24 + extra:
                        break
                    header = buf[pos + 24:pos + 24 + extra]
                    pos += 24 + extra + size + (-size % 8)
                    self.on_header(header)
                    continue
            elif magic in _AUDIO:
                size = buf[pos + 4] | buf[pos + 5] << 8
                pos += 8 + size + (-size % 8)
                continue
            elif magic in _INFO:
                pos += 32
                continue
            # lost our place: go to the next thing that looks like a frame
            found = [i for m in _MAGICS if (i := buf.find(m, pos + 1)) != -1]
            pos = min(found, default=end - 3)
        self._buf = buf[pos:]
        self._skip = max(0, pos - end)


class _Sink:
    """Takes the place of one of reolink_aio's payload queues, and reads the data as it comes in."""

    def __init__(self, decrypt: Callable[[bytes], bytes], on_header: Callable[[bytes], None]) -> None:
        self._decrypt = decrypt
        self._encrypted: Optional[bool] = None
        self._reader = HeaderReader(on_header)
        self.last = time.monotonic()
        self.received = 0

    def put_nowait(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.last = time.monotonic()
        self.received += len(chunk)
        if self._encrypted is None:
            if chunk[:4] in _MAGICS:
                self._encrypted = False
            elif self._decrypt(chunk[:16])[:4] in _MAGICS:
                self._encrypted = True
        self._reader.feed(self._decrypt(chunk) if self._encrypted else chunk)


class _Routes(dict):
    """reolink_aio's table of payload queues, by (command, message id).

    The message id contains the stream number. Find our queue also if a device answers with another one.
    """

    def get(self, key, default=None):
        hit = super().get(key)
        if hit is None and key[0] == CMD_VIDEO:
            hit = next((q for (cmd, mess), q in self.items() if cmd == CMD_VIDEO and mess >> 16 == key[1] >> 16), None)
        return default if hit is None else hit


# ---- one device --------------------------------------------------------------------------------------------
START_TIMEOUT = 12
SILENCE = 10          # seconds without video before the stream counts as dead
NO_AI_FRAMES = 40     # video frames without detection data before giving up on a stream
NO_BOX_SECONDS = 8    # the same for a stream that has detection data, but no boxes during a detection
CLOSE_AFTER = 30      # seconds without any stream before logging out
RETRY_S = (2, 5, 15, 30, 60)


class BoxesUnavailable(Exception):
    pass


@dataclass
class StreamStats:
    """What one stream of one camera has sent so far."""

    frames: int = 0
    with_ai: int = 0
    boxes: int = 0
    error: str = ""
    rejected: bool = False  # the device doesn't offer this stream
    header_sizes: dict[int, int] = field(default_factory=dict)
    sample: str = ""       # a header with a box in it, or else the largest one
    box_sample: bool = False

    @property
    def useless(self) -> bool:
        return self.rejected or (self.frames >= NO_AI_FRAMES and not self.with_ai)

    def add(self, raw: bytes, header: Header) -> None:
        self.frames += 1
        self.error, self.rejected = "", False
        self.with_ai += header.has_ai
        self.boxes += len(header.boxes)
        if len(raw) in self.header_sizes or len(self.header_sizes) < 40:
            self.header_sizes[len(raw)] = self.header_sizes.get(len(raw), 0) + 1
        got = bool(header.boxes)
        if len(raw) <= 2048 and (got, len(raw)) > (self.box_sample, len(self.sample) // 2):
            self.sample, self.box_sample = raw.hex(), got


class BoxClient:
    """The extra connection to one NVR or camera. Everything here runs on the asyncio loop."""

    def __init__(self, main: Host, on_boxes: Callable[[int, list[Box]], None]) -> None:
        self.main = main
        self.on_boxes = on_boxes
        self.stats: dict[tuple[int, str], StreamStats] = {}
        self.detected: dict[int, set[str]] = {}  # what each camera reports right now
        self._kinds: dict[int, KindReader] = {}
        self._host: Optional[Host] = None
        self._login = asyncio.Lock()
        self._number = 0
        self._tasks: dict[int, asyncio.Task] = {}
        self._closer: Optional[asyncio.Task] = None
        self._refused = False

    # ---- connection ----
    async def _baichuan(self):
        async with self._login:
            if self._refused:
                raise BoxesUnavailable("The device refused the login")
            if self._host is None:
                bc = self.main.baichuan
                if bc.connection_type != ConnectionEnum.tcp:
                    raise BoxesUnavailable("Port 9000 is not reachable")
                # Only the Baichuan side of this Host is used, so it needs no web session.
                self._host = Host(
                    bc._host, bc._username, bc._password, bc_port=bc.port, bc_connection=ConnectionEnum.tcp,
                    aiohttp_get_session_callback=lambda: None,
                )
                self._host.baichuan._payload_queue = _Routes()
            bc = self._host.baichuan
            if not bc._logged_in:
                try:
                    await bc.login()
                except CredentialsInvalidError:
                    self._refused = True  # trying again could lock the account
                    raise
            return bc

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        if self._closer is not None:
            self._closer.cancel()
            self._closer = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._logout()

    async def _logout(self) -> None:
        async with self._login:
            host, self._host = self._host, None
            if host is not None:
                try:
                    async with asyncio.timeout(8):
                        await host.baichuan.logout()
                except Exception as exc:  # noqa: BLE001
                    _LOG.debug("Closing the detection box connection: %s", exc)

    async def _close_when_idle(self) -> None:
        await asyncio.sleep(CLOSE_AFTER)
        self._closer = None
        if not self._tasks:
            await self._logout()

    # ---- which cameras to read ----
    async def watch(self, wanted: dict[int, set[str]]) -> None:
        """Read the boxes of these channels, and what each reports as detected. Stops all others."""
        self.detected = wanted
        for ch in [c for c in self._tasks if c not in wanted]:
            self._tasks.pop(ch).cancel()
        for ch in wanted:
            if ch not in self._tasks:
                self._tasks[ch] = asyncio.ensure_future(self._run(ch))
        if self._closer is not None and self._tasks:
            self._closer.cancel()
            self._closer = None
        elif self._closer is None and not self._tasks and self._host is not None:
            self._closer = asyncio.ensure_future(self._close_when_idle())

    def stream_names(self, ch: int) -> tuple[str, str]:
        prefix = split_channel(ch)[1]
        return prefix + "sub", prefix + "main"

    def _pick(self, ch: int, last: str) -> Optional[str]:
        """The stream to read: one that had boxes before, else the small one, else the other one."""
        names = [n for n in self.stream_names(ch) if not self._stat(ch, n).useless]
        good = [n for n in names if self._stat(ch, n).boxes]
        if good:
            return good[0]
        others = [n for n in names if n != last]
        return (others or names or [None])[0]

    def _stat(self, ch: int, stream: str) -> StreamStats:
        return self.stats.setdefault((ch, stream), StreamStats())

    async def _run(self, ch: int) -> None:
        failures = 0
        stream = ""
        while True:
            picked = self._pick(ch, stream)
            if picked is None:
                _LOG.info("Channel %s sends no detection boxes", ch)
                return
            stream = picked
            try:
                await self._read(ch, stream)
                failures = 0
            except (BoxesUnavailable, CredentialsInvalidError) as exc:
                _LOG.info("No detection boxes for channel %s: %s", ch, exc)
                return
            except (ReolinkError, OSError, TimeoutError) as exc:
                _LOG.debug("Detection boxes of channel %s (%s): %s", ch, stream, exc)
                await asyncio.sleep(RETRY_S[min(failures, len(RETRY_S) - 1)])
                failures += 1

    async def _read(self, ch: int, stream: str, seconds: float = 0) -> None:
        """Read one stream until it turns out to have no boxes (or for a number of seconds)."""
        stat = self._stat(ch, stream)
        kinds = self._kinds.setdefault(ch, KindReader())
        start = time.monotonic()
        frames = with_ai = boxes = 0
        done = asyncio.Event()

        def on_header(raw: bytes) -> None:
            nonlocal frames, with_ai, boxes
            header = decode_header(raw)
            stat.add(raw, header)
            frames += 1
            with_ai += header.has_ai
            boxes += len(header.boxes)
            if header.has_ai:
                detected = self.detected.get(ch, set())
                self.on_boxes(ch, [Box(b.x, b.y, b.w, b.h, b.confidence, kinds.kind(b, detected)) for b in header.boxes])
            if not seconds and not boxes:
                if (not with_ai and frames >= NO_AI_FRAMES) or (
                    not stat.boxes and frames >= NO_AI_FRAMES and time.monotonic() - start > NO_BOX_SECONDS
                ):
                    done.set()

        bc = await self._baichuan()
        real, _prefix = split_channel(ch)
        number, handle, name = STREAMS[stream]
        self._number = self._number % 0xFFFF + 1
        mess_id = self._number << 8 | number
        key = (CMD_VIDEO, mess_id << 8 | real + 1)
        sink = _Sink(lambda data: bc._aes_decrypt(data, b"", decode=False), on_header)
        bc._payload_queue[key] = sink
        try:
            body = PREVIEW_XML.format(channel=real, handle=handle, stream=f"\n<streamType>{name}</streamType>")
            try:
                async with asyncio.timeout(START_TIMEOUT):
                    await bc.send(cmd_id=CMD_VIDEO, channel=real, body=body, mess_id=mess_id, retry=1)
            except (UnexpectedDataError, ReolinkTimeoutError, TimeoutError):
                if not sink.received:  # some devices start sending without a proper answer
                    raise
            sink.last = time.monotonic()
            while not done.is_set():
                left = SILENCE - (time.monotonic() - sink.last)
                if seconds:
                    left = min(left, start + seconds - time.monotonic())
                    if start + seconds <= time.monotonic():
                        break
                if left <= 0:
                    raise ReolinkTimeoutError("The video stream stopped")
                try:
                    async with asyncio.timeout(left):
                        await done.wait()
                except TimeoutError:
                    pass
        except (ReolinkError, TimeoutError) as exc:
            if not stat.frames:
                stat.error = str(exc) or "No answer"
                stat.rejected = isinstance(exc, ApiError)
            raise
        finally:
            asyncio.ensure_future(self._stop(bc, real, mess_id, handle, key))

    async def _stop(self, bc: Any, real: int, mess_id: int, handle: int, key: tuple[int, int]) -> None:
        # keep the sink until the video really stops, or reolink_aio would try to read it as text
        bc._payload_queue[key] = _Discard()
        try:
            if bc._logged_in:
                async with asyncio.timeout(3):
                    body = PREVIEW_XML.format(channel=real, handle=handle, stream="")
                    await bc.send(cmd_id=CMD_VIDEO_STOP, channel=real, body=body, mess_id=mess_id, retry=1)
        except (ReolinkError, OSError, TimeoutError) as exc:
            _LOG.debug("Stopping a detection box stream: %s", exc)
        await asyncio.sleep(1)
        bc._payload_queue.pop(key, None)

    # ---- camera check ----
    async def check(self, ch: int, seconds: float = 4) -> dict[str, StreamStats]:
        """Read both streams of a camera for a moment, to see which one carries detection data."""
        for stream in self.stream_names(ch):
            try:
                await self._read(ch, stream, seconds)
            except (ReolinkError, OSError, TimeoutError, BoxesUnavailable) as exc:
                stat = self._stat(ch, stream)
                if not stat.frames:
                    stat.error = str(exc) or "No answer"
        if self._closer is None and not self._tasks:
            self._closer = asyncio.ensure_future(self._close_when_idle())
        return {s: self._stat(ch, s) for s in self.stream_names(ch)}


class _Discard:
    def put_nowait(self, _chunk: bytes) -> None:
        pass
