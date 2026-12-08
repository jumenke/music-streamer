"""Find and control Chromecast speakers (e.g. Xiaomi Mi Smart Speaker)."""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from typing import Callable

import pychromecast
import zeroconf
from pychromecast.controllers.media import METADATA_TYPE_MUSICTRACK, MediaStatusListener
from pychromecast.controllers.receiver import CastStatusListener
from pychromecast.error import PyChromecastError
from pychromecast.socket_client import ConnectionStatusListener

from .i18n import Message, TextError, log_text

log = logging.getLogger("music_streamer.speakers")

APP_MEDIA_RECEIVER = "CC1AD845"
TYPE_ORDER = {"audio": 0, "group": 1, "cast": 2}


class CastError(TextError):
    """Speaker error. The message is meant for people (shown in the web interface)."""


class SpeakerDirectory:
    """Finds Cast devices via mDNS and fixed IP addresses."""

    def __init__(self, loop: asyncio.AbstractEventLoop, on_change: Callable[[], None],
                 known_hosts: list[str], use_mdns: bool = True):
        self._loop = loop
        self._on_change = on_change
        self._known_hosts = known_hosts
        self._use_mdns = use_mdns
        self.zconf: zeroconf.Zeroconf | None = None
        self.browser: pychromecast.CastBrowser | None = None
        self.devices: dict[str, pychromecast.models.CastInfo] = {}

    def start(self) -> None:
        if self._use_mdns:
            try:
                self.zconf = zeroconf.Zeroconf()
            except Exception as exc:  # e.g. no multicast possible
                log.warning(log_text("log.mdns_failed", error=exc))
                self.zconf = None
        if not self.zconf and not self._known_hosts:
            log.warning(log_text("log.no_discovery"))
            return
        listener = pychromecast.SimpleCastListener(
            add_callback=self._changed,
            remove_callback=lambda uuid, service, info: self._changed(uuid, service),
            update_callback=self._changed,
        )
        self.browser = pychromecast.CastBrowser(listener, self.zconf, self._known_hosts or None)
        self.browser.start_discovery()
        log.info(log_text("log.discovery", mdns=log_text("log.on" if self.zconf else "log.off"),
                          hosts=", ".join(self._known_hosts) or log_text("log.none")))

    def stop(self) -> None:
        if self.browser:
            try:
                self.browser.stop_discovery()
            except Exception:  # pragma: no cover - does not matter on shutdown
                pass
        elif self.zconf:
            self.zconf.close()

    def _changed(self, *_args) -> None:
        # called from a zeroconf/pychromecast thread
        try:
            self._loop.call_soon_threadsafe(self._refresh)
        except RuntimeError:
            pass

    def _refresh(self) -> None:
        if not self.browser:
            return
        self.devices = {str(uuid): info for uuid, info in list(self.browser.devices.items())}
        self._on_change()

    def get(self, speaker_id: str):
        return self.devices.get(speaker_id)

    def list(self) -> list[dict]:
        speakers = []
        for speaker_id, info in self.devices.items():
            speakers.append({
                "id": speaker_id,
                "name": info.friendly_name or "",   # the web interface shows a placeholder
                "model": info.model_name or "",
                "type": info.cast_type or "cast",
                "host": info.host,
            })
        speakers.sort(key=lambda s: (TYPE_ORDER.get(s["type"], 3), s["name"].lower()))
        return speakers


class CastOutput(MediaStatusListener, CastStatusListener, ConnectionStatusListener):
    """The selected speaker. All commands run in threads, events go to the jukebox."""

    def __init__(self, info, zconf, loop: asyncio.AbstractEventLoop,
                 emit: Callable[["CastOutput", str, dict], None]):
        self.info = info
        self.id = str(info.uuid)
        self.name = info.friendly_name or log_text("server.speaker")
        self._zconf = zconf
        self._loop = loop
        self._emit = emit
        self.cast: pychromecast.Chromecast | None = None
        self.closed = False

    # ------------------------------------------------------------ connection
    async def connect(self, timeout: float = 15) -> None:
        def _connect():
            cast = pychromecast.get_chromecast_from_cast_info(
                self.info, self._zconf, tries=None, retry_wait=3, timeout=10)
            cast.register_status_listener(self)
            cast.register_connection_listener(self)
            cast.media_controller.register_status_listener(self)
            try:
                cast.wait(timeout=timeout)
            except Exception:
                cast.disconnect(timeout=0)
                raise
            return cast

        try:
            self.cast = await asyncio.to_thread(_connect)
        except Exception as exc:
            log.warning(log_text("log.connect_failed", speaker=self.name, error=exc))
            raise CastError("msg.cast.unreachable", speaker=self.name) from None
        status = self.cast.status
        if status is not None:
            self.new_cast_status(status)
        log.info(log_text("log.connected", speaker=self.name, model=self.info.model_name, host=self.cast.socket_client.host))

    async def close(self, release: bool = True) -> None:
        self.closed = True
        cast = self.cast
        if not cast:
            return

        def _close():
            try:
                if release and cast.status is not None and cast.status.app_id == APP_MEDIA_RECEIVER:
                    cast.quit_app(timeout=5)
            except Exception:
                pass
            try:
                cast.disconnect(timeout=3)
            except Exception:
                pass

        await asyncio.to_thread(_close)

    def local_address(self) -> str:
        """IP address of this server as the speaker sees it."""
        host = self.cast.socket_client.host if self.cast else self.info.host
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((host, 8009))
            return sock.getsockname()[0]
        finally:
            sock.close()

    # ------------------------------------------------------------- commands
    async def load(self, url: str, mime: str, *, title: str, artist: str, image: str | None,
                   position: float, autoplay: bool) -> None:
        cast = self._require()

        def _load():
            done = threading.Event()
            answer: dict = {}

            def callback(ok, data):
                answer["ok"], answer["data"] = ok, data or {}
                done.set()

            metadata = {"metadataType": METADATA_TYPE_MUSICTRACK, "title": title or log_text("server.unknown_title")}
            if artist:
                metadata["artist"] = artist
            if image:
                metadata["images"] = [{"url": image}]
            cast.media_controller.play_media(
                url, mime, current_time=max(0.0, float(position or 0)), autoplay=autoplay,
                stream_type="BUFFERED", metadata=metadata, callback_function=callback)
            if not done.wait(30):
                raise CastError("msg.cast.no_answer", speaker=self.name)
            reply_type = answer["data"].get("type")
            if not answer["ok"] or reply_type in ("LOAD_FAILED", "LOAD_CANCELLED", "INVALID_REQUEST", "ERROR"):
                code = answer["data"].get("detailedErrorCode") or answer["data"].get("reason") or reply_type
                raise CastError("msg.cast.load_failed", speaker=self.name, code=code or Message("msg.cast.unknown"))

        await self._call(_load)

    async def play(self) -> None:
        await self._call(lambda: self._require().media_controller.play(timeout=10))

    async def pause(self) -> None:
        await self._call(lambda: self._require().media_controller.pause(timeout=10))

    async def seek(self, position: float) -> None:
        await self._call(lambda: self._require().media_controller.seek(position, timeout=10))

    async def stop(self) -> None:
        await self._call(lambda: self._require().media_controller.stop(timeout=10))

    async def set_volume(self, level: float) -> None:
        await self._call(lambda: self._require().set_volume(level, timeout=10))

    async def refresh(self) -> None:
        """Ask for the status again (the answer arrives as an event)."""
        try:
            await self._call(lambda: self._require().media_controller.update_status())
        except CastError:
            pass

    def has_session(self, content_id: str | None) -> bool:
        cast = self.cast
        if not cast or not content_id:
            return False
        status = cast.media_controller.status
        return status.content_id == content_id and status.media_session_id is not None and \
            status.player_state in ("PLAYING", "PAUSED", "BUFFERING")

    def _require(self):
        if not self.cast or self.closed:
            raise CastError("msg.cast.not_connected", speaker=self.name)
        return self.cast

    async def _call(self, func) -> None:
        try:
            await asyncio.to_thread(func)
        except CastError:
            raise
        except PyChromecastError as exc:
            log.info("%s: %s", self.name, exc)
            raise CastError("msg.cast.rejected", speaker=self.name) from None
        except Exception as exc:
            log.warning(log_text("log.cast_unexpected", speaker=self.name, error=repr(exc)))
            raise CastError("msg.cast.failed", speaker=self.name) from None

    # ------------------------------------------- callbacks (pychromecast thread)
    def _post(self, kind: str, data: dict) -> None:
        if self.closed:
            return
        data["ts"] = time.time()
        try:
            self._loop.call_soon_threadsafe(self._emit, self, kind, data)
        except RuntimeError:
            pass

    def new_media_status(self, status) -> None:
        self._post("media", {
            "player_state": status.player_state,
            "current_time": status.current_time or 0.0,
            "content_id": status.content_id,
            "idle_reason": status.idle_reason,
            "duration": status.duration,
        })

    def load_media_failed(self, queue_item_id: int, error_code: int) -> None:
        self._post("load_failed", {"code": error_code})

    def new_cast_status(self, status) -> None:
        self._post("cast", {
            "app_id": status.app_id,
            "app_name": status.display_name,
            "volume": status.volume_level,
            "muted": status.volume_muted,
        })

    def new_connection_status(self, status) -> None:
        self._post("connection", {"status": status.status})
