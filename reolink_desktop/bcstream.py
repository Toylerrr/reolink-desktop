"""Live video over Reolink's own Baichuan protocol (port 9000), the one the official app uses.

Some NVRs send damaged HD video over RTSP, while the same stream over Baichuan is fine. Each stream has
its own connection and login, so that a busy video stream can't delay events and commands on the main one.
It is read on the decoder thread and handed to FFmpeg as MPEG-TS, which keeps the camera's timestamps.

The protocol is reverse-engineered and may change with firmware updates; AvStream then falls back to RTSP.
How to start a stream and unpack it follows:
  reolink-native-linux (MIT), https://github.com/TodesengelX/reolink-native-linux
  Neolink, https://github.com/QuantumEntangledAndy/neolink
Logging in follows reolink_aio (MIT), whose helpers are used here.
"""
from __future__ import annotations

import logging
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import NamedTuple, Optional

from Cryptodome.Cipher import AES
from reolink_aio.baichuan.media_decoder import TS_PTS_OFFSET, MpegTsMuxer
from reolink_aio.baichuan.util import AES_IV, decrypt_baichuan, encrypt_baichuan, md5_str_modern
from reolink_aio.baichuan.xmls import LOGIN_XML, LOGOUT_XML, SUB_CHANNEL_EXTENSION_XML

_LOG = logging.getLogger(__name__)

MAGIC = bytes.fromhex("f0debc0a")
MAGIC_REV = bytes.fromhex("a0cbed0f")
CMD_LOGIN, CMD_LOGOUT, CMD_VIDEO, CMD_VIDEO_STOP, CMD_KEEPALIVE = 1, 2, 3, 4, 93
CLASS_LEGACY, CLASS_MODERN = 0x6514, 0x6414  # sent by us: header of 20 and of 24 bytes
CLASSES_24 = (0x6414, 0x0000)
WANT_AES = 0xDC12
HOST_ID = 250  # channel number in messages that are about the device itself
STREAM_MSG = 20

CONNECT_TIMEOUT = 4
LOGIN_TIMEOUT = 5
START_TIMEOUT = 8     # seconds from asking for video until some arrives
LENS_START_TIMEOUT = 15  # NVRs can be slow to fetch the second lens from the camera
SILENCE = 10          # seconds without data before the connection counts as dead
KEEPALIVE = 10
MAX_STREAMS = 4       # per device; NVRs allow only so many logins. More than this use RTSP.
MAX_MESSAGE = 16 * 1024 * 1024

PREVIEW_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<body>
<Preview version="1.1">
<channelId>{channel}</channelId>
<handle>{handle}</handle>{stream}
</Preview>
</body>
"""


class Preview(NamedTuple):
    """How to ask for a stream."""

    number: int   # in the message header
    handle: int
    name: str
    channel: int = 0            # added to the channel number in the XML
    per_channel: bool = False   # the handle also contains that channel number
    sub_channel: Optional[int] = None  # the lens, in an extra XML part like reolink_aio's other commands


STREAMS = {"main": Preview(0, 0, "mainStream"), "sub": Preview(1, 256, "subStream")}
# The tracking lens of a dual-lens camera on an NVR. Devices differ, and may answer a request they don't know with
# the wide lens, so the user has to pick the right one (see ui/lenscheck.py). From nodelink-js (MIT),
# https://github.com/apocaliss92/nodelink-js; the last one of each is a guess.
LENS_STREAMS = {
    "main": {
        "extern-channel": Preview(0, 1024, "externStream", 0, True),
        "extern-next": Preview(0, 1024, "externStream", 1, True),
        "main-2": Preview(2, 0, "mainStream"),
        "main-lens": Preview(0, 0, "mainStream", sub_channel=1),
    },
    "sub": {
        "mobile-channel": Preview(0, 512, "mobileStream", 0, True),
        "mobile-next": Preview(0, 512, "mobileStream", 1, True),
        "sub-3": Preview(3, 256, "subStream"),
        "sub-lens": Preview(1, 256, "subStream", sub_channel=1),
    },
}
STREAMS.update(LENS_STREAMS["main"] | LENS_STREAMS["sub"])


class BaichuanError(Exception):
    pass


class _TimedOut(BaichuanError):
    pass


@dataclass
class BaichuanAccess:
    """How to reach one device, shared by all its streams."""

    host: str
    port: int
    username: str
    password: str = field(repr=False)
    refused: bool = False  # the login was refused; trying again could lock the account
    slots: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(MAX_STREAMS), repr=False)


@dataclass(frozen=True)
class BaichuanSource:
    """A live stream that AvStream can play, next to plain URLs."""

    access: BaichuanAccess
    channel: int
    stream: str = "main"

    def open(self, stop: threading.Event) -> "BaichuanReader":
        reader = BaichuanReader(self, stop)
        try:
            reader.start()
        except BaseException:
            reader.close()
            raise
        return reader


# ---- video frames -> MPEG-TS -----------------------------------------------------------------------------
# Keyframes are "00dc" and other frames "01dc". The first digit is the lens or channel, so it can also be 1 to 9.
_KEYFRAME = tuple(b"%d0dc" % n for n in range(10))
_VIDEO = _KEYFRAME + tuple(b"%d1dc" % n for n in range(10))
_AUDIO = (b"05wb", b"01wb")
_INFO = (b"1001", b"1002")
_MAGICS = (*_VIDEO, *_AUDIO, *_INFO)
_MAX_EXTRA = 64 * 1024
_MAX_STEP = 5_000_000  # microseconds; a larger jump means that the camera's clock was reset
_USUAL_STEP = 40_000


def detect_codec(frame: bytes) -> Optional[str]:
    """The codec of a keyframe, from its parameter sets. The name in the frame header can be wrong."""
    pos = 0
    while (pos := frame.find(b"\x00\x00\x01", pos)) >= 0 and pos + 3 < len(frame):
        pos += 3
        nal = frame[pos]
        if nal & 0x80:
            continue
        if (nal >> 1) & 0x3F in (32, 33):
            return "H265"
        if nal & 0x1F == 7:
            return "H264"
    return None


class MediaToTs:
    """Turns the camera's media stream into MPEG-TS, from the first keyframe on. Audio is left out."""

    def __init__(self) -> None:
        self.codec: Optional[str] = None
        self._buf = bytearray()
        self._need = 8
        self._muxer: Optional[MpegTsMuxer] = None
        self._lens = b""  # first digit of the frames that we show, in case a stream carries several
        self.seen: dict[str, int] = {}  # how many of each kind of frame came in, for the log
        self._last_us = 0
        self._elapsed = 0

    def feed(self, data: bytes) -> bytes:
        buf = self._buf
        buf += data
        if len(buf) < self._need:
            return b""
        out: list[bytes] = []
        pos, end = 0, len(buf)
        self._need = 8
        while end - pos >= 8:
            magic = bytes(buf[pos:pos + 4])
            if magic in _VIDEO and buf[pos + 4:pos + 7] == b"H26":
                if end - pos < 24:
                    self._need = 24
                    break
                size, extra, micros = struct.unpack_from("<III", buf, pos + 8)
                if size <= MAX_MESSAGE and extra <= _MAX_EXTRA:
                    start = pos + 24 + extra
                    after = start + size + (-size % 8)
                    if after > end:
                        self._need = after - pos
                        break
                    named = bytes(buf[pos + 4:pos + 8]).decode("ascii", "replace")
                    self.seen[magic.decode()] = self.seen.get(magic.decode(), 0) + 1
                    if magic in _KEYFRAME and not self._lens:
                        self._lens = magic[:1]
                    if magic[:1] == self._lens:
                        out.append(self._frame(magic in _KEYFRAME, named, micros, bytes(buf[start:start + size])))
                    pos = after
                    continue
            elif magic in _AUDIO:
                size = buf[pos + 4] | buf[pos + 5] << 8
                after = pos + 8 + size + (-size % 8)
                if after > end:
                    self._need = after - pos
                    break
                pos = after
                continue
            elif magic in _INFO:
                if end - pos < 32:
                    self._need = 32
                    break
                pos += 32
                continue
            # lost our place: go to the next thing that looks like a frame
            found = [i for m in _MAGICS if (i := buf.find(m, pos + 1)) != -1]
            pos = min(found, default=end - 3)
        del buf[:pos]
        return b"".join(out)

    def _frame(self, keyframe: bool, named: str, micros: int, frame: bytes) -> bytes:
        header = b""
        if keyframe:
            codec = detect_codec(frame) or self.codec or named
            if self._muxer is None:
                if codec not in ("H264", "H265"):
                    raise BaichuanError(f"Unsupported video format {codec}")
                self.codec = codec
                self._muxer = MpegTsMuxer(codec, False)
                self._last_us = micros
                header = self._muxer.header()
            elif codec != self.codec:
                raise BaichuanError("The camera switched to another video format")
        if self._muxer is None:
            return b""  # can't be decoded without the keyframe before it
        step = (micros - self._last_us) & 0xFFFFFFFF  # the camera's counter wraps around
        self._elapsed += step if step <= _MAX_STEP else _USUAL_STEP
        self._last_us = micros
        pts = (TS_PTS_OFFSET + self._elapsed * 9 // 100) & 0x1FFFFFFFF
        return header + self._muxer.video(pts, frame)


# ---- the connection --------------------------------------------------------------------------------------
class _Message(NamedTuple):
    cmd: int
    channel: int
    status: int
    offset: int  # where the binary data starts, after an XML part; 0 if there is no such split
    body: bytes


class BaichuanReader:
    """One live stream, as a file that FFmpeg can read.

    read() returns nothing at the end of the stream; `error` then says why, unless it was stopped.
    """

    def __init__(self, source: BaichuanSource, stop: threading.Event) -> None:
        self.source = source
        self.error: Optional[Exception] = None
        self._stop = stop
        self._sock: Optional[socket.socket] = None
        self._has_slot = False
        self._logged_in = False
        self._net = bytearray()
        self._heard = self._sent = 0.0
        self._cipher = "aes"
        self._key = b""
        self._media = MediaToTs()
        self._accepted = False
        self._received = 0  # bytes of video data
        self._out = b""
        self._pos = 0
        self._kept: Optional[list[bytes]] = []  # what was read so far, until the decoder is settled

    # ---- file interface ----
    def read(self, size: int = 65536) -> bytes:
        try:
            while self._pos >= len(self._out):
                if self._stop.is_set() or self.error is not None:
                    return b""
                self._out, self._pos = self._next_media(), 0
                if self._kept is not None:
                    self._kept.append(self._out)
        except (BaichuanError, OSError, ValueError, struct.error) as exc:
            if not self._stop.is_set():
                self.error = exc
            return b""
        data = self._out[self._pos:self._pos + size]
        self._pos += len(data)
        return data

    def rewind(self) -> None:
        """Start again at the first byte, to try another decoder without another login."""
        if self._kept is not None:
            self._out, self._pos = b"".join(self._kept), 0
            self._kept = [self._out]

    def settled(self) -> None:
        """No rewind will follow: stop keeping what was read."""
        self._kept = None

    # ---- start and end ----
    def start(self) -> None:
        access = self.source.access
        if access.refused:
            raise BaichuanError("The device refused the login on port 9000")
        self._has_slot = access.slots.acquire(timeout=1)  # a stream that was just closed may still hold one
        if not self._has_slot:
            raise BaichuanError(f"Already {MAX_STREAMS} streams open on port 9000")
        self._sock = socket.create_connection((access.host, access.port), CONNECT_TIMEOUT)
        self._sock.settimeout(0.3)  # so that a stop is noticed quickly
        self._heard = time.monotonic()
        self._login(access)
        self._sent = time.monotonic()
        self._sock.sendall(self._preview(CMD_VIDEO))
        # Wait for the first picture here, so that a refusal isn't mistaken for a decoder problem.
        deadline = time.monotonic() + (START_TIMEOUT if self.source.stream in ("main", "sub") else LENS_START_TIMEOUT)
        try:
            while not self._out:
                self._out = self._next_media(deadline)
        except _TimedOut as exc:
            _LOG.info("No picture for channel %s, %s: accepted %s, %d bytes, frames %s",
                      self.source.channel, self.source.stream, self._accepted, self._received, self._media.seen)
            if not self._accepted and not self._received:
                raise
            raise BaichuanError(f"The device accepted this, but sent no picture ({self._received // 1024} KB received)") from exc
        self._kept = [self._out]

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                if self._logged_in:
                    sock.sendall(self._preview(CMD_VIDEO_STOP))
                    sock.sendall(self._pack(CMD_LOGOUT, self._encrypt(LOGOUT_XML, HOST_ID)))
            except OSError:
                pass
            sock.close()
        if self._has_slot:
            self._has_slot = False
            self.source.access.slots.release()

    def _preview(self, cmd: int) -> bytes:
        """The message that starts or stops the stream."""
        ch = self.source.channel
        how = STREAMS[self.source.stream]
        channel = ch + how.channel
        body = PREVIEW_XML.format(
            channel=channel, handle=how.handle + (channel if how.per_channel else 0),
            stream=f"\n<streamType>{how.name}</streamType>" if cmd == CMD_VIDEO else "",
        )
        ext = b""
        if how.sub_channel is not None:
            ext = self._encrypt(SUB_CHANNEL_EXTENSION_XML.format(channel=channel, sub_channel=how.sub_channel), ch)
        return self._pack(cmd, ext + self._encrypt(body, ch), ch, how.number, STREAM_MSG, offset=len(ext))

    def _login(self, access: BaichuanAccess) -> None:
        deadline = time.monotonic() + LOGIN_TIMEOUT
        self._send(CMD_LOGIN, b"", status=WANT_AES, cls=CLASS_LEGACY)
        reply = self._wait_for(CMD_LOGIN, deadline)
        found = re.search(r"<nonce>([^<]+)</nonce>", decrypt_baichuan(reply.body, reply.channel))
        if not found:
            raise BaichuanError("The device did not offer a login on port 9000")
        nonce = found[1]
        if reply.status >> 8 == 0xDD:
            self._cipher = {0: "none", 1: "xor"}.get(reply.status & 0xFF, "aes")
        self._key = md5_str_modern(f"{nonce}-{access.password}")[:16].encode()
        body = LOGIN_XML.format(
            userName=md5_str_modern(f"{access.username}{nonce}"), password=md5_str_modern(f"{access.password}{nonce}")
        )
        self._send(CMD_LOGIN, encrypt_baichuan(body, HOST_ID))
        reply = self._wait_for(CMD_LOGIN, deadline)
        if reply.status == 401:
            access.refused = True
            raise BaichuanError("The device refused the login on port 9000")
        if reply.status != 200:
            raise BaichuanError(f"Login on port 9000 failed (status {reply.status})")
        self._logged_in = True

    # ---- messages ----
    def _encrypt(self, text: str, channel: int) -> bytes:
        if self._cipher == "xor":
            return encrypt_baichuan(text, channel)
        return self._aes().encrypt(text.encode()) if self._cipher == "aes" else text.encode()

    def _decrypt_text(self, data: bytes, channel: int) -> str:
        """The XML in data, or "" if it isn't XML."""
        try:
            if self._cipher == "xor":
                text = decrypt_baichuan(data, channel)
            else:
                text = (self._aes().decrypt(data) if self._cipher == "aes" else data).decode()
        except UnicodeDecodeError:
            return ""
        return text if text.startswith("<?xml") else ""

    def _aes(self):
        return AES.new(self._key, AES.MODE_CFB, iv=AES_IV, segment_size=128)

    @staticmethod
    def _pack(cmd: int, body: bytes, channel: int = HOST_ID, stream: int = 0, msg: int = 1,
              status: int = 0, cls: int = CLASS_MODERN, offset: int = 0) -> bytes:
        head = MAGIC + struct.pack("<IIBBHHH", cmd, len(body), channel, stream, msg, status, cls)
        return head + (struct.pack("<I", offset) if cls in CLASSES_24 else b"") + body

    def _send(self, cmd: int, body: bytes, *args, **kwargs) -> None:
        self._sent = time.monotonic()
        self._sock.sendall(self._pack(cmd, body, *args, **kwargs))

    def _parse(self) -> Optional[_Message]:
        """Take one complete message from the received data."""
        buf = self._net
        if len(buf) < 24:
            return None
        if buf[:4] not in (MAGIC, MAGIC_REV):
            raise BaichuanError("Unexpected data on port 9000")
        cmd, size, channel, _stream, _msg, status, cls = struct.unpack_from("<IIBBHHH", buf, 4)
        if size > MAX_MESSAGE:
            raise BaichuanError("Unexpected data on port 9000")
        head = 24 if cls in CLASSES_24 else 20
        if len(buf) < head + size:
            return None
        offset = struct.unpack_from("<I", buf, 20)[0] if head == 24 else 0
        body = bytes(buf[head:head + size])
        del buf[:head + size]
        return _Message(cmd, channel, status, offset, body)

    def _next_message(self, deadline: Optional[float] = None) -> _Message:
        while (message := self._parse()) is None:
            if self._stop.is_set():
                raise BaichuanError("Stopped")
            try:
                data = self._sock.recv(262144)
                if not data:
                    raise BaichuanError("The device closed the connection on port 9000")
                self._net += data
                self._heard = time.monotonic()
            except TimeoutError:
                pass
            now = time.monotonic()
            if now > (deadline or self._heard + SILENCE):
                raise _TimedOut("No answer on port 9000" if deadline else "The video stopped coming on port 9000")
        return message

    def _wait_for(self, cmd: int, deadline: float) -> _Message:
        while (message := self._next_message(deadline)).cmd != cmd:
            pass
        return message

    def _next_media(self, deadline: Optional[float] = None) -> bytes:
        """The next video as MPEG-TS; empty if a message completed no frame."""
        if time.monotonic() - self._sent > KEEPALIVE:
            self._send(CMD_KEEPALIVE, b"")
        m = self._next_message(deadline)
        if deadline is not None and time.monotonic() > deadline:
            raise _TimedOut("No picture on port 9000")
        if m.cmd != CMD_VIDEO:
            return b""
        if not m.offset:
            if m.status >= 300:
                raise BaichuanError(f"The device refused the stream on port 9000 (status {m.status})")
            if not m.body or self._decrypt_text(m.body, m.channel):
                self._accepted = True
                return b""  # the answer to our request, not video
            self._received += len(m.body)
            return self._media.feed(m.body)
        payload = m.body[m.offset:]
        self._received += len(payload)
        encrypted = re.search(r"<encryptLen>(\d+)</encryptLen>", self._decrypt_text(m.body[:m.offset], m.channel), re.I)
        if encrypted and self._cipher == "aes":
            size = int(encrypted[1])
            payload = self._aes().decrypt(payload[:size]) + payload[size:]
        return self._media.feed(payload)
