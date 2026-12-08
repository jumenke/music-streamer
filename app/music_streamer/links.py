"""Check and normalise links (YouTube, SoundCloud, optionally other sites)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .i18n import TextError

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
BARE_RE = re.compile(
    r"^(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be|soundcloud\.com|on\.soundcloud\.com)/\S*$",
    re.IGNORECASE,
)
YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YT_PATH_RE = re.compile(r"^/(?:shorts|embed|live|v|e)/([A-Za-z0-9_-]{11})(?:[/?#]|$)")
YT_LIST_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}$")
YT_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
SC_HOSTS = ("soundcloud.com", "snd.sc")
SC_SHORT_HOSTS = ("on.soundcloud.com", "snd.sc")
SC_RESERVED = {
    "discover", "charts", "stream", "search", "you", "upload", "pages", "jobs", "settings",
    "messages", "notifications", "people", "feed", "terms-of-use", "imprint", "mobile",
}
SC_USER_TABS = {"sets", "tracks", "albums", "reposts", "likes", "popular-tracks", "following", "followers", "comments", "spotlight"}

class LinkError(TextError, ValueError):
    """Invalid or not allowed link. The message is meant for people (shown in the web interface)."""


@dataclass(frozen=True)
class Link:
    url: str            # cleaned-up, normalised URL
    source: str         # youtube | soundcloud | web
    kind: str           # track | playlist | unknown
    video_id: str | None = None


def looks_like_url(text: str) -> bool:
    text = (text or "").strip()
    return bool(URL_RE.search(text) or BARE_RE.match(text))


def _host_matches(host: str, site: str) -> bool:
    return host == site or host.endswith("." + site)


def host_allowed(host: str, allowed: list[str]) -> bool:
    return "*" in allowed or any(_host_matches(host, site) for site in allowed)


def parse_link(text: str, allowed: list[str]) -> Link:
    text = (text or "").strip()
    if len(text) > 2000:
        raise LinkError("msg.link.too_long")
    match = URL_RE.search(text)
    if match:
        raw = match.group(0).rstrip(").,;!?\"'»“”")
    elif BARE_RE.match(text):
        raw = "https://" + text
    else:
        raise LinkError("msg.link.not_a_link")
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        raise LinkError("msg.link.invalid") from None
    if not host:
        raise LinkError("msg.link.invalid")
    if not host_allowed(host, allowed):
        if sorted(allowed) == sorted(["youtube.com", "youtu.be", "youtube-nocookie.com", "soundcloud.com", "snd.sc"]):
            raise LinkError("msg.link.only_default")
        raise LinkError("msg.link.host_not_allowed", host=host)

    if any(_host_matches(host, h) for h in YT_HOSTS):
        return _youtube(parts, host)
    if any(_host_matches(host, h) for h in SC_HOSTS):
        return _soundcloud(parts, host)
    clean = urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or "/", parts.query, ""))
    return Link(clean, "web", "unknown")


def _youtube(parts, host: str) -> Link:
    path = parts.path or "/"
    query = parse_qs(parts.query)
    video_id = None
    if _host_matches(host, "youtu.be"):
        video_id = path.strip("/").split("/")[0]
    elif path.rstrip("/") == "/watch":
        video_id = (query.get("v") or [""])[0]
    else:
        match = YT_PATH_RE.match(path)
        if match:
            video_id = match.group(1)
    if video_id and YT_ID_RE.match(video_id):
        return Link(f"https://www.youtube.com/watch?v={video_id}", "youtube", "track", video_id)

    list_id = (query.get("list") or [""])[0]
    if list_id and YT_LIST_RE.match(list_id):
        return Link(f"https://www.youtube.com/playlist?list={list_id}", "youtube", "playlist")
    raise LinkError("msg.link.youtube")


def _soundcloud(parts, host: str) -> Link:
    if host in SC_SHORT_HOSTS:
        # short link: yt-dlp follows the redirect
        path = parts.path if parts.path.startswith("/") else "/" + parts.path
        return Link(urlunsplit(("https", host, path, "", "")), "soundcloud", "unknown")
    segments = [s for s in parts.path.split("/") if s]
    if not segments or segments[0].lower() in SC_RESERVED:
        raise LinkError("msg.link.soundcloud")
    url = "https://soundcloud.com/" + "/".join(segments)
    if len(segments) >= 3 and segments[1] == "sets":
        return Link(url, "soundcloud", "playlist")
    if len(segments) >= 2 and segments[1] not in SC_USER_TABS:
        return Link(url, "soundcloud", "track")
    raise LinkError("msg.link.soundcloud")


def youtube_images(video_id: str) -> tuple[str, str]:
    """(small thumbnail without black bars, large picture for the "now playing" card)."""
    return (
        f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
    )
