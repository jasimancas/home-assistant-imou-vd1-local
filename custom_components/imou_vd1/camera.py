"""Camera entity: snapshots and an MJPEG live view decoded from the
camera's DHAV stream with ffmpeg, fed straight from the Broadcaster."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from aiohttp import web
from homeassistant.components.camera import Camera
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_aiohttp_proxy_stream
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN, MODE_ON_DEMAND, ON_DEMAND_IDLE_TIMEOUT
from .entity import ImouVd1Entity
from .stream import _QueueSink

_LOGGER = logging.getLogger(__name__)

SNAPSHOT_TIMEOUT = 10.0
SNAPSHOT_CACHE_SECONDS = 2.0
MJPEG_FPS = 10
MJPEG_WIDTH = 1280
WAKE_CONNECT_TIMEOUT = 15.0


class _StdinWriter:
    """Gives an ffmpeg process's stdin the async write() that _QueueSink
    expects from an aiohttp response."""

    def __init__(self, stdin: asyncio.StreamWriter) -> None:
        self._stdin = stdin

    async def write(self, data: bytes) -> None:
        self._stdin.write(data)
        await self._stdin.drain()


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    conn = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ImouVd1Camera(hass, conn, entry)])


class ImouVd1Camera(ImouVd1Entity, Camera):
    _attr_name = None
    _attr_brand = "Imou"
    _attr_model = "VD1"

    def __init__(self, hass: HomeAssistant, conn, entry: ConfigEntry) -> None:
        ImouVd1Entity.__init__(self, conn, entry)
        Camera.__init__(self)
        self._attr_unique_id = f"{entry.entry_id}_camera"
        self._ffmpeg = get_ffmpeg_manager(hass)
        self._snapshot: bytes | None = None
        self._snapshot_at = 0.0
        self._snapshot_lock = asyncio.Lock()
        self._idle_unsub = None

    def _current_mode(self) -> str:
        return self.hass.data.get(DOMAIN, {}).get(
            f"{self._entry.entry_id}_mode", "continuous"
        )

    async def _ensure_stream(self) -> None:
        if self._conn.is_connected:
            return
        _LOGGER.info("On-demand: waking camera and connecting")
        await asyncio.wait_for(
            self.hass.async_add_executor_job(self._conn.wake_and_connect),
            timeout=WAKE_CONNECT_TIMEOUT,
        )
        await asyncio.sleep(2.0)

    def _reset_idle_timer(self) -> None:
        if self._current_mode() != MODE_ON_DEMAND:
            return
        if self._idle_unsub is not None:
            self._idle_unsub()
        self._idle_unsub = async_call_later(
            self.hass, ON_DEMAND_IDLE_TIMEOUT, self._idle_expired
        )

    @callback
    def _idle_expired(self, _now) -> None:
        self._idle_unsub = None
        if self._current_mode() != MODE_ON_DEMAND:
            return
        _LOGGER.info("On-demand idle timeout, suspending stream")
        self.hass.async_add_executor_job(self._conn.suspend)

    async def _start_ffmpeg(self, output_args: list[str]):
        """Starts ffmpeg reading DHAV on stdin and attaches a feeder to
        the Broadcaster. Returns (process, cleanup coroutine)."""
        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg.binary,
            "-hide_banner", "-loglevel", "error",
            "-f", "dhav", "-i", "pipe:0",
            *output_args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        sink = _QueueSink(_StdinWriter(proc.stdin), asyncio.get_running_loop())
        broadcaster = self._conn.open_stream()
        broadcaster.add_client(sink, seed=True)

        async def feed() -> None:
            # Ends by raising once ffmpeg has exited and its stdin is gone.
            with contextlib.suppress(Exception):
                await sink.run()

        task = asyncio.create_task(feed())

        async def cleanup() -> None:
            broadcaster.remove_client(sink)
            sink.close()
            task.cancel()
            # CancelledError is a BaseException: let it out here and it
            # aborts the whole HTTP request, leaving the client an empty reply.
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await task
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

        return proc, cleanup

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        async with self._snapshot_lock:
            if self._snapshot and time.monotonic() - self._snapshot_at < SNAPSHOT_CACHE_SECONDS:
                return self._snapshot

            if self._current_mode() == MODE_ON_DEMAND:
                await self._ensure_stream()

            gop = self._conn.open_stream().gop()
            image = await self._decode_latest(gop, width) if gop else None
            if image is None:
                image = await self._wait_for_frame(width)

            if image:
                self._snapshot = image
                self._snapshot_at = time.monotonic()

            self._reset_idle_timer()
            return image or self._snapshot

    @staticmethod
    def _scale(width: int | None) -> list[str]:
        return [f"scale={int(width)}:-2"] if width else []

    async def _decode_latest(self, gop: bytes, width: int | None) -> bytes | None:
        """Decodes the cached GOP (newest keyframe up to now) and keeps
        only its last frame, so the picture is current rather than as
        old as the keyframe. Encoding every frame to JPEG is what costs
        on a small CPU, hence fps=2: the result is at most half a second
        behind."""
        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg.binary,
            "-hide_banner", "-loglevel", "error",
            "-f", "dhav", "-i", "pipe:0",
            "-an", "-vf", ",".join(["fps=2", *self._scale(width)]),
            "-q:v", "3", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(gop), SNAPSHOT_TIMEOUT)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            _LOGGER.warning("Timed out decoding the cached video")
            return None
        # Back-to-back JPEGs; keep the last one.
        start = out.rfind(b"\xff\xd8\xff")
        return out[start:] if start != -1 else None

    async def _wait_for_frame(self, width: int | None) -> bytes | None:
        """No cached keyframe yet (video just reconnected): wait for the
        next one on the live stream."""
        args = ["-frames:v", "1", "-an"]
        if width:
            args += ["-vf", self._scale(width)[0]]
        args += ["-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1"]

        proc, cleanup = await self._start_ffmpeg(args)
        try:
            return await asyncio.wait_for(proc.stdout.read(), SNAPSHOT_TIMEOUT) or None
        except asyncio.TimeoutError:
            _LOGGER.warning("Timed out waiting for a frame from the camera")
            return None
        finally:
            await cleanup()

    async def handle_async_mjpeg_stream(self, request: web.Request) -> web.StreamResponse | None:
        if self._current_mode() == MODE_ON_DEMAND:
            await self._ensure_stream()

        proc, cleanup = await self._start_ffmpeg(
            [
                "-an",
                "-vf", f"fps={MJPEG_FPS},scale={MJPEG_WIDTH}:-2",
                "-q:v", "5",
                "-f", "mpjpeg", "pipe:1",
            ]
        )
        try:
            result = await async_aiohttp_proxy_stream(
                self.hass,
                request,
                proc.stdout,
                "multipart/x-mixed-replace;boundary=ffmpeg",
            )
            return result
        finally:
            await cleanup()
            self._reset_idle_timer()
