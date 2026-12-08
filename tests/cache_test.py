"""Cache test: at most MS_CACHE_MAX_FILES titles stay, only the current and the next title are
downloaded in advance. Runs without network, yt-dlp and speakers.

Run: venv/bin/python tests/cache_test.py
"""

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from music_streamer.config import Config  # noqa: E402
from music_streamer.fetcher import Fetcher  # noqa: E402
from music_streamer.jukebox import Jukebox  # noqa: E402


class FakeFetcher(Fetcher):
    """Writes a small file into the cache instead of downloading."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.downloads = []

    async def detect_version(self):
        self.version = "fake"
        return self.version

    async def download(self, url, on_progress):
        await asyncio.sleep(0.02)
        video = url.rsplit("=", 1)[-1]
        key = f"Youtube-{video}"
        final = self.cache_dir / f"{key}.m4a"
        final.write_bytes(b"x" * 1000)
        self.downloads.append(key)
        on_progress(0.99)
        return {"url": url, "title": f"Song {video}", "artist": "Test", "duration": 2.0,
                "thumbnail": None, "artwork": None, "media_key": key, "is_live": False,
                "file": final.name, "mime": "audio/mp4"}

    async def probe_duration(self, filename):
        return 2.0


def cache_files(cfg):
    return sorted(p.name for p in cfg.cache_dir.iterdir() if not p.name.startswith("."))


async def wait_until(check, timeout=5.0, label=""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timeout: {label}")


def make(data_dir: Path):
    os.environ["MS_DATA_DIR"] = str(data_dir)
    os.environ["MS_CONFIG"] = os.devnull   # ignore config.env/.env of the project
    cfg = Config.load(["--no-discovery", "--port", "0"])
    cfg.ytdlp = "/nonexistent/yt-dlp"
    cfg.ffmpeg = cfg.ffprobe = None
    assert cfg.cache_max_files == 5 and cfg.prefetch == 1, (cfg.cache_max_files, cfg.prefetch)
    fetcher = FakeFetcher(cfg)
    return cfg, fetcher, Jukebox(cfg, fetcher)


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        cfg, fetcher, box = make(data)
        await box.start()
        try:
            box.client_connected("c1", "Anna")
            box.client_update("c1", "Anna", True)   # someone listens in the browser
            videos = [f"video{n:02d}abcde"[:11] for n in range(1, 9)]
            for video in videos:
                await box.add(f"https://www.youtube.com/watch?v={video}", "Anna")
            await wait_until(lambda: box.current and box.items[box.current].status == "ready", label="first title")

            # only the current and the next title are downloaded, not the whole playlist
            await asyncio.sleep(0.3)
            assert len(fetcher.downloads) == 2, fetcher.downloads
            assert cache_files(cfg) == ["Youtube-video01abcd.m4a", "Youtube-video02abcd.m4a"], cache_files(cfg)
            ready = [i for i in box.queue if box.items[i].status == "ready"]
            assert len(ready) == 1, "only the next title should be downloaded in advance"
            print("✓ Only the current and the next title are downloaded in advance")

            # skip six times: never more than 5 files stay
            for n in range(6):
                await box.next()
                await wait_until(lambda: box.items[box.current].status == "ready", label=f"title {n + 2}")
                await asyncio.sleep(0.2)
                files = cache_files(cfg)
                assert len(files) <= 5, files
                assert box.items[box.current].file in files, "the current title must be in the cache"
            files = cache_files(cfg)
            assert len(files) == 5, files
            assert "Youtube-video01abcd.m4a" not in files and "Youtube-video02abcd.m4a" not in files, files
            assert "Youtube-video07abcd.m4a" in files and "Youtube-video08abcd.m4a" in files, files
            print(f"✓ After 8 titles there are 5 files in the cache: {', '.join(files)}")

            # the current title is never deleted, even if it is the oldest file
            current_file = box.items[box.current].file
            os.utime(cfg.cache_dir / current_file, (1, 1))
            for video in ("video09abcde"[:11], "video10abcde"[:11]):
                await box.add(f"https://www.youtube.com/watch?v={video}", "Anna", where="next")
            await wait_until(lambda: "Youtube-video10abcd.m4a" in cache_files(cfg), label="more titles downloaded")
            await asyncio.sleep(0.2)
            assert current_file in cache_files(cfg), cache_files(cfg)
            assert len(cache_files(cfg)) <= 5, cache_files(cfg)
            print("✓ The current title stays even as the oldest file")

            # a played title from the history comes straight from the cache, without a new download
            downloads_before = len(fetcher.downloads)
            cached_id = next(i for i in box.history if box.items[i].file in cache_files(cfg))
            await box.jump(cached_id, "Anna")
            await wait_until(lambda: box.items[box.current].status == "ready", label="from the cache")
            assert len(fetcher.downloads) == downloads_before, "no new download needed"
            print("✓ A cached title from the history needs no new download")
        finally:
            await box.stop()

        # restart with a cache that is too full: trimmed to the limit, the current title stays
        for n in range(20, 28):
            path = data / "cache" / f"Youtube-video{n}abcd.m4a"
            path.write_bytes(b"y" * 10)
            os.utime(path, (n, n))
        cfg, fetcher, box = make(data)
        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        current_file = saved["items"][saved["current"]]["file"]
        os.utime(data / "cache" / current_file, (1, 1))   # the current title is the oldest file
        await box.start()
        try:
            files = cache_files(cfg)
            assert len(files) == 5, files
            assert current_file in files, files
            assert "Youtube-video27abcd.m4a" in files and "Youtube-video20abcd.m4a" not in files, files
            waiting = [i for i in box.queue if box.items[i].status == "waiting" and box.items[i].file is None]
            assert all(box.items[i].file in files for i in box.items if box.items[i].file), "no entry points to a deleted file"
            print(f"✓ At startup a cache that is too full is trimmed to 5 files ({len(waiting)} waiting again)")
        finally:
            await box.stop()
    print("All cache tests passed.")


if __name__ == "__main__":
    asyncio.run(main())
