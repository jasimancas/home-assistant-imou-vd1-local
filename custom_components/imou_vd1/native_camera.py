"""Private DHAV bridge for native Home Assistant HLS playback."""
from __future__ import annotations

import asyncio
import hmac
import logging
import secrets

from aiohttp import BasicAuth, web
from homeassistant.components.camera import CameraEntityFeature

from .camera import ImouVd1Camera
from .stream import _QueueSink

_LOGGER = logging.getLogger(__name__)


class NativeImouVd1Camera(ImouVd1Camera):
    """Keep the existing entity and JPEG snapshots; use native HLS for live video."""

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, hass, conn, entry):
        super().__init__(hass, conn, entry)
        self.stream_options["use_wallclock_as_timestamps"] = True
        self._native_runner = None
        self._native_url = None
        self._native_lock = asyncio.Lock()
        self._native_connect_lock = asyncio.Lock()
        self._native_clients = 0
        self._native_closing = False
        self._native_password = secrets.token_hex(32)

    async def _async_get_supported_webrtc_provider(self, fn):
        # HA Core 2026.12.1: DHAV is not a native go2rtc source.
        # Advertise HLS only for this entity; leave other cameras untouched.
        return None

    async def stream_source(self) -> str | None:
        async with self._native_lock:
            if self._native_closing:
                return None
            if self._native_url is None:
                app = web.Application()
                app.router.add_get("/live.dhav", self._serve_native, allow_head=False)
                runner = web.AppRunner(
                    app, access_log=None, handler_cancellation=True,
                    shutdown_timeout=2.0,
                )
                await runner.setup()
                try:
                    site = web.TCPSite(runner, "127.0.0.1", 0)
                    await site.start()
                    port = runner.addresses[0][1]
                except BaseException:
                    await runner.cleanup()
                    raise
                self._native_runner = runner
                self._native_url = (
                    f"http://imou:{self._native_password}@127.0.0.1:{port}/live.dhav"
                )
            return self._native_url

    async def handle_async_mjpeg_stream(self, request):
        """Disable continuous MJPEG encoding; JPEG snapshots remain available."""
        raise web.HTTPServiceUnavailable(text="MJPEG disabled. Use native HLS streaming.")

    async def _ensure_stream(self):
        async with self._native_connect_lock:
            await super()._ensure_stream()

    def _reset_idle_timer(self):
        # Keep a native viewer alive even if a snapshot timer expires.
        if self._native_closing or self._native_clients:
            if self._idle_unsub is not None:
                self._idle_unsub()
                self._idle_unsub = None
            return
        super()._reset_idle_timer()

    def _idle_expired(self, now):
        if self._native_clients or self._native_closing:
            self._idle_unsub = None
            return
        super()._idle_expired(now)

    def _authorized(self, request):
        try:
            auth = BasicAuth.decode(request.headers.get("Authorization", ""))
            user_ok = hmac.compare_digest(auth.login.encode(), b"imou")
            password_ok = hmac.compare_digest(
                auth.password.encode(), self._native_password.encode()
            )
            return user_ok and password_ok
        except (ValueError, UnicodeError, TypeError):
            return False

    async def _serve_native(self, request):
        # This listener is not mounted on HA's public HTTP server.
        if request.remote != "127.0.0.1":
            raise web.HTTPForbidden()
        if not self._authorized(request):
            raise web.HTTPUnauthorized(headers={
                "WWW-Authenticate": 'Basic realm="Imou VD1 local"',
                "Cache-Control": "no-store",
            })
        if self._native_closing:
            raise web.HTTPServiceUnavailable()

        self._native_clients += 1
        self._reset_idle_timer()
        broadcaster = None
        sink = None
        try:
            if not self._conn.is_connected:
                try:
                    await self._ensure_stream()
                except (TimeoutError, OSError):
                    raise web.HTTPServiceUnavailable(text="Camera unavailable")
            response = web.StreamResponse(headers={
                "Content-Type": "application/octet-stream",
                "Cache-Control": "no-store",
            })
            sink = _QueueSink(response, asyncio.get_running_loop())
            broadcaster = self._conn.open_stream()
            broadcaster.add_client(sink, seed=True)
            # Do not advertise a successful stream before bytes arrive.
            try:
                await asyncio.wait_for(sink._wakeup.wait(), timeout=12.0)
            except TimeoutError:
                raise web.HTTPServiceUnavailable(text="No camera video")
            await response.prepare(request)
            try:
                await sink.run()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                pass
            return response
        finally:
            if broadcaster is not None and sink is not None:
                broadcaster.remove_client(sink)
            if sink is not None:
                sink.close()
            self._native_clients -= 1
            self._reset_idle_timer()

    async def async_will_remove_from_hass(self):
        self._native_closing = True
        self._reset_idle_timer()
        async with self._native_lock:
            if self._native_runner is not None:
                await self._native_runner.cleanup()
                self._native_runner = None
                self._native_url = None
        if self.stream is not None:
            await self.stream.stop()
        await super().async_will_remove_from_hass()
