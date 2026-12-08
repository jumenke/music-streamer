"""Web server: web interface, JSON API, live updates (SSE) and audio delivery."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import math
import re
import socket
from pathlib import Path
from urllib.parse import unquote

from aiohttp import web

from . import __version__, i18n, qr
from .config import Config
from .fetcher import MEDIA_NAME_RE, Fetcher, FetchError
from .i18n import LANGUAGES, TextError, log_text, translate
from .jukebox import ActionError, Jukebox, clean_name
from .links import LinkError, looks_like_url
from .security import FAIL_WINDOW, Auth, allowed_host_names, host_allowed, host_name
from .speakers import CastError

log = logging.getLogger("music_streamer.web")

WEB_DIR = Path(__file__).resolve().parent / "web"
CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "music-streamer"
CSP = (
    "default-src 'self'; img-src 'self' https: data:; media-src 'self'; style-src 'self'; "
    "script-src 'self'; connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'self'"
)

MAX_EVENT_STREAMS = 200   # live connections open at the same time (browser tabs)

JUKEBOX = web.AppKey("jukebox", Jukebox)
INDEX = web.AppKey("index_html", dict)              # language -> page
LANGUAGE = web.AppKey("language", str)              # setting LANGUAGE: auto, de or en
AUTH = web.AppKey("auth", object)                    # Auth or None
ALLOWED_HOSTS = web.AppKey("allowed_hosts", object)  # set, or None (= any host)


def request_language(request: web.Request) -> str:
    """The language of this browser: its own choice, else MS_LANGUAGE, else Accept-Language."""
    return i18n.pick_language(request.cookies.get(i18n.COOKIE), request.headers.get("Accept-Language"),
                              request.app[LANGUAGE])


def text(request: web.Request, key: str, **params) -> str:
    return translate(request_language(request), key, params)


def json_error(message: str, status: int, code: str | None = None) -> web.Response:
    return web.json_response({"error": message, "code": code}, status=status)


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except TextError as exc:
        if isinstance(exc, ActionError):
            status = exc.status
        elif isinstance(exc, LinkError):
            status = 400
        elif isinstance(exc, (FetchError, CastError)):
            status = 502
        else:
            status = 400
        return json_error(exc.message.text(request_language(request)), status, exc.message.key)
    except (ConnectionError, asyncio.CancelledError):
        # client gone (phone on standby, Wi-Fi change): not a server error, no traceback
        raise
    except Exception:
        log.exception(log_text("log.request_failed", method=request.method, path=request.path))
        return json_error(text(request, "msg.internal"), 500, "msg.internal")


@web.middleware
async def host_middleware(request: web.Request, handler):
    """DNS rebinding protection: otherwise a foreign web page could control the jukebox through its
    own domain name pointing to this machine. IP addresses and the machine's own names are allowed."""
    if not host_allowed(request.headers.get("Host"), request.app[ALLOWED_HOSTS]):
        name = host_name(request.headers.get("Host"))
        log.warning(log_text("log.host_rejected", host=repr(name)))
        return web.Response(status=421, text=text(request, "msg.host_unknown", host=repr(name)) + "\n")
    return await handler(request)


@web.middleware
async def auth_middleware(request: web.Request, handler):
    auth: Auth | None = request.app[AUTH]
    if auth is None or request.path == "/api/health":
        return await handler(request)
    # Speakers cannot log in, so audio links carry a signature instead (?t=…)
    if request.path.startswith("/media/") and auth.media_token_ok(request.match_info.get("name", ""),
                                                                  request.query.get("t")):
        return await handler(request)
    ip = request.remote or "?"
    if auth.blocked(ip):
        return web.Response(status=429, text=text(request, "msg.auth_blocked") + "\n",
                            headers={"Retry-After": str(FAIL_WINDOW)})
    ok = auth.check(request.headers.get("Authorization"))
    if not ok:
        if ok is False:
            auth.failed(ip)
            log.warning(log_text("log.login_failed", ip=ip))
        return web.Response(status=401, text=text(request, "msg.auth_required") + "\n",
                            headers={"WWW-Authenticate": 'Basic realm="Music Streamer", charset="UTF-8"'})
    auth.succeeded(ip)
    return await handler(request)


@web.middleware
async def csrf_middleware(request: web.Request, handler):
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        return json_error(text(request, "msg.request_rejected"), 403, "msg.request_rejected")
    return await handler(request)


async def add_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if response.content_type == "text/html":
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Frame-Options", "DENY")
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=604800"


def user_name(request: web.Request) -> str:
    raw = request.headers.get("X-User-Name", "")
    try:
        return clean_name(unquote(raw))
    except Exception:
        return ""


def _no_constants(name: str):
    # json.loads accepts NaN and Infinity by default; they would make the state unreadable for every browser
    raise ValueError(f"{name} is not allowed")


def strict_loads(text: str):
    return json.loads(text, parse_constant=_no_constants)


async def read_json(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        data = await request.json(loads=strict_loads)
    except (ValueError, UnicodeDecodeError):
        raise ActionError("msg.invalid_request") from None
    if not isinstance(data, dict):
        raise ActionError("msg.invalid_request")
    return data


def number(value, key: str) -> float:
    """Finite number from a request, otherwise ActionError (also for "NaN" or "1e999" as text)."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ActionError(key) from None
    if not math.isfinite(result):
        raise ActionError(key)
    return result


def lan_ip() -> str:
    """IPv4 address of this computer in the LAN (the one with the default route)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))   # documentation address: nothing is sent, only the route is looked up
            return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def is_loopback(name: str) -> bool:
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def join_url(request: web.Request) -> str:
    """Address for other people (QR code): MS_PUBLIC_URL, else the address this browser uses,
    else the LAN address of this computer (when the page was opened as localhost)."""
    cfg = request.app[JUKEBOX].cfg
    if cfg.public_url:
        return cfg.public_url + "/"
    host = (request.headers.get("Host") or "").strip()
    name = host_name(host)
    if name and not is_loopback(name) and re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,255}", host):
        return f"http://{host}/"
    ip = lan_ip()
    return f"http://{ip}/" if cfg.port == 80 else f"http://{ip}:{cfg.port}/"


# ----------------------------------------------------------------- pages
async def index(request: web.Request) -> web.Response:
    lang = request_language(request)
    return web.Response(body=request.app[INDEX][lang], content_type="text/html", charset="utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Language": lang,
                                 "Vary": "Cookie, Accept-Language"})


async def texts(request: web.Request) -> web.Response:
    """The texts of the web interface in another language (for switching without reloading)."""
    lang = request.query.get("lang", "")
    if lang not in LANGUAGES:
        raise web.HTTPNotFound()
    return web.json_response(i18n.client_texts(lang), headers={"Cache-Control": "public, max-age=86400"})


async def invite(request: web.Request) -> web.Response:
    return web.json_response({"url": join_url(request)}, headers={"Cache-Control": "no-cache"})


async def invite_qr(request: web.Request) -> web.Response:
    return web.Response(text=qr.svg(join_url(request)), content_type="image/svg+xml", charset="utf-8",
                        headers={"Cache-Control": "no-cache", "Content-Security-Policy": "default-src 'none'"})


async def health(request: web.Request) -> web.Response:
    jukebox = request.app[JUKEBOX]
    return web.json_response({
        "ok": True, "version": __version__, "yt_dlp": jukebox.fetcher.version,
        "js_runtime": jukebox.cfg.js_runtime, "state": jukebox.state,
    })


async def media(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    jukebox = request.app[JUKEBOX]
    if not MEDIA_NAME_RE.match(name):
        raise web.HTTPNotFound()
    path = jukebox.cfg.cache_dir / name
    if not path.is_file():
        raise web.HTTPNotFound()
    content_type = "audio/mpeg" if name.endswith(".mp3") else "audio/mp4"
    return web.FileResponse(path, chunk_size=256 * 1024, headers={
        "Content-Type": content_type,
        "Cache-Control": "public, max-age=86400",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
    })


async def media_options(request: web.Request) -> web.Response:
    return web.Response(status=204, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "Range, Content-Type",
        "Access-Control-Max-Age": "86400",
    })


# ------------------------------------------------------------------- API
async def state(request: web.Request) -> web.Response:
    return web.json_response(request.app[JUKEBOX].snapshot())


async def events(request: web.Request) -> web.StreamResponse:
    jukebox = request.app[JUKEBOX]
    client_id = (request.query.get("client") or "")[:40]
    name = clean_name(request.query.get("name"))
    if jukebox.subscriber_count() >= MAX_EVENT_STREAMS:
        return json_error(text(request, "msg.too_many_streams"), 503, "msg.too_many_streams")
    response = web.StreamResponse(headers={
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
    })
    await response.prepare(request)
    queue = jukebox.subscribe()
    if client_id:
        jukebox.client_connected(client_id, name)
    try:
        await response.write(b"retry: 3000\n\n")
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=20)
            except asyncio.TimeoutError:
                await response.write(b": ping\n\n")
                continue
            if payload is None:
                break
            await response.write(f"event: state\ndata: {payload}\n\n".encode("utf-8"))
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        jukebox.unsubscribe(queue)
        if client_id:
            jukebox.client_disconnected(client_id)
    return response


async def presence(request: web.Request) -> web.Response:
    data = await read_json(request)
    request.app[JUKEBOX].client_update(str(data.get("client") or "")[:40], user_name(request),
                                       bool(data.get("listening")))
    return web.json_response({"ok": True})


async def add_item(request: web.Request) -> web.Response:
    data = await read_json(request)
    text = str(data.get("url") or "").strip()
    if not text:
        raise ActionError("msg.link_required")
    where = "next" if data.get("where") == "next" else "end"
    added = await request.app[JUKEBOX].add(text, user_name(request), where)
    return web.json_response({"ok": True, "items": added})


async def search(request: web.Request) -> web.Response:
    query = (request.query.get("q") or "").strip()
    if not query:
        return web.json_response({"results": []})
    if looks_like_url(query):
        raise ActionError("msg.search_is_link")
    results = await request.app[JUKEBOX].search(query)
    return web.json_response({"results": results})


async def item_action(request: web.Request) -> web.Response:
    jukebox = request.app[JUKEBOX]
    item_id = request.match_info["item_id"]
    action = request.match_info["action"]
    data = await read_json(request)
    name = user_name(request)
    if action == "play":
        await jukebox.jump(item_id, name)
    elif action == "move":
        before = data.get("before")
        jukebox.move(item_id, data.get("to", "end"), str(before) if before else None)
    elif action == "requeue":
        await jukebox.requeue(item_id, name, "next" if data.get("where") == "next" else "end")
    elif action == "retry":
        await jukebox.retry(item_id)
    elif action == "remove":
        await jukebox.remove(item_id)
    else:
        raise web.HTTPNotFound()
    if name:
        log.info("%s: %s %s", name, action, item_id)
    return web.json_response({"ok": True})


async def delete_item(request: web.Request) -> web.Response:
    await request.app[JUKEBOX].remove(request.match_info["item_id"])
    return web.json_response({"ok": True})


async def player_action(request: web.Request) -> web.Response:
    jukebox = request.app[JUKEBOX]
    action = request.match_info["action"]
    data = await read_json(request)
    if action == "play":
        await jukebox.play()
    elif action == "pause":
        await jukebox.pause()
    elif action == "toggle":
        await jukebox.toggle()
    elif action == "next":
        await jukebox.next()
    elif action == "previous":
        await jukebox.previous()
    elif action == "seek":
        await jukebox.seek(number(data.get("position"), "msg.invalid_position"))
    elif action == "volume":
        await jukebox.set_volume(number(data.get("level"), "msg.invalid_volume"))
    elif action == "repeat":
        jukebox.set_repeat(bool(data.get("on")))
    else:
        raise web.HTTPNotFound()
    return web.json_response({"ok": True})


async def playlist_action(request: web.Request) -> web.Response:
    jukebox = request.app[JUKEBOX]
    action = request.match_info["action"]
    if action == "shuffle":
        jukebox.shuffle()
    elif action == "clear":
        jukebox.clear_queue()
    elif action == "clear-history":
        jukebox.clear_history()
    else:
        raise web.HTTPNotFound()
    log.info(log_text("log.playlist_action", name=user_name(request) or "?", action=action))
    return web.json_response({"ok": True})


async def select_output(request: web.Request) -> web.Response:
    data = await read_json(request)
    target = str(data.get("id") or "")
    if not target:
        raise ActionError("msg.choose_speaker")
    await request.app[JUKEBOX].select_output(target)
    return web.json_response({"ok": True})


# ----------------------------------------------------------------- setup
_TEXT_ELEMENT = re.compile(r'(<([a-z0-9]+)\b[^>]*?\sdata-t="([\w.]+)"[^>]*>)([^<]*)(</\2>)')
_ATTR_TAG = re.compile(r'<[a-z0-9]+\b[^>]*?\sdata-t-[a-z-]+="[\w.]+"[^>]*>')
_ATTR = re.compile(r'\sdata-t-([a-z-]+)="([\w.]+)"')


def render_texts(page: str, texts: dict[str, str]) -> str:
    """Fill in the texts marked with data-t (content) and data-t-<attribute> (e.g. data-t-aria-label).
    The browser uses the same marks to switch the language without reloading."""
    def element(match):
        return match.group(1) + html.escape(texts.get(match.group(3), match.group(3)), quote=False) + match.group(5)

    def attributes(match):
        tag = match.group(0)
        for name, key in _ATTR.findall(tag):
            value = html.escape(texts.get(key, key), quote=True)
            tag, count = re.subn(rf'(\s{name}=")[^"]*(")', lambda m, v=value: m.group(1) + v + m.group(2), tag, count=1)
            if not count:
                tag = tag[:-1] + f' {name}="{value}">'
        return tag

    return _ATTR_TAG.sub(attributes, _TEXT_ELEMENT.sub(element, page))


def build_index(cfg: Config, lang: str) -> bytes:
    template = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    texts = i18n.client_texts(lang)
    data = json.dumps(texts, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    page = (template.replace("{{VERSION}}", __version__).replace("{{TITLE}}", html.escape(cfg.title))
            .replace("{{LANG}}", lang).replace("{{TEXTS}}", data))
    return render_texts(page, texts).encode("utf-8")


def create_app(cfg: Config) -> web.Application:
    auth = Auth(cfg.auth) if cfg.auth else None
    fetcher = Fetcher(cfg)
    jukebox = Jukebox(cfg, fetcher, auth)
    app = web.Application(middlewares=[error_middleware, host_middleware, auth_middleware, csrf_middleware],
                          client_max_size=256 * 1024)
    app[JUKEBOX] = jukebox
    app[INDEX] = {lang: build_index(cfg, lang) for lang in LANGUAGES}
    app[LANGUAGE] = cfg.language
    app[AUTH] = auth
    app[ALLOWED_HOSTS] = allowed_host_names(cfg.allowed_hosts, cfg.public_url)
    app.on_response_prepare.append(add_security_headers)

    async def on_startup(_app):
        await jukebox.start()

    async def on_shutdown(_app):
        jukebox.close_subscribers()

    async def on_cleanup(_app):
        await jukebox.stop()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/", index)
    app.router.add_static("/static/", WEB_DIR, show_index=False, follow_symlinks=False)
    app.router.add_get("/media/{name}", media)
    app.router.add_route("OPTIONS", "/media/{name}", media_options)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/texts", texts)
    app.router.add_get("/api/invite", invite)
    app.router.add_get("/api/invite.svg", invite_qr)
    app.router.add_get("/api/events", events)
    app.router.add_get("/api/search", search)
    app.router.add_post("/api/presence", presence)
    app.router.add_post("/api/items", add_item)
    app.router.add_delete("/api/items/{item_id}", delete_item)
    app.router.add_post("/api/items/{item_id}/{action}", item_action)
    app.router.add_post("/api/player/{action}", player_action)
    app.router.add_post("/api/playlist/{action}", playlist_action)
    app.router.add_post("/api/output", select_output)
    return app
