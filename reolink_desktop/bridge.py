"""Runs an asyncio event loop in a background thread and hands results back to Qt.

reolink_aio is fully async (aiohttp). Qt has its own event loop, so instead of
mixing the two we keep a dedicated asyncio loop in a worker thread and submit
coroutines to it. Completion callbacks are delivered on the Qt GUI thread via a
queued signal, so callbacks may touch widgets safely.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from typing import Any, Awaitable, Callable, Optional

from PySide6.QtCore import QObject, Signal, Slot

_LOG = logging.getLogger(__name__)

Callback = Optional[Callable[[Any], None]]


class AsyncBridge(QObject):
    _finished = Signal(object, object, object)

    def __init__(self) -> None:
        super().__init__()
        # Default loop (Proactor on Windows): needed to run ffmpeg subprocesses for playback.
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="asyncio-loop", daemon=True)
        self._thread.start()
        self._finished.connect(self._dispatch)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro: Awaitable[Any], on_done: Callback = None, on_error: Callback = None) -> concurrent.futures.Future:
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        fut.add_done_callback(lambda f: self._finished.emit(f, on_done, on_error))
        return fut

    @Slot(object, object, object)
    def _dispatch(self, fut: concurrent.futures.Future, on_done: Callback, on_error: Callback) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            if on_error:
                on_error(exc)
            else:
                _LOG.error("Background task failed: %s", exc)
            return
        if on_done:
            on_done(fut.result())

    def run_sync(self, coro: Awaitable[Any], timeout: float = 10) -> Any:
        """Block until a coroutine finishes (only used at shutdown)."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=3)
