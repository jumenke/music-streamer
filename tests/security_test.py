"""Test of the protections and the settings: host name check (DNS rebinding), login, signed audio
links, strict JSON, playlist limit, link checks, configuration files and the standard configuration.
Runs without network, yt-dlp and speakers.

Run: venv/bin/python tests/security_test.py
"""

import asyncio
import base64
import contextlib
import io
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from music_streamer import config as config_module  # noqa: E402
from music_streamer.config import OPTIONS, Config  # noqa: E402
from music_streamer.fetcher import Fetcher  # noqa: E402
from music_streamer.security import MAX_FAILS  # noqa: E402
from music_streamer.web import JUKEBOX, create_app  # noqa: E402

logging.getLogger("music_streamer").setLevel(logging.ERROR)   # do not print expected warnings

CSRF = {"X-Requested-With": "music-streamer", "X-User-Name": "Tester"}
PROJECT = Path(__file__).resolve().parent.parent


def basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


class FakeFetcher(Fetcher):
    async def detect_version(self):
        self.version = "fake"
        return self.version

    async def download(self, url, on_progress):
        await asyncio.sleep(0.01)
        key = "Youtube-" + url.rsplit("=", 1)[-1]
        final = self.cache_dir / f"{key}.m4a"
        final.write_bytes(b"audio" * 100)
        return {"url": url, "title": "Song", "artist": "Test", "duration": 2.0, "thumbnail": None,
                "artwork": None, "media_key": key, "is_live": False, "file": final.name, "mime": "audio/mp4"}

    async def probe_duration(self, filename):
        return 2.0


def environ(**values):
    """Environment without MS_* variables; by default no configuration file is read."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("MS_")}
    clean["MS_CONFIG"] = os.devnull
    clean.update(values)
    return mock.patch.dict(os.environ, clean, clear=True)


@contextlib.asynccontextmanager
async def client(tmp, *args):
    with environ(MS_DATA_DIR=tmp):
        cfg = Config.load(["--no-discovery", "--port", "0", *args])
    cfg.ytdlp, cfg.ffmpeg, cfg.ffprobe = "/nonexistent/yt-dlp", None, None
    app = create_app(cfg)
    box = app[JUKEBOX]
    box.fetcher = FakeFetcher(cfg)

    async def no_oembed(*_args):   # no network in the test
        return None

    box._fill_oembed = no_oembed
    async with TestClient(TestServer(app)) as c:
        yield c, box


async def wait_until(check, timeout=5.0, label=""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timeout: {label}")


async def test_hosts(tmp):
    async with client(tmp, "--allowed-hosts", "musik.example.com") as (c, _):
        for host, expected in (("evil.example", 421), ("127.0.0.1:8088", 200), ("[::1]:8088", 200),
                               ("localhost:8088", 200), ("musik.example.com", 200), ("musik.example.com.evil.example", 421)):
            response = await c.get("/api/state", headers={"Host": host})
            assert response.status == expected, (host, response.status)
    print("✓ Foreign host names are rejected (DNS rebinding), IP addresses and own names are not")


async def test_auth(tmp):
    async with client(tmp, "--auth", "alex:geheim") as (c, box):
        assert (await c.get("/")).status == 401
        assert (await c.get("/api/state", headers=basic("alex", "falsch"))).status == 401
        assert (await c.get("/api/health")).status == 200, "the health check must work without a login"
        response = await c.get("/api/state", headers=basic("alex", "geheim"))
        assert response.status == 200
        response = await c.post("/api/items", json={"url": "https://youtu.be/aaaaaaaaaa1"}, headers={**CSRF, **basic("alex", "geheim")})
        assert response.status == 200, await response.text()
        await wait_until(lambda: box.queue and box.items[box.queue[0]].status == "ready" or box.current_item()
                         and box.current_item().status == "ready", label="title cached")
        state = await (await c.get("/api/state", headers=basic("alex", "geheim"))).json()
        item = state["current"] or state["queue"][0]
        media = item["media"]
        assert "?t=" in media, media
        assert (await c.get(media)).status == 200, "a signed audio link must work without a login (speakers)"
        name = media.split("?")[0]
        assert (await c.get(name)).status == 401
        assert (await c.get(name + "?t=" + "0" * 32)).status == 401
        for _ in range(MAX_FAILS):
            await c.get("/api/state", headers=basic("alex", "rate"))
        assert (await c.get("/api/state", headers=basic("alex", "geheim"))).status == 429
    print("✓ Login: 401 without or with a wrong password, health check open, blocked after 10 failed attempts")
    print("✓ Audio links are signed and work without a login, but not without a valid signature")


async def test_strict_input(tmp):
    async with client(tmp, "--queue-limit", "2") as (c, box):
        for body in ('{"position": NaN}', '{"position": Infinity}', '{"position": 1e999}', '{"position": "1e999"}',
                     '{"position": "nan"}'):
            response = await c.post("/api/player/seek", data=body, headers={**CSRF, "Content-Type": "application/json"})
            assert response.status == 400, (body, response.status)
        response = await c.post("/api/player/volume", data='{"level": NaN}', headers={**CSRF, "Content-Type": "application/json"})
        assert response.status == 400
        assert (await c.post("/api/items", json={"url": "https://youtu.be/bbbbbbbbbb1"})).status == 403, "without the CSRF header"
        statuses = []
        for video in ("cccccccccc1", "cccccccccc2", "cccccccccc3", "cccccccccc4"):
            response = await c.post("/api/items", json={"url": f"https://youtu.be/{video}"}, headers=CSRF)
            statuses.append(response.status)
        assert statuses[-1] == 409, statuses
        assert len(box.queue) <= 2
        state = await (await c.get("/api/state")).text()
        assert "NaN" not in state and "Infinity" not in state
    print("✓ NaN/Infinity are rejected, the playlist has an upper limit, nothing works without the CSRF header")


def test_links(tmp):
    with environ(MS_DATA_DIR=tmp):
        cfg = Config.load(["--no-discovery"])
    fetcher = Fetcher(cfg)
    assert fetcher.allowed_url("https://soundcloud.com/a/b")
    assert fetcher.allowed_url("https://api-v2.soundcloud.com/tracks/1")
    for bad in ("http://192.168.0.1/admin", "https://evil.example/x", "javascript:alert(1)", "file:///etc/passwd",
                "https://youtube.com.evil.example/", None):
        assert fetcher.allowed_url(bad) is None, bad
    with environ(MS_DATA_DIR=tmp, MS_AUTH="a:b", AUTH="a:b"):
        env = Fetcher(cfg)._env
        assert "MS_AUTH" not in env and "AUTH" not in env
    print("✓ Playlist entries and metadata may only point to allowed sites, the password is not passed to yt-dlp")


def test_config(tmp):
    path = Path(tmp) / "custom.env"
    # names without MS_ in the file; the old names with MS_ (here MS_HISTORY_LIMIT) still work
    path.write_text("# comment\nPORT=7000\nTITLE='Party Jukebox'\nexport PREFETCH=3\nDISCOVERY=nein\n"
                    "AUTH=alex:geheim\nCACHE_MAX_GB=0,5\nYTDLP_AUTO_UPDATE=1\nMS_HISTORY_LIMIT=30\n", encoding="utf-8")
    with environ(MS_PORT="7001", MS_DATA_DIR=tmp):
        cfg = Config.load(["--config", str(path), "--prefetch", "2"])
    assert cfg.port == 7001, "environment before file"
    assert cfg.prefetch == 2, "command line before file"
    assert cfg.title == "Party Jukebox" and cfg.discovery is False and cfg.auth == "alex:geheim"
    assert cfg.cache_max_bytes == 512 * 1024**2 and cfg.history_limit == 30
    with environ(MS_CONFIG=str(path), MS_DATA_DIR=tmp):
        cfg = Config.load([])
    assert (cfg.port, cfg.prefetch) == (7000, 3)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        config_module.print_config(cfg, [path])
    assert "\nAUTH=alex:***" in out.getvalue() and "geheim" not in out.getvalue()
    assert "\nTITLE='Party Jukebox'" in out.getvalue() and "\nMS_" not in out.getvalue()
    for bad in (["--port", "eighty"], ["--log-level", "loud"], ["--auth", "nameonly"], ["--public-url", "192.168.1.2"]):
        with environ(MS_DATA_DIR=tmp), contextlib.redirect_stderr(io.StringIO()):
            try:
                Config.load(bad)
            except SystemExit as exc:
                assert exc.code == 2, bad
            else:
                raise AssertionError(f"{bad} should have been rejected")
    err = io.StringIO()
    with environ(MS_DATA_DIR=tmp, MS_PREFETCH="99"), contextlib.redirect_stderr(err):
        assert Config.load([]).prefetch == 20
    assert "PREFETCH" in err.getvalue()
    path.write_text("PROT=80\nCOMPOSE_PROJECT_NAME=jukebox\n", encoding="utf-8")
    err = io.StringIO()
    with environ(MS_DATA_DIR=tmp), contextlib.redirect_stderr(err):
        Config.load(["--config", str(path)])
    assert "PROT" in err.getvalue() and "COMPOSE_PROJECT_NAME" not in err.getvalue()
    # Environment variables without MS_ only count where the Docker image switches that on
    with environ(MS_DATA_DIR=tmp, PORT="7005", TITLE="Plain"):
        cfg = Config.load(["--config", os.devnull])
        assert (cfg.port, cfg.title) == (8088, "Music Streamer"), "plain names in the environment are ignored"
    with environ(MS_DATA_DIR=tmp, PORT="7005", TITLE="Plain", MS_READ_PLAIN_ENV="1", MS_TITLE="Prefixed"):
        cfg = Config.load(["--config", os.devnull])
        assert (cfg.port, cfg.title) == (7005, "Prefixed"), "with the switch: plain names count, MS_ names win"
    print("✓ Settings: command line before environment before file, errors and typos are reported")


def test_standard_config(tmp):
    # config.env documents every setting; its values must be the built-in defaults
    values = config_module.read_config_file(PROJECT / config_module.STANDARD_CONFIG)
    defaults = Config()
    for option in OPTIONS:
        assert option.key in values, f"{option.key} missing in {config_module.STANDARD_CONFIG}"
        raw = values[option.key]
        if option.name in config_module.AUTO_DETECT or option.name == "data_dir":
            assert raw == "", f"{option.key} should be empty (automatic)"
            continue
        value = config_module.convert(option, raw) if raw else getattr(defaults, option.name)
        if option.name == "public_url":
            value = value or None
        assert value == getattr(defaults, option.name), (option.key, value, getattr(defaults, option.name))
    text = (PROJECT / config_module.STANDARD_CONFIG).read_text(encoding="utf-8")
    assert not re.search(r"^MS_", text, re.M), "the standard configuration uses the names without MS_"

    # in a checkout: config.env plus .env (overrides), relative paths relative to the file
    project = Path(tmp) / "checkout"
    project.mkdir()
    (project / "config.env").write_text("PORT=7000\nDATA_DIR=daten\n", encoding="utf-8")
    with environ(MS_CONFIG=""), mock.patch.object(config_module, "PROJECT_DIR", project):
        cfg = Config.load([])
        assert (cfg.port, cfg.data_dir) == (7000, project / "daten"), (cfg.port, cfg.data_dir)
        (project / ".env").write_text("PORT=7001\n", encoding="utf-8")
        assert Config.load([]).port == 7001, ".env overrides config.env"
        assert Config.load(["--config", os.devnull]).port == 8088, "--config replaces the standard files"

    # installed package (no config.env next to it): ~/.config/music-streamer/config.env
    user_dir = Path(tmp) / "xdg" / "music-streamer"
    user_dir.mkdir(parents=True)
    (user_dir / "config.env").write_text("PORT=7002\n", encoding="utf-8")
    with environ(MS_CONFIG="", XDG_CONFIG_HOME=str(Path(tmp) / "xdg")), \
            mock.patch.object(config_module, "PROJECT_DIR", Path(tmp) / "site-packages"):
        assert Config.load([]).port == 7002
    print("✓ Standard configuration: matches the defaults, .env overrides it, installed packages use ~/.config")


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        test_config(tmp)
        test_standard_config(tmp)
        test_links(tmp)
    for test in (test_hosts, test_auth, test_strict_input):
        with tempfile.TemporaryDirectory() as tmp:
            await test(tmp)
    print("All protection and settings tests passed.")


if __name__ == "__main__":
    asyncio.run(main())
