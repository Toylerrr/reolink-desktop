"""Export any stretch of a day's recordings as one MP4, without re-encoding.

The stretch may start and end anywhere and cross several recordings. Every recorded part is downloaded over
Baichuan, cut to length and joined with ffmpeg. Moments without a recording are left out.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import shutil
import tempfile
from contextlib import aclosing
from pathlib import Path
from typing import Any, Callable, Optional

from reolink_aio.exceptions import UnexpectedDataError

_LOG = logging.getLogger(__name__)

Range = tuple[dt.datetime, dt.datetime]

JOIN_GAP = dt.timedelta(seconds=2)  # recordings this close together are one continuous recording
# The device starts sending at a keyframe after the requested time, so ask for a little more than was selected.
LEAD_IN = dt.timedelta(seconds=2)
# The frame clock is a 32 bit microsecond counter that starts over after 71 minutes, so stay well below that.
MAX_PART = dt.timedelta(minutes=60)


def recorded_ranges(clips: list[dict], start: dt.datetime, end: dt.datetime) -> list[Range]:
    """The parts of start..end that were recorded, in order, with touching and overlapping recordings merged."""
    ranges: list[Range] = []
    for clip in sorted(clips, key=lambda c: c["start"]):
        s, e = max(clip["start"], start), min(clip["end"], end)
        if e <= s:
            continue
        if ranges and s - ranges[-1][1] <= JOIN_GAP:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], e))
        else:
            ranges.append((s, e))
    return ranges


def recorded_seconds(clips: list[dict], start: dt.datetime, end: dt.datetime) -> float:
    return sum((e - s).total_seconds() for s, e in recorded_ranges(clips, start, end))


def plan_parts(clips: list[dict], start: dt.datetime, end: dt.datetime) -> list[Range]:
    """The downloads needed for start..end."""
    parts = []
    lead_ranges = recorded_ranges(clips, start - LEAD_IN, end)
    for s, e in lead_ranges:
        if e <= start:
            continue  # only the lead-in was recorded
        while e - s > MAX_PART:
            parts.append((s, s + MAX_PART))
            s += MAX_PART
        parts.append((s, e))
    return parts


def expected_bytes(clips: list[dict], parts: list[Range]) -> int:
    """Rough download size, from the sizes of the recordings. 0 if the device doesn't tell."""
    total = 0.0
    for clip in clips:
        length = (clip["end"] - clip["start"]).total_seconds()
        used = sum(max(0.0, (min(e, clip["end"]) - max(s, clip["start"])).total_seconds()) for s, e in parts)
        if used and length:
            if not clip["size"]:
                return 0
            total += clip["size"] * used / length
    return int(total)


async def _ffmpeg(ffmpeg: str, *args: str, cwd: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args,
        cwd=cwd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await process.communicate()
    finally:
        if process.returncode is None:  # cancelled
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise RuntimeError(f"Could not write the video: {err.decode(errors='replace').strip()[-150:]}")


def _duration(path: Path) -> float:
    import av

    with av.open(str(path)) as f:
        return (f.duration or 0) / 1_000_000


async def export_range(
    baichuan: Any,
    ch: int,
    clips: list[dict],
    start: dt.datetime,
    end: dt.datetime,
    target: Path,
    ffmpeg: str,
    progress: Optional[Callable[[int, int], None]] = None,
) -> float:
    """Save start..end to target and return the length of the video in seconds.

    Works in a temporary folder next to the target, so a failed or cancelled export leaves nothing behind.
    """
    parts = plan_parts(clips, start, end)
    if not parts:
        raise ValueError("Nothing was recorded in this range")
    stream = clips[0]["stream"]
    total = expected_bytes(clips, parts)
    done = 0
    tmp = Path(tempfile.mkdtemp(prefix=".reolink-export-", dir=target.parent))
    try:
        names: list[str] = []
        for i, (s, e) in enumerate(parts):
            raw = tmp / f"raw{i}.mp4"
            try:
                with open(raw, "wb") as fh:
                    async with aclosing(baichuan.stream_mp4(ch, s, e, stream, ffmpeg)) as chunks:
                        async for chunk in chunks:
                            fh.write(chunk)
                            done += len(chunk)
                            if progress:
                                progress(min(done, total), total) if total else progress(done, 0)
            except UnexpectedDataError as err:
                if len(parts) == 1:
                    raise
                _LOG.warning("Export: no usable video between %s and %s: %s", s, e, err)
                continue
            # some devices keep sending until the end of the recording
            length = f"{(e - s).total_seconds():.3f}"
            await _ffmpeg(ffmpeg, "-i", raw.name, "-t", length, "-map", "0", "-c", "copy",
                          "-movflags", "+faststart", f"part{i}.mp4", cwd=tmp)
            raw.unlink()
            names.append(f"part{i}.mp4")
        if not names:
            raise RuntimeError("The device sent no video for this range")
        result = tmp / names[0]
        if len(names) > 1:
            (tmp / "list.txt").write_text("".join(f"file '{n}'\n" for n in names), encoding="ascii")
            result = tmp / "joined.mp4"
            await _ffmpeg(ffmpeg, "-f", "concat", "-i", "list.txt", "-map", "0", "-c", "copy",
                          "-movflags", "+faststart", result.name, cwd=tmp)
        seconds = await asyncio.to_thread(_duration, result)
        os.replace(result, target)
        return seconds
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
