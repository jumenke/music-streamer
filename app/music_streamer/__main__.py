"""Start: music-streamer (after pip install .) or python -m music_streamer in the app/ folder"""

from __future__ import annotations

import errno
import logging
import os
import socket
import sys

from aiohttp import web

from . import __version__, i18n
from .config import Config
from .i18n import log_text
from .web import create_app, lan_ip


def browser_urls(host: str, port: int) -> list[str]:
    """Addresses for the browser (just a hint in the log)."""
    if host not in ("0.0.0.0", "::", ""):
        return [f"http://{'[' + host + ']' if ':' in host else host}:{port}/"]
    return [f"http://{lan_ip()}:{port}/", f"http://{socket.gethostname()}:{port}/"]


def main(argv: list[str] | None = None) -> int:
    cfg = Config.load(argv)
    i18n.set_server_language(i18n.resolve(cfg.language))
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    for noisy in ("pychromecast", "zeroconf", "aiohttp.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING if cfg.log_level != "DEBUG" else logging.INFO)
    log = logging.getLogger("music_streamer")
    log.info(log_text("log.starting", version=__version__, host=cfg.host, port=cfg.port, data=cfg.data_dir))
    log.info(log_text("log.language", language=i18n.server_language(),
                      web=cfg.language if cfg.language in i18n.LANGUAGES else log_text("log.web_auto")))

    try:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        if not os.access(cfg.data_dir, os.W_OK):
            raise PermissionError(errno.EACCES, log_text("log.not_writable"))
    except OSError as exc:
        log.error(log_text("log.data_dir", path=cfg.data_dir, error=exc.strerror or exc))
        return 1
    if cfg.auth:
        log.info(log_text("log.auth_on", user=cfg.auth.partition(":")[0]))
    if "*" in cfg.allowed_hosts:
        log.warning(log_text("log.host_check_off"))
    if not os.path.exists("/.dockerenv"):   # inside a container the internal address would be misleading
        for url in browser_urls(cfg.host, cfg.port):
            log.info(log_text("log.browser_url", url=url))

    app = create_app(cfg)
    try:
        web.run_app(app, host=cfg.host, port=cfg.port, access_log=None, print=None,
                    shutdown_timeout=5, handle_signals=True)
    except OSError as exc:
        if exc.errno == errno.EACCES:
            log.error(log_text("log.port_denied", port=cfg.port))
        elif exc.errno == errno.EADDRINUSE:
            log.error(log_text("log.port_in_use", port=cfg.port))
        else:
            log.error(log_text("log.start_failed", error=exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
