"""ffmpeg lookup and a tiny local HTTP server that serves recordings as HLS while they download.

Reolink NVRs/cameras are most reliably read through their Baichuan protocol (the same one the official
app uses). reolink_aio downloads a recording that way and remuxes it with ffmpeg into HLS segments.
We serve those segments on 127.0.0.1 so Qt's media player can play and seek them while the download runs.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import subprocess
import sys
import tempfile
from contextlib import aclosing
from pathlib import Path
from typing import AsyncGenerator, Optional

from aiohttp import web

_LOG = logging.getLogger(__name__)
WAIT_FOR_FILE_S = 60


def find_ffmpeg() -> Optional[str]:
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return shutil.which("ffmpeg")


def hide_subprocess_windows() -> None:
    """On Windows, stop ffmpeg from flashing a console window when the app runs without one."""
    if sys.platform != "win32":
        return
    original = asyncio.create_subprocess_exec

    async def create_subprocess_exec(*args, **kwargs):
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
        return await original(*args, **kwargs)

    asyncio.create_subprocess_exec = create_subprocess_exec  # type: ignore[assignment]


class _Session:
    def __init__(self, files: AsyncGenerator[tuple[str, bytes], None]) -> None:
        self.token = secrets.token_hex(8)
        self.dir = Path(tempfile.mkdtemp(prefix="reolink-hls-"))
        self.names: set[str] = set()
        self.finished = False
        self.error: Optional[BaseException] = None
        self._cond = asyncio.Condition()
        self._task = asyncio.create_task(self._run(files))

    async def _run(self, files) -> None:
        try:
            async with aclosing(files) as gen:
                async for name, data in gen:
                    await asyncio.to_thread((self.dir / name).write_bytes, data)
                    self.names.add(name)
                    async with self._cond:
                        self._cond.notify_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("Recording download failed: %s", exc)
            self.error = exc
        finally:
            self.finished = True
            async with self._cond:
                self._cond.notify_all()

    async def wait_for(self, name: str) -> Optional[Path]:
        async with self._cond:
            try:
                await asyncio.wait_for(self._cond.wait_for(lambda: name in self.names or self.finished), WAIT_FOR_FILE_S)
            except asyncio.TimeoutError:
                return None
        return self.dir / name if name in self.names else None

    async def close(self) -> None:
        self._task.cancel()
        try:
            await self._task
        except BaseException:  # noqa: BLE001
            pass
        shutil.rmtree(self.dir, ignore_errors=True)


class HlsServer:
    """One playback at a time (NVRs allow only one recording download at once)."""

    def __init__(self) -> None:
        self._runner: Optional[web.AppRunner] = None
        self._port = 0
        self._session: Optional[_Session] = None
        self._lock = asyncio.Lock()

    async def _ensure_started(self) -> None:
        if self._runner is not None:
            return
        app = web.Application()
        app.router.add_get("/{token}/{name}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self._port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    async def start(self, files: AsyncGenerator[tuple[str, bytes], None]) -> str:
        async with self._lock:
            await self._ensure_started()
            if self._session is not None:
                await self._session.close()
            self._session = _Session(files)
            return f"http://127.0.0.1:{self._port}/{self._session.token}/playlist.m3u8"

    async def stop(self) -> None:
        async with self._lock:
            if self._session is not None:
                await self._session.close()
                self._session = None

    def last_error(self) -> Optional[BaseException]:
        return self._session.error if self._session else None

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        session = self._session
        if session is None or request.match_info["token"] != session.token:
            raise web.HTTPNotFound()
        name = request.match_info["name"]
        if "/" in name or "\\" in name or name.startswith("."):
            raise web.HTTPNotFound()
        path = await session.wait_for(name)
        if path is None:
            raise web.HTTPNotFound()
        ctype = "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp4"
        return web.Response(body=await asyncio.to_thread(path.read_bytes), content_type=ctype)


HLS = HlsServer()
