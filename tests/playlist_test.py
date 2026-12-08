"""Playlist import test: the order is kept, the import blocks nothing, no title is downloaded twice.
Runs without network, yt-dlp and speakers (the fetcher is simulated).

Run: venv/bin/python tests/playlist_test.py
"""

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from music_streamer.config import Config  # noqa: E402
from music_streamer.fetcher import Fetcher  # noqa: E402
from music_streamer.jukebox import Jukebox  # noqa: E402

PLAYLIST = "https://www.youtube.com/playlist?list=PLtestplaylist00"
VIDEOS = ["aaaaaaaaaa1", "bbbbbbbbbb2", "cccccccccc3", "dddddddddd4"]


class FakeFetcher(Fetcher):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.downloads = []
        self.resolve_started = asyncio.Event()
        self.resolve_go = asyncio.Event()

    async def detect_version(self):
        self.version = "fake"
        return self.version

    async def resolve(self, url):
        assert url == PLAYLIST, url
        self.resolve_started.set()
        await self.resolve_go.wait()          # the import takes a while – the jukebox must not hang meanwhile
        return [{"url": f"https://www.youtube.com/watch?v={v}", "title": f"Title {v[-1]}", "artist": "Test",
                 "duration": 2.0, "thumbnail": None, "artwork": None, "media_key": f"Youtube-{v}",
                 "is_live": False} for v in VIDEOS]

    async def download(self, url, on_progress):
        await asyncio.sleep(0.02)
        video = url.rsplit("=", 1)[-1]
        key = f"Youtube-{video}"
        (self.cache_dir / f"{key}.m4a").write_bytes(b"x" * 100)
        self.downloads.append(key)
        return {"url": url, "title": f"Title {video[-1]}", "artist": "Test", "duration": 2.0, "thumbnail": None,
                "artwork": None, "media_key": key, "is_live": False, "file": f"{key}.m4a", "mime": "audio/mp4"}

    async def probe_duration(self, filename):
        return 2.0


async def wait_until(check, timeout=5.0, label=""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timeout: {label}")


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["MS_DATA_DIR"] = tmp
        os.environ["MS_CONFIG"] = os.devnull   # ignore config.env/.env of the project
        cfg = Config.load(["--no-discovery", "--port", "0"])
        cfg.ytdlp, cfg.ffmpeg, cfg.ffprobe = "/nonexistent/yt-dlp", None, None
        fetcher = FakeFetcher(cfg)
        box = Jukebox(cfg, fetcher)
        await box.start()
        try:
            box.client_connected("c1", "Anna")
            box.client_update("c1", "Anna", True)
            added = await box.add(PLAYLIST, "Anna")
            assert added[0]["status"] == "resolving"
            await fetcher.resolve_started.wait()
            # while the import runs, the jukebox keeps reacting (here: a single request)
            await asyncio.wait_for(box.add("https://www.youtube.com/watch?v=eeeeeeeeee5", "Bob"), 1.0)
            print("✓ The import runs in the background, the jukebox takes more requests meanwhile")

            fetcher.resolve_go.set()
            await wait_until(lambda: len(box.items) == 5 and all(i.status != "resolving" for i in box.items.values()),
                             label="import done")
            order = [box.items[i].media_key for i in ([box.current] if box.current else []) + box.queue]
            expected = [f"Youtube-{v}" for v in VIDEOS] + ["Youtube-eeeeeeeeee5"]
            assert order == expected, order
            print("✓ Titles are in playlist order, the single request after them")

            played = []
            for _ in range(5):
                await wait_until(lambda: box.current and box.items[box.current].status == "ready", label="playable")
                played.append(box.items[box.current].media_key)
                await box.next()
            assert played == expected, played
            print("✓ Played in playlist order")

            # the same playlist again: no title is downloaded again, it is still in the cache
            before = len(fetcher.downloads)
            fetcher.resolve_started.clear()
            await box.add(PLAYLIST, "Bob")
            await wait_until(lambda: len(box.items) == 9 and all(i.status != "resolving" for i in box.items.values()),
                             label="second import")
            for _ in range(4):
                await wait_until(lambda: box.current and box.items[box.current].status == "ready", label="playable")
                await box.next()
            await asyncio.sleep(0.2)
            assert len(fetcher.downloads) == before, (before, fetcher.downloads)
            print("✓ The same titles are not downloaded again")
        finally:
            await box.stop()
    print("All playlist tests passed.")


if __name__ == "__main__":
    asyncio.run(main())
