"""Caching: yt-dlp (as a separate process) downloads the audio, ffmpeg turns it into M4A/MP3."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from .config import Config
from .i18n import Message, TextError, log_text
from .links import host_allowed, youtube_images

log = logging.getLogger("music_streamer.fetcher")

# AAC (M4A) first: browsers and Chromecast speakers play it without conversion.
AUDIO_FORMAT = (
    "bestaudio[acodec^=mp4a]/bestaudio[ext=m4a]/bestaudio[acodec=mp3]/bestaudio[ext=mp3]/bestaudio/best"
)
PROGRESS_MARK = "@@MS-PROGRESS@@"
RESULT_MARK = "@@MS-RESULT@@"
MIME_TYPES = {".m4a": "audio/mp4", ".mp3": "audio/mpeg"}
MEDIA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.(?:m4a|mp3)$")
_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")

ERROR_HINTS: list[tuple[re.Pattern, str]] = [   # (yt-dlp output, message key)
    (re.compile(r"no supported javascript runtime|javascript runtime could be found|n challenge solving failed|signature solving failed", re.I),
     "msg.fetch.js_runtime"),
    (re.compile(r"confirm you.?re not a bot|sign in to confirm you", re.I), "msg.fetch.bot"),
    (re.compile(r"private video|video is private", re.I), "msg.fetch.private"),
    (re.compile(r"confirm your age|age.restricted|inappropriate for some users", re.I), "msg.fetch.age"),
    (re.compile(r"members.only|join this channel", re.I), "msg.fetch.members"),
    (re.compile(r"not available in your country|blocked it in your country|geo.?restrict", re.I), "msg.fetch.geo"),
    (re.compile(r"premieres? in|live event will begin|this live event", re.I), "msg.fetch.premiere"),
    (re.compile(r"video unavailable|is not available|has been removed|does not exist|404: not found|http error 404", re.I),
     "msg.fetch.unavailable"),
    (re.compile(r"requested format is not available|no video formats found|no formats found", re.I), "msg.fetch.no_format"),
    (re.compile(r"unsupported url", re.I), "msg.fetch.unsupported"),
    (re.compile(r"larger than max-filesize|file is larger than", re.I), "msg.fetch.too_big"),
    (re.compile(r"timed out|temporary failure|name resolution|failed to resolve|connection (?:reset|refused)|"
                r"unable to download (?:webpage|api page|json)|unable to connect|tunnel connection failed|"
                r"network is unreachable|no route to host", re.I),
     "msg.fetch.network"),
]


class FetchError(TextError):
    """Loading failed. The message is meant for people (shown in the web interface)."""


def make_media_key(extractor_key: str | None, media_id: str | None) -> str | None:
    if not media_id:
        return None
    key = _KEY_RE.sub("_", f"{extractor_key or 'Web'}-{media_id}").strip("._-")
    return key[:120] or None


def explain_error(text: str) -> Message:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR")]
    haystack = " ".join(errors or lines[-6:])
    everything = " ".join(lines[-40:])
    # JS runtime problems often only show up as a warning, the error itself then says something else
    if ERROR_HINTS[0][0].search(everything) and errors:
        return Message(ERROR_HINTS[0][1])
    for pattern, key in ERROR_HINTS[1:]:
        if pattern.search(haystack):
            return Message(key)
    last = errors[-1] if errors else (lines[-1] if lines else "")
    last = re.sub(r"^ERROR:\s*", "", last)
    last = re.sub(r"^\[[^\]]+\]\s*[^:\s]+:\s*", "", last)
    # unknown problem: show what yt-dlp says (English)
    last = last[:180].strip()
    return Message("msg.fetch.detail", detail=last) if last else Message("msg.fetch.failed")


def _https(url) -> str | None:
    """Image addresses from third-party metadata only via HTTPS (browsers and speakers load them directly)."""
    return url if isinstance(url, str) and url.startswith("https://") and len(url) < 2000 else None


def _best_thumbnail(entry: dict) -> str | None:
    if _https(entry.get("thumbnail")):
        return entry["thumbnail"]
    thumbs = [t for t in (entry.get("thumbnails") or []) if isinstance(t, dict) and _https(t.get("url"))]
    if not thumbs:
        return None
    thumbs.sort(key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
    return thumbs[-1]["url"]


def describe_entry(entry: dict, url: str | None = None) -> dict:
    """Bring the metadata of a yt-dlp info object into our format."""
    extractor = entry.get("extractor_key") or entry.get("ie_key")
    media_id = entry.get("id")
    thumbnail = artwork = _best_thumbnail(entry)
    if extractor == "Youtube" and media_id:
        thumbnail, artwork = youtube_images(media_id)
    artist = entry.get("artist") or entry.get("creator") or entry.get("uploader") or entry.get("channel") or ""
    if isinstance(artist, list):
        artist = ", ".join(str(a) for a in artist)
    duration = entry.get("duration")
    return {
        "url": url or entry.get("webpage_url") or entry.get("original_url") or entry.get("url"),
        "title": str(entry.get("title") or entry.get("track") or "").strip(),
        "artist": str(artist).strip(),
        "duration": float(duration) if isinstance(duration, (int, float)) and duration > 0 else None,
        "thumbnail": thumbnail,
        "artwork": artwork,
        "media_key": make_media_key(extractor, media_id),
        "is_live": bool(entry.get("is_live")) or entry.get("live_status") in ("is_live", "is_upcoming"),
    }


class Fetcher:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.cache_dir = cfg.cache_dir
        self.tmp_dir = cfg.tmp_dir
        self.ytdlp_cache = cfg.data_dir / "yt-dlp-cache"
        self.version: str | None = None
        # do not pass the password on to yt-dlp, ffmpeg and friends (AUTH: the name in Docker, see config.py)
        self._env = {k: v for k, v in os.environ.items() if k not in ("MS_AUTH", "AUTH")}
        self._env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")

    def allowed_url(self, url) -> str | None:
        """Only http(s) addresses of allowed sites, so playlist entries and metadata cannot point
        to other targets (such as devices on the LAN)."""
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return None
        try:
            host = (urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            return None
        return url if host and host_allowed(host, self.cfg.allowed_sites) else None

    # ----------------------------------------------------------------- setup
    def prepare(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ytdlp_cache.mkdir(parents=True, exist_ok=True)
        if self.tmp_dir.exists():
            shutil.rmtree(self.tmp_dir, ignore_errors=True)  # leftovers of aborted downloads
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        for leftover in self.cache_dir.glob(".*.part*"):
            leftover.unlink(missing_ok=True)

    async def detect_version(self) -> str | None:
        try:
            code, out, _ = await self._run([self.cfg.ytdlp, "--version"], timeout=30)
            self.version = out.strip() if code == 0 else None
        except (FetchError, OSError):
            self.version = None
        return self.version

    def _base_args(self) -> list[str]:
        args = [
            self.cfg.ytdlp, "--ignore-config", "--no-color", "--no-progress",
            "--cache-dir", str(self.ytdlp_cache), "--socket-timeout", "30",
        ]
        if self.cfg.js_runtime:
            args += ["--js-runtimes", self.cfg.js_runtime]
        return args

    async def _run(self, args: list[str], timeout: float) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=self._env,
            )
        except FileNotFoundError:
            raise FetchError("msg.fetch.not_installed", tool=Path(args[0]).name) from None
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise FetchError("msg.fetch.timeout") from None
        except asyncio.CancelledError:
            proc.kill()
            raise
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    # ------------------------------------------------------- info and search
    async def resolve(self, url: str) -> list[dict]:
        """A link can be a single title or a playlist. Returns a list of titles."""
        args = self._base_args() + [
            "-J", "--flat-playlist", "--no-playlist",
            "--playlist-end", str(self.cfg.playlist_limit), "--", url,
        ]
        code, out, err = await self._run(args, timeout=120)
        if code != 0 or not out.strip():
            raise FetchError(explain_error(err))
        try:
            info = json.loads(out)
        except json.JSONDecodeError:
            raise FetchError("msg.fetch.bad_answer") from None
        if info.get("_type") in ("playlist", "multi_video"):
            entries = []
            for entry in (info.get("entries") or [])[: self.cfg.playlist_limit]:
                if not isinstance(entry, dict):
                    continue
                entry_url = entry.get("webpage_url") or entry.get("url")
                if (entry.get("ie_key") == "Youtube" or entry.get("extractor_key") == "Youtube") and entry.get("id"):
                    entry_url = f"https://www.youtube.com/watch?v={entry['id']}"
                entry_url = self.allowed_url(entry_url)
                if not entry_url:
                    continue
                entries.append(describe_entry(entry, entry_url))
            if not entries:
                raise FetchError("msg.fetch.playlist_empty")
            return entries
        meta = describe_entry(info)
        meta["url"] = self.allowed_url(meta["url"])
        if meta["is_live"]:
            raise FetchError("msg.live_unsupported")
        if meta["duration"] and meta["duration"] > self.cfg.max_duration:
            raise FetchError("msg.too_long", minutes=self.cfg.max_duration // 60)
        return [meta]

    async def search(self, query: str, limit: int = 8) -> list[dict]:
        query = " ".join(query.split())[:120]
        if not query:
            return []
        args = self._base_args() + ["-J", "--flat-playlist", "--", f"ytsearch{limit}:{query}"]
        code, out, err = await self._run(args, timeout=60)
        if code != 0 or not out.strip():
            raise FetchError(explain_error(err))
        results = []
        for entry in json.loads(out).get("entries") or []:
            if not isinstance(entry, dict):
                continue
            media_id = entry.get("id") or ""
            url = str(entry.get("url") or "")
            if len(media_id) != 11 or "/channel/" in url or "/playlist" in url or "/@" in url:
                continue
            thumb, _ = youtube_images(media_id)
            duration = entry.get("duration")
            results.append({
                "url": f"https://www.youtube.com/watch?v={media_id}",
                "title": entry.get("title") or "",
                "artist": entry.get("channel") or entry.get("uploader") or "",
                "duration": float(duration) if isinstance(duration, (int, float)) else None,
                "thumbnail": thumb,
                "is_live": entry.get("live_status") == "is_live",
            })
        return results

    # -------------------------------------------------------------- download
    def cached_file(self, media_key: str | None) -> Path | None:
        if not media_key:
            return None
        for ext in (".m4a", ".mp3"):
            path = self.cache_dir / f"{media_key}{ext}"
            if path.is_file() and path.stat().st_size > 0:
                return path
        return None

    async def probe_duration(self, filename: str | None) -> float | None:
        if not filename or not self.cfg.ffprobe:
            return None
        try:
            _, duration = await self._probe(self.cache_dir / filename)
        except (FetchError, OSError, ValueError):
            return None
        return duration

    def touch(self, filename: str | None) -> None:
        if filename:
            try:
                os.utime(self.cache_dir / filename)
            except OSError:
                pass

    async def download(self, url: str, on_progress: Callable[[float], None]) -> dict:
        work = self.tmp_dir / secrets.token_hex(6)
        work.mkdir(parents=True, exist_ok=True)
        fields = "id,extractor_key,title,track,artist,creator,uploader,channel,duration,thumbnail,webpage_url,filepath,is_live,live_status"
        args = self._base_args() + [
            "--no-playlist", "-f", AUDIO_FORMAT,
            "-o", str(work / "%(extractor_key)s-%(id)s.%(ext)s"),
            "--no-mtime",
            "--match-filters", f"!is_live & duration <=? {self.cfg.max_duration}",
            "--max-filesize", f"{self.cfg.max_filesize_mb}M",
            "--retries", "3", "--fragment-retries", "5", "--concurrent-fragments", "4",
            "--progress", "--newline",
            "--progress-template",
            f"download:{PROGRESS_MARK}%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s",
            "--print", f"after_move:{RESULT_MARK}%(.{{{fields}}})j",
            "--", url,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=self._env, limit=1024 * 1024,
            )
        except FileNotFoundError:
            shutil.rmtree(work, ignore_errors=True)
            raise FetchError("msg.fetch.not_installed", tool="yt-dlp") from None

        result: dict = {}
        tail: list[str] = []
        last_report = 0.0

        async def consume(stream: asyncio.StreamReader) -> None:
            nonlocal last_report
            async for raw in stream:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith(RESULT_MARK):
                    try:
                        result.update(json.loads(line[len(RESULT_MARK):]))
                    except json.JSONDecodeError:
                        log.warning(log_text("log.result_unreadable", line=line[:200]))
                    continue
                if PROGRESS_MARK in line:
                    done, total, estimate = (line.split(PROGRESS_MARK, 1)[1].split("|") + ["", "", ""])[:3]
                    try:
                        size = float(total) if total not in ("NA", "None", "") else float(estimate)
                        fraction = float(done) / size if size > 0 else 0.0
                    except ValueError:
                        continue
                    now = time.monotonic()
                    if now - last_report > 0.4:
                        last_report = now
                        on_progress(max(0.0, min(0.99, fraction)))
                    continue
                tail.append(line)
                del tail[:-60]

        try:
            await asyncio.wait_for(
                asyncio.gather(consume(proc.stdout), consume(proc.stderr), proc.wait()),
                timeout=30 * 60,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            shutil.rmtree(work, ignore_errors=True)
            raise FetchError("msg.fetch.buffer_timeout") from None
        except asyncio.CancelledError:
            proc.kill()
            shutil.rmtree(work, ignore_errors=True)
            raise

        try:
            output = " ".join(tail)
            if proc.returncode != 0:
                raise FetchError(explain_error("\n".join(tail)))
            if not result.get("filepath"):
                if "does not pass filter" in output or "skipping" in output.lower():
                    raise FetchError("msg.fetch.live_or_long", minutes=self.cfg.max_duration // 60)
                if "max-filesize" in output or "larger than" in output:
                    raise FetchError("msg.fetch.too_big")
                raise FetchError(explain_error("\n".join(tail)) if tail else Message("msg.fetch.no_audio"))
            source = Path(result["filepath"])
            if not source.is_file():
                raise FetchError("msg.fetch.incomplete")
            key = make_media_key(result.get("extractor_key"), result.get("id")) or f"Web-{secrets.token_hex(6)}"
            final, duration = await self._finalize(source, key)
        finally:
            shutil.rmtree(work, ignore_errors=True)

        meta = describe_entry(result)
        meta["url"] = self.allowed_url(meta["url"])   # None = keep the previous address
        meta.update({
            "file": final.name,
            "mime": MIME_TYPES[final.suffix],
            "media_key": key,
            "duration": duration or meta["duration"],
        })
        return meta

    async def _probe(self, path: Path) -> tuple[str | None, float | None]:
        if not self.cfg.ffprobe:
            codec = {".m4a": "aac", ".mp4": "aac", ".mp3": "mp3"}.get(path.suffix.lower())
            return codec, None
        args = [
            self.cfg.ffprobe, "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name:format=duration", "-of", "json", str(path),
        ]
        code, out, err = await self._run(args, timeout=60)
        if code != 0:
            raise FetchError("msg.fetch.unreadable")
        data = json.loads(out or "{}")
        streams = data.get("streams") or []
        codec = streams[0].get("codec_name") if streams else None
        try:
            duration = float((data.get("format") or {}).get("duration"))
        except (TypeError, ValueError):
            duration = None
        if not codec:
            raise FetchError("msg.fetch.no_stream")
        return codec, duration

    async def _finalize(self, source: Path, key: str) -> tuple[Path, float | None]:
        """Convert into a format that browsers and speakers can surely play (M4A/AAC or MP3)."""
        codec, duration = await self._probe(source)
        if codec == "mp3":
            ext, mode = ".mp3", ("move" if source.suffix.lower() == ".mp3" else "copy")
        elif codec == "aac":
            ext, mode = ".m4a", "copy"
        else:
            ext, mode = ".m4a", "encode"
        final = self.cache_dir / f"{key}{ext}"
        temp = self.cache_dir / f".{key}.{secrets.token_hex(4)}.part{ext}"
        if mode == "move" or (mode == "copy" and not self.cfg.ffmpeg and source.suffix.lower() == ext):
            shutil.move(str(source), temp)
        else:
            if not self.cfg.ffmpeg:
                raise FetchError("msg.fetch.ffmpeg_missing")
            audio = ["-c:a", "copy"] if mode == "copy" else ["-c:a", "aac", "-b:a", "192k"]
            container = ["-f", "mp3"] if ext == ".mp3" else ["-movflags", "+faststart", "-f", "mp4"]
            args = [
                self.cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn", *audio, *container, str(temp),
            ]
            code, _, err = await self._run(args, timeout=20 * 60)
            if code != 0 or not temp.is_file():
                temp.unlink(missing_ok=True)
                log.warning(log_text("log.ffmpeg_failed", error=err.strip()[-500:]))
                raise FetchError("msg.fetch.ffmpeg_failed")
        os.replace(temp, final)
        if self.cfg.ffprobe:
            try:
                _, probed = await self._probe(final)
                duration = probed or duration
            except FetchError:
                pass
        return final, duration

    # ---------------------------------------------------------------- cleanup
    def enforce_cache_limit(self, protected: set[str]) -> list[str]:
        """Delete the files unused for the longest time until the cache is within its limits
        (number `cache_max_files` and size `cache_max_bytes`). Protected files (the current title
        and the prefetched ones) always stay. Returns the deleted names."""
        files = []
        total = 0
        for path in self.cache_dir.iterdir():
            if path.name.startswith(".") or not path.is_file():
                continue
            stat = path.stat()
            total += stat.st_size
            files.append((stat.st_mtime, stat.st_size, path))
        count = len(files)
        max_files = self.cfg.cache_max_files or count

        def within_limits() -> bool:
            return total <= self.cfg.cache_max_bytes and count <= max_files

        removed = []
        if within_limits():
            return removed
        for _, size, path in sorted(files):   # oldest mtime first = not played for the longest time
            if within_limits():
                break
            if path.name in protected:
                continue
            path.unlink(missing_ok=True)
            total -= size
            count -= 1
            removed.append(path.name)
        if removed:
            log.info(log_text("log.cache_trimmed", n=len(removed)))
        return removed
