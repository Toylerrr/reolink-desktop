"""EXPERIMENTAL two-way talk: sends your microphone to the camera's speaker.

reolink_aio has no talk-back support, so this speaks Reolink's Baichuan protocol (port 9000)
directly, through reolink_aio's own Baichuan connection (``host.baichuan.send``). The message
flow follows the open-source Neolink project's reverse-engineered implementation:

  cmd 10  TalkAbility   -> which audio format the camera accepts (always IMA/DVI ADPCM so far)
  cmd 201 TalkConfig    -> start a talk session (422 means another client is talking: send 11, retry)
  cmd 202 Talk          -> binary ADPCM blocks, each wrapped in a small media header
  cmd 11  TalkReset     -> end the session

This is unofficial and may break with firmware updates.
"""
from __future__ import annotations

import array
import asyncio
import logging
import sys
import time
import xml.etree.ElementTree as XML
from dataclasses import dataclass
from typing import Optional

_LOG = logging.getLogger(__name__)

CMD_TALK_ABILITY = 10
CMD_TALK_RESET = 11
CMD_TALK_CONFIG = 201
CMD_TALK = 202

ADPCM_MAGIC = 0x62773130        # "01wb"
ADPCM_DATA_MAGIC = 0x0100
MEDIA_PAD = 8
HEADER_MAGIC = "f0debc0a"   # Baichuan message magic (same as reolink_aio)
PREBUFFER_BLOCKS = 4        # ~250 ms of audio held back before the first packet

BINARY_EXTENSION_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<Extension version="1.1">
<channelId>{channel}</channelId>
<binaryData>1</binaryData>
</Extension>
"""


class TalkError(Exception):
    pass


# ---- IMA / DVI ADPCM encoder (same block layout as GStreamer's adpcmenc layout=dvi) -----------------
_STEPS = [
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
    107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
    876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
    5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
    27086, 29794, 32767,
]
_INDEX_ADJUST = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]


class AdpcmEncoder:
    """Mono 16-bit PCM -> IMA ADPCM blocks of ``block_bytes`` (4-byte header + nibbles, low nibble first)."""

    def __init__(self, block_bytes: int) -> None:
        self.block_bytes = block_bytes
        self.samples_per_block = (block_bytes - 4) * 2 + 1
        self.step_index = 0
        self._pending = array.array("h")

    def _encode_sample(self, sample: int, state: list[int]) -> int:
        prev, idx = state
        step = _STEPS[idx]
        diff = sample - prev
        code = 0
        if diff < 0:
            code = 8
            diff = -diff
        vpdiff = step >> 3
        mask = 4
        while mask:
            if diff >= step:
                code |= mask
                diff -= step
                vpdiff += step
            step >>= 1
            mask >>= 1
        prev = prev - vpdiff if code & 8 else prev + vpdiff
        state[0] = max(-32768, min(32767, prev))
        state[1] = max(0, min(88, idx + _INDEX_ADJUST[code]))
        return code

    def encode_block(self, samples) -> bytes:
        first = int(samples[0])
        out = bytearray(first.to_bytes(2, "little", signed=True))
        out += bytes((self.step_index, 0))
        state = [first, self.step_index]
        enc = self._encode_sample
        for i in range(1, len(samples) - 1, 2):
            lo = enc(samples[i], state)
            hi = enc(samples[i + 1], state)
            out.append(lo | (hi << 4))
        self.step_index = state[1]
        return bytes(out)

    def feed(self, pcm: array.array) -> list[bytes]:
        """Add samples; return every complete block."""
        self._pending.extend(pcm)
        blocks = []
        n = self.samples_per_block
        while len(self._pending) >= n:
            blocks.append(self.encode_block(self._pending[:n]))
            del self._pending[:n]
        return blocks

    def flush(self) -> list[bytes]:
        if not self._pending:
            return []
        pad = self.samples_per_block - len(self._pending)
        self._pending.extend([0] * pad)
        return self.feed(array.array("h"))


def decode_adpcm_block(block: bytes) -> list[int]:
    """Decoder, used only by the self-test."""
    prev = int.from_bytes(block[0:2], "little", signed=True)
    idx = block[2]
    out = [prev]
    for byte in block[4:]:
        for code in (byte & 0x0F, byte >> 4):
            step = _STEPS[idx]
            vpdiff = step >> 3
            if code & 4:
                vpdiff += step
            if code & 2:
                vpdiff += step >> 1
            if code & 1:
                vpdiff += step >> 2
            prev = prev - vpdiff if code & 8 else prev + vpdiff
            prev = max(-32768, min(32767, prev))
            idx = max(0, min(88, idx + _INDEX_ADJUST[code]))
            out.append(prev)
    return out


def media_packet(block: bytes) -> bytes:
    """Wrap one ADPCM block in the Baichuan media header Reolink uses for audio."""
    size = len(block) + 4
    header = (
        ADPCM_MAGIC.to_bytes(4, "little")
        + size.to_bytes(2, "little")
        + size.to_bytes(2, "little")
        + ADPCM_DATA_MAGIC.to_bytes(2, "little")
        + ((len(block) - 4) // 2).to_bytes(2, "little")
    )
    pad = (-len(block)) % MEDIA_PAD
    return header + block + b"\x00" * pad


# ---- talk session --------------------------------------------------------------------------------------
@dataclass
class TalkFormat:
    sample_rate: int = 16000
    length_per_encoder: int = 1024
    duplex: str = "FDX"
    stream_mode: str = "followVideoStream"
    audio_type: str = "adpcm"
    precision: int = 16
    track: str = "mono"

    @property
    def block_bytes(self) -> int:
        return self.length_per_encoder // 2 + 4


def parse_ability(xml_text: str) -> TalkFormat:
    if not xml_text or "TalkAbility" not in xml_text:
        raise TalkError("This camera does not report two-way talk support")
    root = XML.fromstring(xml_text)
    fmt = TalkFormat()
    d = root.find(".//duplexList/duplex")
    if d is not None and d.text:
        fmt.duplex = d.text
    m = root.find(".//audioStreamModeList/audioStreamMode")
    if m is not None and m.text:
        fmt.stream_mode = m.text
    cfg = root.find(".//audioConfigList/audioConfig")
    if cfg is None:
        raise TalkError("This camera does not report a talk audio format")

    def get(tag, default):
        el = cfg.find(tag)
        return el.text if el is not None and el.text else default

    fmt.audio_type = get("audioType", "adpcm")
    fmt.sample_rate = int(get("sampleRate", 16000))
    fmt.precision = int(get("samplePrecision", 16))
    fmt.length_per_encoder = int(get("lengthPerEncoder", 1024))
    fmt.track = get("soundTrack", "mono")
    if fmt.audio_type != "adpcm":
        raise TalkError(f"Unsupported talk audio format: {fmt.audio_type}")
    return fmt


def config_xml(ch: int, fmt: TalkFormat) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" ?>\n<body>\n<TalkConfig version="1.1">\n'
        f"<channelId>{ch}</channelId>\n<duplex>{fmt.duplex}</duplex>\n"
        f"<audioStreamMode>{fmt.stream_mode}</audioStreamMode>\n<audioConfig>\n"
        f"<audioType>{fmt.audio_type}</audioType>\n<sampleRate>{fmt.sample_rate}</sampleRate>\n"
        f"<samplePrecision>{fmt.precision}</samplePrecision>\n<lengthPerEncoder>{fmt.length_per_encoder}</lengthPerEncoder>\n"
        f"<soundTrack>{fmt.track}</soundTrack>\n</audioConfig>\n</TalkConfig>\n</body>\n"
    )


class TalkSession:
    """Lives on the asyncio loop. ``push_pcm`` may be called from any thread."""

    def __init__(self, host, ch: int, loop: asyncio.AbstractEventLoop) -> None:
        self.host = host
        self.ch = ch
        self.loop = loop
        self.fmt: Optional[TalkFormat] = None
        self.encoder: Optional[AdpcmEncoder] = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None
        self._mess_id: Optional[int] = None
        self.error: Optional[str] = None
        self.active = False
        self.sent = 0

    @property
    def baichuan(self):
        bc = getattr(self.host, "baichuan", None)
        if bc is None:
            raise TalkError("Talk needs the Baichuan connection (port 9000)")
        return bc

    async def start(self) -> TalkFormat:
        bc = self.baichuan
        try:
            ability = await bc.send(cmd_id=CMD_TALK_ABILITY, channel=self.ch)
        except Exception as exc:  # noqa: BLE001
            raise TalkError(f"Camera did not answer the talk request ({exc})") from exc
        self.fmt = parse_ability(ability)
        _LOG.info("Talk format ch%s: %s", self.ch, self.fmt)
        body = config_xml(self.ch, self.fmt)
        try:
            await bc.send(cmd_id=CMD_TALK_CONFIG, channel=self.ch, body=body)
        except Exception as exc:  # noqa: BLE001
            if "422" not in str(exc) and getattr(exc, "rspCode", None) != 422:
                raise TalkError(f"Camera refused to start talk ({exc})") from exc
            # someone else (or a crashed session) is still talking: reset and retry, like the official app
            await self._reset()
            try:
                await bc.send(cmd_id=CMD_TALK_CONFIG, channel=self.ch, body=body)
            except Exception as exc2:  # noqa: BLE001
                raise TalkError(f"Camera is busy talking with another app ({exc2})") from exc2
        self.encoder = AdpcmEncoder(self.fmt.block_bytes)
        self.active = True
        self._task = asyncio.ensure_future(self._sender())
        return self.fmt

    def push_pcm(self, pcm: array.array) -> None:
        if self.active:
            self.loop.call_soon_threadsafe(self._queue.put_nowait, pcm)

    def _raw_write(self, payload: bytes, ext: str) -> bool:
        """Write one talk packet without waiting for the camera's acknowledgement.

        Waiting for each reply (one network round trip per 64 ms block, longer through an NVR) made
        the audio fall behind and stutter. The camera's replies to these packets are simply dropped.
        """
        bc = self.baichuan
        conn = getattr(bc, "_connection", None)
        aes = getattr(bc, "_aes_encrypt", None)
        if conn is None or aes is None or not hasattr(conn, "_write") or not getattr(bc, "_logged_in", True):
            return False
        ext_bytes = aes(ext.encode("utf8"))
        mess_len = len(ext_bytes) + len(payload)
        header = (
            bytes.fromhex(HEADER_MAGIC)
            + CMD_TALK.to_bytes(4, "little")
            + mess_len.to_bytes(4, "little")
            + (self.ch + 1).to_bytes(1, "little") + self._mess_id.to_bytes(3, "little")
            + bytes.fromhex("0000" + "1464")
            + len(ext_bytes).to_bytes(4, "little")
        )
        conn._write(header + ext_bytes + payload, CMD_TALK, None)
        return True

    async def _sender(self) -> None:
        bc = self.baichuan
        ext = BINARY_EXTENSION_XML.format(channel=self.ch)
        play_until = time.monotonic()
        prebuffer: list[bytes] = []
        started = False
        raw_ok = True
        try:
            while True:
                pcm = await self._queue.get()
                blocks = self.encoder.flush() if pcm is None else self.encoder.feed(pcm)
                if not started:
                    # hold back a few blocks so small network hiccups don't cause gaps
                    prebuffer.extend(blocks)
                    if len(prebuffer) < PREBUFFER_BLOCKS and pcm is not None:
                        continue
                    blocks, prebuffer, started = prebuffer, [], True
                for block in blocks:
                    if self._mess_id is None:
                        bc._mess_id = (bc._mess_id + 1) % 16777216
                        self._mess_id = bc._mess_id
                    packet = media_packet(block)
                    if raw_ok:
                        try:
                            raw_ok = self._raw_write(packet, ext)
                        except Exception as exc:  # noqa: BLE001
                            _LOG.debug("Raw talk write failed, falling back: %s", exc)
                            raw_ok = False
                        if raw_ok:
                            self.sent += 1
                    if not raw_ok:
                        await bc.send(
                            cmd_id=CMD_TALK, extension=ext, payload=packet,
                            ch_id=self.ch + 1, mess_id=self._mess_id, retry=1,
                        )
                        self.sent += 1
                    now = time.monotonic()
                    play_until = max(play_until, now) + self.encoder.samples_per_block / self.fmt.sample_rate
                if pcm is None:
                    break
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("Talk stream failed: %s", exc)
            self.error = str(exc)
        finally:
            self.active = False
        # let the camera finish playing what it already has before ending the session
        await asyncio.sleep(max(0.0, play_until - time.monotonic()) + 0.1)

    async def _reset(self) -> None:
        try:
            await self.baichuan.send(cmd_id=CMD_TALK_RESET, channel=self.ch)
        except Exception as exc:  # noqa: BLE001
            _LOG.debug("Talk reset: %s", exc)

    async def stop(self) -> Optional[str]:
        if self._task is not None:
            self.active = False
            self._queue.put_nowait(None)
            try:
                await asyncio.wait_for(self._task, 15)
            except Exception:  # noqa: BLE001
                self._task.cancel()
        await self._reset()
        return self.error


# ---- microphone (Qt) -----------------------------------------------------------------------------------
def make_microphone(on_pcm, target_rate: int):
    """Open the default microphone. Returns (source, io_device, stop()) or raises TalkError.

    ``on_pcm(array('h'))`` gets mono 16-bit samples at ``target_rate``.
    """
    from PySide6.QtMultimedia import QAudioFormat, QAudioSource, QMediaDevices

    device = QMediaDevices.defaultAudioInput()
    if device.isNull():
        raise TalkError("No microphone found")
    fmt = QAudioFormat()
    fmt.setSampleRate(target_rate)
    fmt.setChannelCount(1)
    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    if not device.isFormatSupported(fmt):
        fmt = device.preferredFormat()
    rate, chans, sfmt = fmt.sampleRate(), max(1, fmt.channelCount()), fmt.sampleFormat()
    source = QAudioSource(device, fmt)
    source.setBufferSize(int(rate * chans * fmt.bytesPerSample() * 0.1))
    io = source.start()
    if io is None:
        raise TalkError("Could not open the microphone")
    resampler = _Resampler(rate, target_rate)

    def ready() -> None:
        data = bytes(io.readAll().data())
        if not data:
            return
        pcm = _to_mono_int16(data, sfmt, chans)
        on_pcm(resampler.process(pcm))

    io.readyRead.connect(ready)

    def stop() -> None:
        try:
            io.readyRead.disconnect(ready)
        except (RuntimeError, TypeError):
            pass
        source.stop()

    return source, io, stop


def _to_mono_int16(data: bytes, sfmt, chans: int) -> array.array:
    from PySide6.QtMultimedia import QAudioFormat

    SF = QAudioFormat.SampleFormat
    if sfmt == SF.Float:
        f = array.array("f")
        f.frombytes(data[: len(data) - len(data) % 4])
        vals = [int(max(-1.0, min(1.0, v)) * 32767) for v in f]
    elif sfmt == SF.Int32:
        f = array.array("i")
        f.frombytes(data[: len(data) - len(data) % 4])
        vals = [v >> 16 for v in f]
    elif sfmt == SF.UInt8:
        vals = [(b - 128) << 8 for b in data]
    else:
        f = array.array("h")
        f.frombytes(data[: len(data) - len(data) % 2])
        vals = f
    if sys.byteorder != "little" and sfmt != SF.UInt8:
        pass  # Qt delivers native byte order, which is what array uses
    if chans > 1:
        vals = [sum(vals[i:i + chans]) // chans for i in range(0, len(vals) - chans + 1, chans)]
    return array.array("h", vals)


class _Resampler:
    """Linear-interpolation resampler for speech; keeps phase between chunks."""

    def __init__(self, src: int, dst: int) -> None:
        self.ratio = src / dst
        self.pos = 0.0
        self.last = 0

    def process(self, pcm: array.array) -> array.array:
        if abs(self.ratio - 1.0) < 1e-6:
            return pcm
        out = array.array("h")
        buf = [self.last, *pcm]
        n = len(buf) - 1
        pos = self.pos
        while pos < n:
            i = int(pos)
            frac = pos - i
            out.append(int(buf[i] + (buf[i + 1] - buf[i]) * frac))
            pos += self.ratio
        self.pos = pos - n
        self.last = buf[-1]
        return out
