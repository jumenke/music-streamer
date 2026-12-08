"""The jukebox: shared playlist, caching and playback on speakers or in the browser."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import secrets
import time
import unicodedata
from dataclasses import asdict, dataclass, fields
from urllib.parse import quote

import aiohttp

from .config import Config
from .fetcher import Fetcher, FetchError
from .i18n import Message, TextError, log_text
from .links import Link, parse_link, youtube_images
from .security import Auth
from .speakers import APP_MEDIA_RECEIVER, CastError, CastOutput, SpeakerDirectory

log = logging.getLogger("music_streamer.jukebox")

BROWSER = "browser"
IDLE_PAUSE_SECONDS = 20


class ActionError(TextError):
    """Action not possible. The message is meant for people (shown in the web interface)."""

    def __init__(self, key: str | Message, status: int = 400, **params):
        super().__init__(key, **params)
        self.status = status


def new_id() -> str:
    return secrets.token_hex(5)


def clean_name(name: str | None) -> str:
    name = unicodedata.normalize("NFC", str(name or ""))
    name = "".join(ch for ch in name if not unicodedata.category(ch).startswith("C"))
    return " ".join(name.split())[:32]


@dataclass
class Item:
    id: str
    url: str
    source: str
    added_by: str
    added_at: float
    title: str = ""
    artist: str = ""
    duration: float | None = None
    thumbnail: str | None = None
    artwork: str | None = None
    media_key: str | None = None
    file: str | None = None
    mime: str | None = None
    status: str = "waiting"          # resolving | waiting | downloading | ready | error
    progress: float = 0.0
    error: dict | str | None = None  # message {key, params}; plain text from older versions
    played_at: float | None = None

    PUBLIC = ("id", "url", "source", "added_by", "added_at", "title", "artist", "duration",
              "thumbnail", "artwork", "status", "progress", "error", "played_at")

    def public(self) -> dict:
        data = {name: getattr(self, name) for name in self.PUBLIC}
        data["media"] = f"/media/{quote(self.file)}" if self.status == "ready" and self.file else None
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Item":
        names = {f.name for f in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in names})

    def copy_for(self, added_by: str) -> "Item":
        clone = Item(**asdict(self))
        clone.id = new_id()
        clone.added_by = added_by
        clone.added_at = time.time()
        clone.played_at = None
        if clone.status != "ready":
            clone.status, clone.progress, clone.error = "waiting", 0.0, None
        return clone

    def apply_meta(self, meta: dict) -> None:
        if meta.get("url"):
            self.url = meta["url"]
        if meta.get("title"):
            self.title = meta["title"]
        if meta.get("artist"):
            self.artist = meta["artist"]
        if meta.get("duration"):
            self.duration = meta["duration"]
        if meta.get("thumbnail"):
            self.thumbnail = meta["thumbnail"]
        if meta.get("artwork"):
            self.artwork = meta["artwork"]
        if meta.get("media_key"):
            self.media_key = meta["media_key"]


class Jukebox:
    def __init__(self, cfg: Config, fetcher: Fetcher, auth: Auth | None = None):
        self.cfg = cfg
        self.fetcher = fetcher
        self.auth = auth
        self.speakers: SpeakerDirectory | None = None
        self.loop: asyncio.AbstractEventLoop | None = None

        self.items: dict[str, Item] = {}
        self.queue: list[str] = []
        self.current: str | None = None
        self.history: list[str] = []         # newest first
        self.url_index: dict[str, str] = {}  # link -> cache key
        self.media_meta: dict[str, dict] = {}  # cache key -> title, artist, duration, pictures

        self.state = "stopped"               # stopped | playing | paused (what the people want)
        self.position = 0.0
        self.position_at = time.time()
        self.buffering = False
        self.repeat = False

        self.output: CastOutput | None = None  # None = browser only
        self.output_id = BROWSER
        self.output_state = "ok"              # ok | connecting | error
        self.output_message: Message | None = None
        self.preferred_output = BROWSER
        self.volume: float | None = None
        self.muted = False
        self.notice: dict | None = None

        self.clients: dict[str, dict] = {}
        self.rev = 0
        self.warnings: list[Message] = []

        self._subscribers: set[asyncio.Queue] = set()
        self._lock = asyncio.Lock()
        self._gen = 0
        self._expected: str | None = None     # contentId the speaker is supposed to play right now
        self._confirmed = False               # the speaker has confirmed this contentId
        self._end_handle: asyncio.TimerHandle | None = None
        self._idle_handle: asyncio.TimerHandle | None = None
        self._broadcast_handle: asyncio.TimerHandle | None = None
        self._save_handle: asyncio.TimerHandle | None = None
        self._wake = asyncio.Event()
        self._inflight: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._workers: list[asyncio.Task] = []
        self._http: aiohttp.ClientSession | None = None
        self._restore_output: str | None = None

    # ================================================================== lifecycle
    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.fetcher.prepare()
        self._load_state()
        self._trim_cache()
        version = await self.fetcher.detect_version()
        self._check_tools(version)
        self._http = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=8),
            headers={"User-Agent": "Mozilla/5.0 (music-streamer)"},
        )
        self.speakers = SpeakerDirectory(self.loop, self._speakers_changed, self.cfg.speaker_hosts, self.cfg.discovery)
        await asyncio.to_thread(self.speakers.start)
        for number in range(self.cfg.download_workers):
            self._workers.append(asyncio.create_task(self._download_worker(), name=f"download-{number}"))
        self._workers.append(asyncio.create_task(self._watchdog(), name="watchdog"))
        for item in list(self.items.values()):
            if item.status == "resolving":
                self._spawn(self._resolve(item.id))
            elif item.status == "ready" and not item.duration:
                self._spawn(self._fill_duration(item))
        self._wake.set()

    async def stop(self) -> None:
        for task in self._workers + list(self._tasks):
            task.cancel()
        self._save_now()
        if self.output:
            try:
                await asyncio.wait_for(self.output.close(release=True), 8)
            except Exception:
                pass
        if self.speakers:
            await asyncio.to_thread(self.speakers.stop)
        if self._http:
            await self._http.close()

    def close_subscribers(self) -> None:
        for queue in list(self._subscribers):
            self._offer(queue, None)

    def _check_tools(self, version: str | None) -> None:
        warnings = []
        if not version:
            warnings.append(Message("msg.tool.ytdlp_missing"))
        if not self.cfg.js_runtime:
            warnings.append(Message("msg.tool.deno_missing"))
        if not self.cfg.ffmpeg:
            warnings.append(Message("msg.tool.ffmpeg_missing"))
        self.warnings = warnings
        for warning in warnings:
            log.warning(str(warning))
        log.info(log_text("log.tools", ytdlp=version or log_text("log.missing"),
                          js=self.cfg.js_runtime or log_text("log.none"), ffmpeg=self.cfg.ffmpeg or log_text("log.missing")))

    # =========================================================== state and updates
    def current_item(self) -> Item | None:
        return self.items.get(self.current) if self.current else None

    def current_position(self) -> float:
        position = self.position
        if self.state == "playing" and not self.buffering:
            position += time.time() - self.position_at
        item = self.current_item()
        if item and item.duration:
            position = min(position, item.duration)
        return max(0.0, position)

    def listener_count(self) -> int:
        return sum(1 for client in self.clients.values() if client["listening"])

    def snapshot(self) -> dict:
        item = self.current_item()
        people: dict[str, bool] = {}
        for client in self.clients.values():
            people[client["name"]] = people.get(client["name"], False) or client["listening"]
        output_name = "Browser"
        if self.output_id != BROWSER:
            info = self.speakers.get(self.output_id) if self.speakers else None
            output_name = (self.output.name if self.output else None) or (info.friendly_name if info else "")
        return {
            "rev": self.rev,
            "server_time": time.time(),
            "title": self.cfg.title,
            "player": {
                "state": self.state,
                "buffering": bool(item) and (self.buffering or item.status != "ready"),
                "position": self.current_position(),
                "repeat": self.repeat,
                "notice": self.notice,
            },
            "output": {
                "id": self.output_id,
                "name": output_name,
                "kind": "cast" if self.output_id != BROWSER else "browser",
                "state": self.output_state,
                "message": self.output_message.to_json() if self.output_message else None,
                "volume": self.volume,
                "muted": self.muted,
            },
            "current": self._public(item) if item else None,
            "queue": [self._public(self.items[i]) for i in self.queue],
            "history": [self._public(self.items[i]) for i in self.history],
            "speakers": self.speakers.list() if self.speakers else [],
            "people": [{"name": n, "listening": on} for n, on in sorted(people.items(), key=lambda p: p[0].lower())],
            "listeners": self.listener_count(),
            "warnings": [warning.to_json() for warning in self.warnings],
        }

    def _public(self, item: Item) -> dict:
        data = item.public()
        if data["media"] and self.auth:
            data["media"] += "?t=" + self.auth.media_token(item.file)
        return data

    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        self._subscribers.add(queue)
        self._offer(queue, self._payload())
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    @staticmethod
    def _offer(queue: asyncio.Queue, payload) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        queue.put_nowait(payload)

    def _payload(self) -> str:
        return json.dumps(self.snapshot(), ensure_ascii=False, separators=(",", ":"))

    def _changed(self, save: bool = True) -> None:
        self.rev += 1
        if self.loop is None:
            return
        if self._broadcast_handle is None:
            self._broadcast_handle = self.loop.call_later(0.08, self._broadcast)
        if save and self._save_handle is None:
            self._save_handle = self.loop.call_later(1.5, self._save_now)

    def _broadcast(self) -> None:
        self._broadcast_handle = None
        if not self._subscribers:
            return
        payload = self._payload()
        for queue in list(self._subscribers):
            self._offer(queue, payload)

    def _notify(self, message: Message) -> None:
        self.notice = {**message.to_json(), "ts": time.time()}
        log.info(log_text("log.notice", text=message))

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc and not isinstance(exc, (ActionError, CastError, FetchError)):
            log.error(log_text("log.task_failed"), exc_info=exc)

    # ===================================================================== saving
    def _save_now(self) -> None:
        self._save_handle = None
        data = {
            "version": 1,
            "items": {item_id: asdict(item) for item_id, item in self.items.items()},
            "queue": self.queue,
            "current": self.current,
            "history": self.history,
            "position": self.current_position(),
            "repeat": self.repeat,
            "output": self.preferred_output,
            "url_index": dict(list(self.url_index.items())[-3000:]),
            "media_meta": dict(list(self.media_meta.items())[-3000:]),
        }
        path = self.cfg.state_file
        temp = path.with_suffix(".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, path)
        except OSError as exc:
            log.error(log_text("log.save_failed", error=exc))

    def _load_state(self) -> None:
        path = self.cfg.state_file
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            items = {key: Item.from_dict(value) for key, value in data.get("items", {}).items()}
        except (OSError, ValueError, TypeError) as exc:
            log.error(log_text("log.state_broken", error=exc))
            try:
                path.rename(path.with_suffix(f".broken-{int(time.time())}"))
            except OSError:
                pass
            return
        self.items = items
        self.queue = [i for i in data.get("queue", []) if i in items]
        self.history = [i for i in data.get("history", []) if i in items][: self.cfg.history_limit]
        current = data.get("current")
        self.current = current if current in items else None
        self.repeat = bool(data.get("repeat"))
        self.url_index = {str(k): str(v) for k, v in (data.get("url_index") or {}).items()}
        self.media_meta = {str(k): v for k, v in (data.get("media_meta") or {}).items() if isinstance(v, dict)}
        for item in items.values():
            if item.status in ("waiting", "downloading"):
                item.status, item.progress = "waiting", 0.0
            if item.status == "ready" and not (item.file and (self.cfg.cache_dir / item.file).is_file()):
                item.status, item.file, item.progress = "waiting", None, 0.0
        if self.current:
            self.state = "paused"      # do not start playing right away after a restart
            position = float(data.get("position") or 0.0)
            self.position = position if math.isfinite(position) else 0.0
        preferred = data.get("output") or BROWSER
        self.preferred_output = preferred
        if preferred != BROWSER:
            self._restore_output = preferred
        self._gc()
        log.info(log_text("log.state_loaded", queue=len(self.queue), history=len(self.history)))

    def _gc(self) -> None:
        keep = set(self.queue) | set(self.history) | ({self.current} if self.current else set())
        for item_id in list(self.items):
            if item_id not in keep:
                del self.items[item_id]

    # ========================================================== people in the browser
    def client_connected(self, client_id: str, name: str) -> None:
        self.clients[client_id] = {"name": name or "?", "listening": False}
        self._changed(save=False)

    def client_disconnected(self, client_id: str) -> None:
        if self.clients.pop(client_id, None) is not None:
            self._check_listeners()
            self._changed(save=False)

    def client_update(self, client_id: str, name: str, listening: bool) -> None:
        client = self.clients.get(client_id)
        if not client:
            return
        client["listening"] = bool(listening)
        if name:
            client["name"] = name
        self._check_listeners()
        self._changed(save=False)
        if listening:
            self._spawn(self._autostart())

    def _check_listeners(self) -> None:
        needs_pause = self.output is None and self.state == "playing" and self.listener_count() == 0
        if needs_pause and self._idle_handle is None and self.loop:
            self._idle_handle = self.loop.call_later(IDLE_PAUSE_SECONDS, lambda: self._spawn(self._idle_pause()))
        elif not needs_pause and self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    async def _idle_pause(self) -> None:
        self._idle_handle = None
        async with self._lock:
            if self.output is None and self.state == "playing" and self.listener_count() == 0:
                self._pause_clock()
                self._notify(Message("msg.idle_pause"))
                self._changed()

    # ================================================================= adding titles
    async def add(self, text: str, added_by: str, where: str = "end") -> list[dict]:
        added_by = clean_name(added_by)
        if not added_by:
            raise ActionError("msg.name_required")
        self._check_queue_room()
        link = parse_link(text, self.cfg.allowed_sites)
        now = time.time()
        if link.source == "youtube" and link.kind == "track":
            thumbnail, artwork = youtube_images(link.video_id)
            item = Item(new_id(), link.url, "youtube", added_by, now, thumbnail=thumbnail,
                        artwork=artwork, media_key=f"Youtube-{link.video_id}")
            known = self._known(item.media_key)
            if known:
                item.title = known.get("title") or ""
                item.artist = known.get("artist") or ""
                item.duration = known.get("duration")
            self.items[item.id] = item
            self._insert([item.id], where)
            if not item.title:
                self._spawn(self._fill_oembed(item.id, link))
        else:
            item = Item(new_id(), link.url, link.source, added_by, now, status="resolving")
            self.items[item.id] = item
            self._insert([item.id], where)
            self._spawn(self._resolve(item.id))
        log.info(log_text("log.request", name=added_by, url=link.url))
        await self._autostart()
        return [self._public(item)]

    def _check_queue_room(self) -> None:
        if len(self.queue) >= self.cfg.queue_limit:
            raise ActionError("msg.queue_full", 409, limit=self.cfg.queue_limit)

    def _insert(self, ids: list[str], where: str) -> None:
        if where == "next":
            self.queue[0:0] = ids
        else:
            self.queue.extend(ids)
        self._changed()
        self._wake.set()

    def _known(self, media_key: str | None) -> dict | None:
        """Known details of a cached title (even if it is no longer in the list)."""
        if not media_key:
            return None
        if media_key in self.media_meta:
            return self.media_meta[media_key]
        for item in self.items.values():
            if item.media_key == media_key and item.title:
                return {"title": item.title, "artist": item.artist, "duration": item.duration,
                        "thumbnail": item.thumbnail, "artwork": item.artwork}
        return None

    async def _fill_duration(self, item: Item) -> None:
        duration = await self.fetcher.probe_duration(item.file)
        if duration and not item.duration:
            item.duration = duration
            if item.media_key:
                self.media_meta.setdefault(item.media_key, {})["duration"] = duration
            self._changed()
            if item.id == self.current and self.state == "playing" and self.output is None:
                self._schedule_end()

    async def _fill_oembed(self, item_id: str, link: Link) -> None:
        endpoint = {"youtube": "https://www.youtube.com/oembed", "soundcloud": "https://soundcloud.com/oembed"}.get(link.source)
        if not endpoint or not self._http:
            return
        try:
            async with self._http.get(endpoint, params={"url": link.url, "format": "json"}) as response:
                if response.status != 200:
                    return
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return
        item = self.items.get(item_id)
        if not item or item.title:
            return
        author = str(data.get("author_name") or "").strip()
        title = str(data.get("title") or "").strip()
        if author and title.endswith(f" by {author}"):
            title = title[: -len(f" by {author}")]
        item.title = title
        item.artist = item.artist or author
        self._changed()

    async def _resolve(self, item_id: str) -> None:
        item = self.items.get(item_id)
        if not item:
            return
        try:
            entries = await self.fetcher.resolve(item.url)
        except FetchError as exc:
            item = self.items.get(item_id)
            if item and item.status == "resolving":
                item.status, item.error = "error", exc.message.to_json()
                self._changed()
                await self._current_unplayable(item)
            return
        item = self.items.get(item_id)
        if not item or item.status != "resolving":
            return
        first, rest = entries[0], entries[1:]
        room = max(0, self.cfg.queue_limit - len(self.queue))
        if len(rest) > room:
            self._notify(Message("msg.playlist_trimmed", taken=room + 1, total=len(entries), limit=self.cfg.queue_limit))
            rest = rest[:room]
        self._apply_entry(item, first)
        new_ids = []
        for entry in rest:
            extra = Item(new_id(), entry["url"], item.source, item.added_by, item.added_at)
            self._apply_entry(extra, entry)
            self.items[extra.id] = extra
            new_ids.append(extra.id)
        if new_ids:
            if item_id == self.current:
                self.queue[0:0] = new_ids
            elif item_id in self.queue:
                index = self.queue.index(item_id) + 1
                self.queue[index:index] = new_ids
            log.info(log_text("log.playlist_added", n=len(entries)))
        self._changed()
        self._wake.set()
        await self._current_unplayable(item)

    def _apply_entry(self, item: Item, entry: dict) -> None:
        item.apply_meta(entry)
        if entry.get("is_live"):
            item.status, item.error = "error", Message("msg.live_unsupported").to_json()
        elif entry.get("duration") and entry["duration"] > self.cfg.max_duration:
            item.status, item.error = "error", Message("msg.too_long", minutes=self.cfg.max_duration // 60).to_json()
        else:
            item.status = "waiting"

    # ==================================================================== caching
    def _prefetch_ids(self) -> list[str]:
        """The current title and the next `prefetch` playable titles of the playlist.
        Only these are downloaded in advance and protected from cache cleanup."""
        ids = [self.current] if self.current else []
        ahead = [i for i in self.queue if i in self.items and self.items[i].status != "error"]
        return ids + ahead[: self.cfg.prefetch]

    def _next_download(self) -> Item | None:
        for item_id in self._prefetch_ids():
            item = self.items.get(item_id)
            if not item or item.status != "waiting":
                continue
            key = item.media_key or self.url_index.get(item.url)
            cached = self.fetcher.cached_file(key)
            if cached:
                self._mark_ready(item, cached.name, key)
                self._spawn(self._current_unplayable(item))
                continue
            if key and key in self._inflight:
                continue
            return item
        return None

    def _mark_ready(self, item: Item, filename: str, key: str | None) -> None:
        item.file = filename
        item.mime = "audio/mpeg" if filename.endswith(".mp3") else "audio/mp4"
        item.media_key = key or item.media_key
        item.status, item.progress, item.error = "ready", 1.0, None
        known = self._known(item.media_key)
        if known:
            item.title = item.title or known.get("title") or ""
            item.artist = item.artist or known.get("artist") or ""
            item.duration = item.duration or known.get("duration")
            item.thumbnail = item.thumbnail or known.get("thumbnail")
            item.artwork = item.artwork or known.get("artwork")
        if not item.duration:
            self._spawn(self._fill_duration(item))
        self._changed()

    async def _download_worker(self) -> None:
        while True:
            item = self._next_download()
            if item is None:
                self._wake.clear()
                await self._wake.wait()
                continue
            await self._download(item)

    async def _download(self, item: Item) -> None:
        key = item.media_key
        if key:
            self._inflight.add(key)
        item.status, item.progress, item.error = "downloading", 0.0, None
        self._changed(save=False)

        def progress(fraction: float) -> None:
            if item.status == "downloading":
                item.progress = fraction
                self._changed(save=False)

        try:
            meta = await self.fetcher.download(item.url, progress)
        except FetchError as exc:
            self._fail(item, exc.message)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(log_text("log.buffer_failed", url=item.url))
            self._fail(item, Message("msg.buffer_unexpected"))
        else:
            log.info(log_text("log.buffered", title=meta.get("title") or item.url, file=meta["file"]))
            self.url_index[item.url] = meta["media_key"]
            self.media_meta[meta["media_key"]] = {
                key: meta.get(key) for key in ("title", "artist", "duration", "thumbnail", "artwork")}
            for other in self.items.values():
                same = other is item or (other.status == "waiting" and (
                    other.media_key in (key, meta["media_key"]) and other.media_key))
                if same:
                    other.apply_meta(meta)
                    other.file, other.mime = meta["file"], meta["mime"]
                    other.status, other.progress, other.error = "ready", 1.0, None
            self._changed()
        finally:
            if key:
                self._inflight.discard(key)
            self._wake.set()
        self._trim_cache()
        await self._current_unplayable(item)

    def _fail(self, item: Item, message: Message) -> None:
        log.info(log_text("log.item_error", url=item.url, error=message))
        for other in self.items.values():
            if other is item or (item.media_key and other.media_key == item.media_key and other.status == "waiting"):
                other.status, other.progress, other.error = "error", 0.0, message.to_json()
        self._changed()

    def _protected_files(self) -> set[str]:
        return {self.items[i].file for i in self._prefetch_ids() if i in self.items and self.items[i].file}

    def _trim_cache(self) -> list[str]:
        """Trim the cache to its limits. Titles whose file is removed count as waiting again and are
        downloaded again when their turn comes."""
        removed = self.fetcher.enforce_cache_limit(self._protected_files())
        if removed:
            gone = set(removed)
            for other in self.items.values():
                if other.file in gone and other.id != self.current:
                    other.status, other.file, other.progress = "waiting", None, 0.0
            self._changed()
        return removed

    async def _current_unplayable(self, item: Item) -> None:
        """Continue once the current title has finished downloading (or failed)."""
        if item.id != self.current:
            return
        async with self._lock:
            if item.id != self.current:
                return
            if item.status == "ready" and self.buffering and not self._expected:
                await self._load_current(self.position, autoplay=self.state == "playing")
            elif item.status == "error":
                self._notify(Message("msg.skipped", title=item.title or item.url, reason=item.error or ""))
                await self._advance("error")

    # =================================================================== playback
    async def _autostart(self) -> None:
        if self.current or self.state != "stopped":
            return
        if self.output is None and self.listener_count() == 0:
            return  # in browser mode, only start once someone is listening
        async with self._lock:
            if self.current or self.state != "stopped":
                return
            next_id = self._pop_next()
            if next_id:
                self.state = "playing"
                await self._set_current(next_id)

    def _pop_next(self) -> str | None:
        for index, item_id in enumerate(self.queue):
            if self.items[item_id].status != "error":
                return self.queue.pop(index)
        return None

    def _retire_current(self, reason: str) -> None:
        item = self.current_item()
        self._cancel_end()
        self.current = None
        if not item:
            return
        if reason != "removed":
            self.history.insert(0, item.id)
            del self.history[self.cfg.history_limit:]
        if self.repeat and reason in ("finished", "skipped") and item.status == "ready":
            clone = item.copy_for(item.added_by)
            self.items[clone.id] = clone
            self.queue.append(clone.id)
        self._gc()

    async def _advance(self, reason: str) -> None:
        self._retire_current(reason)
        self.position, self.position_at = 0.0, time.time()
        next_id = self._pop_next()
        if next_id:
            if self.state == "stopped":
                self.state = "playing"
            await self._set_current(next_id)
            return
        self.state = "stopped"
        self.buffering = False
        self._gen += 1
        self._expected, self._confirmed = None, False
        self._check_listeners()
        self._changed()
        if self.output:
            try:
                await self.output.stop()
            except CastError:
                pass

    async def _set_current(self, item_id: str, position: float = 0.0) -> None:
        self._cancel_end()
        self.current = item_id
        item = self.items[item_id]
        item.played_at = time.time()
        self._wake.set()   # the download window (current + next titles) moves on
        self.position, self.position_at = position, time.time()
        self._gen += 1
        self._expected, self._confirmed = None, False
        if item.status == "ready" and not (item.file and (self.cfg.cache_dir / item.file).is_file()):
            item.status, item.file = "waiting", None
        self._changed()
        if item.status == "ready":
            self.fetcher.touch(item.file)
            if not item.duration:
                item.duration = await self.fetcher.probe_duration(item.file)
            await self._load_current(position, autoplay=self.state == "playing")
            return
        self.buffering = True
        self._wake.set()
        if self.output:
            try:
                await self.output.stop()   # stop the old title on the speaker
            except CastError:
                pass

    async def _load_current(self, position: float, autoplay: bool) -> None:
        item = self.current_item()
        if not item:
            return
        gen = self._gen = self._gen + 1
        self.position, self.position_at = position, time.time()
        if self.output is None:
            self.buffering = False
            self._schedule_end()
            self._check_listeners()
            self._changed()
            return
        if self.output_state == "reconnecting":
            # pychromecast rebuilds the connection by itself – wait a moment for it
            for _ in range(48):
                if self.output_state != "reconnecting" or gen != self._gen:
                    break
                await asyncio.sleep(0.25)
            if gen != self._gen:
                return
            if self.output_state == "reconnecting":
                self.output_state = "error"
        if self.output_state == "error":
            try:
                await self._reconnect()
            except ActionError as exc:
                self._output_failed(exc.message)
                return
        try:
            base = self.cfg.public_url or f"http://{self.output.local_address()}:{self.cfg.port}"
        except OSError:
            self._output_failed(Message("msg.speaker_offline", speaker=self.output.name))
            return
        url = f"{base}/media/{quote(item.file)}?g={gen}"
        if self.auth:
            url += "&t=" + self.auth.media_token(item.file)
        self._expected, self._confirmed = url, False
        self.buffering = True
        self._changed()
        try:
            await self.output.load(url, item.mime or "audio/mp4", title=item.title, artist=item.artist,
                                   image=item.artwork or item.thumbnail, position=position, autoplay=autoplay)
        except CastError as exc:
            if gen == self._gen:
                self._output_failed(exc.message)
            return
        if gen == self._gen:
            self.output_state, self.output_message = "ok", None
            self._changed()

    @staticmethod
    def _cannot_play(speaker: str, item: Item, key: str) -> Message:
        if item.title:
            return Message(key, speaker=speaker, title=item.title)
        return Message(f"{key}_untitled", speaker=speaker)

    def _output_failed(self, message: Message) -> None:
        self.position, self.position_at = self.current_position(), time.time()
        if self.state == "playing":
            self.state = "paused"
        self.buffering = False
        self._expected, self._confirmed = None, False
        self.output_state, self.output_message = "error", message
        self._notify(message)
        self._changed()

    async def _reconnect(self) -> None:
        if not self.output or not self.speakers:
            return
        info = self.speakers.get(self.output_id) or self.output.info
        old = self.output
        self.output = CastOutput(info, self.speakers.zconf, self.loop, self._on_cast_event)
        self._spawn(old.close(release=False))
        self.output_state, self.output_message = "connecting", None
        self._changed()
        try:
            await self.output.connect()
        except CastError as exc:
            self.output_state, self.output_message = "error", exc.message
            self._changed()
            raise ActionError(exc.message, 502) from None
        self.output_state = "ok"

    def _cancel_end(self) -> None:
        if self._end_handle:
            self._end_handle.cancel()
            self._end_handle = None

    def _schedule_end(self) -> None:
        """In browser mode the server keeps the time itself and moves on to the next title."""
        self._cancel_end()
        item = self.current_item()
        if self.output is not None or self.state != "playing" or not item or not item.duration or not self.loop:
            return
        remaining = max(0.0, item.duration - self.current_position())
        gen = self._gen
        self._end_handle = self.loop.call_later(remaining + 0.25, lambda: self._spawn(self._track_ended(gen)))

    def _pause_clock(self) -> None:
        self.position, self.position_at = self.current_position(), time.time()
        self.state = "paused"
        self._cancel_end()

    async def _track_ended(self, gen: int) -> None:
        async with self._lock:
            if gen != self._gen or not self.current:
                return
            await self._advance("finished")

    async def _watchdog(self) -> None:
        """Safety net in case an end signal gets lost."""
        while True:
            await asyncio.sleep(10)
            item = self.current_item()
            if not item or self.state != "playing" or self.buffering or not item.duration:
                continue
            raw = self.position + (time.time() - self.position_at)
            if self.output is None:
                if raw >= item.duration + 2 and self._end_handle is None:
                    self._spawn(self._track_ended(self._gen))
            elif raw >= item.duration + 20 and self.output_state == "ok":
                if self.output.has_session(self._expected):
                    await self.output.refresh()
                else:
                    self._spawn(self._track_ended(self._gen))

    # ===================================================== feedback from the speaker
    def _on_cast_event(self, output: CastOutput, kind: str, data: dict) -> None:
        if output is not self.output:
            return
        if kind == "cast":
            self.volume, self.muted = data.get("volume"), bool(data.get("muted"))
            app_id = data.get("app_id")
            if self._confirmed and self.state == "playing" and app_id and app_id != APP_MEDIA_RECEIVER:
                self._taken_over(data.get("app_name"))
            self._changed(save=False)
        elif kind == "connection":
            status = data.get("status")
            if status == "CONNECTED":
                if self.output_state in ("reconnecting", "error"):
                    self.output_state, self.output_message = "ok", None
                    self._spawn(self._after_reconnect(self._gen))
            elif status in ("LOST", "FAILED", "DISCONNECTED", "FAILED_RESOLVE") and not output.closed:
                if self.output_state != "connecting":
                    self.output_state = "reconnecting"
                    self.output_message = Message("msg.connection_lost", speaker=output.name)
            self._changed(save=False)
        elif kind == "media":
            self._on_media_status(data)
        elif kind == "load_failed":
            item = self.current_item()
            if item and self._expected:
                self._output_failed(self._cannot_play(output.name, item, "msg.cannot_play"))

    def _on_media_status(self, status: dict) -> None:
        item = self.current_item()
        if not item or not self._expected:
            return
        content = status.get("content_id")
        state = status.get("player_state")
        if content != self._expected:
            # None = status reset after a lost connection; an older address of ours = a late report.
            # Only foreign content means that someone else has taken over the speaker.
            own = self._expected.split("/media/", 1)[0] + "/media/"
            if content and not content.startswith(own) and self._confirmed and self.state == "playing":
                self._taken_over(None)
            return
        if state in ("PLAYING", "BUFFERING", "PAUSED"):
            self._confirmed = True
            self.position = float(status.get("current_time") or 0.0)
            self.position_at = status.get("ts") or time.time()
            self.buffering = state == "BUFFERING"
            if state == "PAUSED" and self.state == "playing":
                self.state = "paused"
            elif state in ("PLAYING", "BUFFERING") and self.state != "playing":
                self.state = "playing"
            if status.get("duration") and not item.duration:
                item.duration = float(status["duration"])
            self.output_state, self.output_message = "ok", None
            self._changed(save=False)
            return
        if state != "IDLE" or not self._confirmed:
            return
        reason = status.get("idle_reason")
        self._confirmed = False
        near_end = bool(item.duration) and float(status.get("current_time") or 0) >= item.duration - 3
        if reason == "FINISHED" or (reason is None and near_end):
            self._spawn(self._track_ended(self._gen))
        elif reason == "ERROR":
            self._notify(self._cannot_play(self.output.name, item, "msg.cannot_play_next"))
            self._spawn(self._skip_after_error(self._gen))
        else:
            self.position, self.position_at = float(status.get("current_time") or self.position), time.time()
            if self.state == "playing":
                self.state = "paused"
                self._notify(Message("msg.playback_stopped", speaker=self.output.name))
            self.buffering = False
            self._expected = None
            self._changed()

    async def _after_reconnect(self, gen: int) -> None:
        """After a lost connection, check whether the speaker still plays our title."""
        await asyncio.sleep(3)
        if gen != self._gen or not self.output or self.state != "playing" or not self._expected:
            return
        if self.output.has_session(self._expected):
            return
        item = self.current_item()
        if not item:
            return
        async with self._lock:
            if gen != self._gen or self.state != "playing":
                return
            raw = self.position + (time.time() - self.position_at)
            if item.duration and raw >= item.duration - 5:
                await self._advance("finished")
            elif item.status == "ready":
                log.info(log_text("log.reload_lost", seconds=f"{raw:.0f}"))
                await self._load_current(min(raw, item.duration or raw), autoplay=True)

    async def _skip_after_error(self, gen: int) -> None:
        async with self._lock:
            if gen == self._gen and self.current:
                await self._advance("error")

    def _taken_over(self, app_name: str | None) -> None:
        self.position, self.position_at = self.current_position(), time.time()
        self.state = "paused"
        self.buffering = False
        self._expected, self._confirmed = None, False
        speaker = self.output.name if self.output else Message("msg.speaker")
        if app_name:
            self._notify(Message("msg.taken_over_app", speaker=speaker, app=app_name))
        else:
            self._notify(Message("msg.taken_over", speaker=speaker))
        self._changed()

    def _speakers_changed(self) -> None:
        if self._restore_output and self.speakers and self.speakers.get(self._restore_output):
            target, self._restore_output = self._restore_output, None
            if self.output_id == BROWSER and self.output is None:
                self._spawn(self.select_output(target, quiet=True))
        self._changed(save=False)

    # ========================================================== commands from people
    async def play(self) -> None:
        async with self._lock:
            if self.current is None:
                next_id = self._pop_next()
                if not next_id:
                    raise ActionError("msg.queue_empty")
                self.state = "playing"
                await self._set_current(next_id)
                return
            item = self.current_item()
            was = self.state
            self.state = "playing"
            if item.status != "ready":
                self.buffering = True
                self._wake.set()
                self._changed()
                return
            if self.output is None:
                if was != "playing":
                    self.position_at = time.time()
                self._schedule_end()
                self._check_listeners()
                self._changed()
                return
            if self.output.has_session(self._expected):
                try:
                    await self.output.play()
                    self._changed()
                    return
                except CastError:
                    pass
            await self._load_current(self.position, autoplay=True)

    async def pause(self) -> None:
        async with self._lock:
            if self.state != "playing":
                return
            self._pause_clock()
            self.buffering = False if self.output is None else self.buffering
            if self.output and self.output.has_session(self._expected):
                try:
                    await self.output.pause()
                except CastError as exc:
                    log.info(log_text("log.pause_failed", error=exc))
            self._check_listeners()
            self._changed()

    async def toggle(self) -> None:
        if self.state == "playing":
            await self.pause()
        else:
            await self.play()

    async def next(self) -> None:
        async with self._lock:
            if not self.current and not self.queue:
                raise ActionError("msg.nothing_to_skip")
            await self._advance("skipped")

    async def previous(self) -> None:
        async with self._lock:
            if self.current and self.current_position() > 5:
                await self._seek(0)
                return
            if not self.history:
                if self.current:
                    await self._seek(0)
                return
            previous_id = self.history.pop(0)
            if self.current:
                self._cancel_end()
                self.queue.insert(0, self.current)
            if self.state == "stopped":
                self.state = "playing"
            await self._set_current(previous_id)

    async def seek(self, position: float) -> None:
        async with self._lock:
            await self._seek(position)

    async def _seek(self, position: float) -> None:
        item = self.current_item()
        if not item:
            return
        position = max(0.0, float(position))
        if item.duration:
            position = min(position, max(0.0, item.duration - 1))
        self.position, self.position_at = position, time.time()
        if self.output is None:
            self._schedule_end()
            self._changed()
            return
        if self.output.has_session(self._expected):
            try:
                await self.output.seek(position)
                self._changed()
                return
            except CastError:
                pass
        if item.status == "ready" and self.state == "playing":
            await self._load_current(position, autoplay=True)
        self._changed()

    async def jump(self, item_id: str, by: str) -> None:
        async with self._lock:
            if item_id == self.current:
                if self.state != "playing":
                    self.state = "playing"
                    if self.output is None:
                        self.position_at = time.time()
                        self._schedule_end()
                        self._check_listeners()
                        self._changed()
                    else:
                        await self._resume_cast()
                return
            if item_id not in self.queue and item_id not in self.history:
                raise ActionError("msg.item_gone", 404)
            from_queue = item_id in self.queue
            source = self.items[item_id]
            self._retire_current("skipped")
            if from_queue:
                self.queue.remove(item_id)
                target = item_id
            else:
                clone = source.copy_for(clean_name(by) or source.added_by)
                if clone.status == "error":
                    clone.status, clone.error = "waiting", None
                self.items[clone.id] = clone
                target = clone.id
            self.state = "playing"
            await self._set_current(target)

    async def _resume_cast(self) -> None:
        if self.output and self.output.has_session(self._expected):
            try:
                await self.output.play()
                return
            except CastError:
                pass
        item = self.current_item()
        if item and item.status == "ready":
            await self._load_current(self.position, autoplay=True)

    async def remove(self, item_id: str) -> None:
        async with self._lock:
            if item_id == self.current:
                await self._advance("removed")
            elif item_id in self.queue:
                self.queue.remove(item_id)
            elif item_id in self.history:
                self.history.remove(item_id)
            else:
                raise ActionError("msg.item_gone", 404)
            self._gc()
            self._changed()
            self._wake.set()

    def move(self, item_id: str, where, before: str | None = None) -> None:
        """Move a title within the playlist.

        where: "next"/"top", "end", "up", "down" or a target position (0 = very top).
        before: ID of the title it should go in front of (more robust than a position when the
        playlist changes at the same time). Empty = to the end.
        """
        if item_id not in self.queue:
            raise ActionError("msg.only_queue", 404)
        index = self.queue.index(item_id)
        self.queue.pop(index)
        if before is not None:
            target = self.queue.index(before) if before in self.queue else len(self.queue)
        elif where == "next" or where == "top":
            target = 0
        elif where == "end":
            target = len(self.queue)
        elif where == "up":
            target = max(0, index - 1)
        elif where == "down":
            target = min(len(self.queue), index + 1)
        else:
            try:
                target = max(0, min(len(self.queue), int(where)))
            except (TypeError, ValueError):
                self.queue.insert(index, item_id)
                raise ActionError("msg.invalid_position") from None
        if target == index:
            self.queue.insert(index, item_id)
            return
        self.queue.insert(target, item_id)
        self._changed()
        self._wake.set()

    async def requeue(self, item_id: str, by: str, where: str = "end") -> dict:
        item = self.items.get(item_id)
        if not item:
            raise ActionError("msg.item_gone", 404)
        by = clean_name(by)
        if not by:
            raise ActionError("msg.name_required")
        self._check_queue_room()
        clone = item.copy_for(by)
        if clone.status == "error":
            clone.status, clone.error = "waiting", None
        self.items[clone.id] = clone
        self._insert([clone.id], where)
        await self._autostart()
        return self._public(clone)

    async def retry(self, item_id: str) -> None:
        item = self.items.get(item_id)
        if not item:
            raise ActionError("msg.item_gone", 404)
        if item.status != "error":
            return
        item.error, item.progress = None, 0.0
        if item.source != "youtube" and not item.media_key:
            item.status = "resolving"
            self._spawn(self._resolve(item.id))
        else:
            item.status = "waiting"
        self._changed()
        self._wake.set()

    def shuffle(self) -> None:
        random.shuffle(self.queue)
        self._changed()
        self._wake.set()

    def clear_queue(self) -> None:
        self.queue.clear()
        self._gc()
        self._changed()

    def clear_history(self) -> None:
        self.history.clear()
        self._gc()
        self._changed()

    def set_repeat(self, on: bool) -> None:
        self.repeat = bool(on)
        self._changed()

    async def set_volume(self, level: float) -> None:
        if not self.output:
            raise ActionError("msg.volume_speakers_only")
        level = max(0.0, min(1.0, float(level)))
        await self.output.set_volume(level)
        self.volume = level
        self._changed(save=False)

    async def select_output(self, target: str, quiet: bool = False) -> None:
        async with self._lock:
            if target == self.output_id and self.output_state != "error":
                return
            if target != BROWSER and (not self.speakers or not self.speakers.get(target)):
                raise ActionError("msg.speaker_not_found", 404)
            position = self.current_position()
            was_playing = self.state == "playing"
            self._cancel_end()
            self._gen += 1
            self._expected, self._confirmed = None, False
            old, self.output = self.output, None
            if old:
                self._spawn(old.close(release=True))
            self.output_id = self.preferred_output = target
            self.volume, self.muted = None, False
            self.position, self.position_at = position, time.time()
            if target == BROWSER:
                self.output_state, self.output_message = "ok", None
            else:
                info = self.speakers.get(target)
                output = CastOutput(info, self.speakers.zconf, self.loop, self._on_cast_event)
                self.output = output
                self.output_state, self.output_message = "connecting", None
                self.buffering = False
                self._changed()
                try:
                    await output.connect()
                except CastError as exc:
                    self.output_state, self.output_message = "error", exc.message
                    if was_playing:
                        self.state = "paused"
                    self._changed()
                    if quiet:
                        return
                    raise ActionError(exc.message, 502) from None
                self.output_state = "ok"
            log.info(log_text("log.output", name=self.output.name if self.output else "Browser"))
            item = self.current_item()
            if item and item.status == "ready" and was_playing:
                await self._load_current(position, autoplay=True)
            elif item and was_playing:
                self.buffering = True
            self._check_listeners()
            self._changed()

    async def search(self, query: str) -> list[dict]:
        return await self.fetcher.search(query)
