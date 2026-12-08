"""End-to-end test of the speaker control against two simulated Chromecast devices.

Requirements: fake_cast.py runs on 127.0.0.2 ("Wohnzimmer", living room) and 127.0.0.3 ("Küche", kitchen),
the Music Streamer runs with MS_SPEAKER_HOSTS=127.0.0.2,127.0.0.3 and MS_PREFETCH=3 (otherwise only the
next title is downloaded in advance) and has at least three short titles that are already cached.
Notices are checked by their message key (the web interface translates them).
"""

import asyncio
import sys
import time
from urllib.parse import urlsplit

import aiohttp

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8088"
HEADERS = {"X-Requested-With": "music-streamer", "X-User-Name": "Alex"}
LIVING, KITCHEN = "http://127.0.0.2:8008", "http://127.0.0.3:8008"


async def post(session, path, data=None, expect=200):
    async with session.post(BASE + path, json=data or {}, headers=HEADERS) as response:
        body = await response.json()
        assert response.status == expect, (path, response.status, body)
        return body


async def state(session):
    async with session.get(BASE + "/api/state") as response:
        return await response.json()


async def fake(session, base, action=None, **params):
    if action:
        async with session.post(f"{base}/control/{action}", params=params) as response:
            return await response.json()
    async with session.get(f"{base}/control/log") as response:
        return await response.json()


async def wait_for(check, timeout=15, label=""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = await check()
        if last:
            return last
        await asyncio.sleep(0.25)
    raise AssertionError(f"timeout: {label}")


def types(log, kind=None):
    return [m["type"] for m in log["messages"] if kind is None or m["ns"] == kind]


async def main():
    async with aiohttp.ClientSession() as s:
        for base in (LIVING, KITCHEN):
            await fake(s, base, "volume", level="0.4")
            await fake(s, base, "clear")
        st = await wait_for(lambda: _speakers(s), 40, "speakers found")
        names = {sp["name"]: sp["id"] for sp in st["speakers"]}
        assert {"Wohnzimmer", "Küche"} <= set(names), names
        assert all(sp["model"] == "Mi Smart Speaker" for sp in st["speakers"])
        print(f"✓ Speakers found: {', '.join(names)}")

        await post(s, "/api/output", {"id": names["Wohnzimmer"]})
        st = await state(s)
        assert st["output"]["name"] == "Wohnzimmer" and st["output"]["state"] == "ok"
        assert abs((st["output"]["volume"] or 0) - 0.4) < 0.01
        print("✓ Wohnzimmer selected, connected, volume reported (40 %)")

        # play: the jukebox loads the title onto the speaker, which fetches the file from the server
        await post(s, "/api/player/play")
        log = await wait_for(lambda: _fake_playing(s, LIVING), 15, "speaker plays")
        load = [m for m in log["messages"] if m["type"] == "LOAD"][-1]["data"]
        assert "LAUNCH" in types(log)
        port = urlsplit(BASE).port or 80
        assert load["media"]["contentId"].startswith(f"http://127.0.0.1:{port}/media/"), load["media"]["contentId"]
        assert load["media"]["streamType"] == "BUFFERED" and load["media"]["metadata"]["metadataType"] == 3
        fetch = log["fetches"][-1]
        assert fetch["status"] in (200, 206) and fetch["content_type"].startswith("audio/")
        assert fetch["accept_ranges"] == "bytes"
        st = await wait_for(lambda: _state_if(s, lambda x: x["player"]["state"] == "playing" and not x["player"]["buffering"]),
                            10, "jukebox confirms playback")
        first = st["current"]
        print(f"✓ Speaker plays \"{first['title']}\" – file fetched ({fetch['status']}, {fetch['content_type']})")

        await asyncio.sleep(1.0)
        await post(s, "/api/player/pause")
        log = await fake(s, LIVING)
        assert log["status"]["player_state"] == "PAUSED"
        st = await state(s)
        assert st["player"]["state"] == "paused"
        await post(s, "/api/player/play")
        log = await fake(s, LIVING)
        assert log["status"]["player_state"] == "PLAYING"
        print("✓ Pause/play from the web interface reach the speaker")

        await post(s, "/api/player/volume", {"level": 0.25})
        log = await fake(s, LIVING)
        assert abs(log["status"]["volume"] - 0.25) < 0.01
        await fake(s, LIVING, "volume", level="0.6")
        await wait_for(lambda: _state_if(s, lambda x: abs((x["output"]["volume"] or 0) - 0.6) < 0.01), 5,
                       "volume from the device")
        print("✓ Volume in both directions (web → speaker, button on the speaker → web)")

        # pause on the device (button) and continue
        await fake(s, LIVING, "pause")
        await wait_for(lambda: _state_if(s, lambda x: x["player"]["state"] == "paused"), 5, "pause button")
        await fake(s, LIVING, "play")
        await wait_for(lambda: _state_if(s, lambda x: x["player"]["state"] == "playing"), 5, "play button")
        print("✓ Pause/play on the device shows up in the web interface")

        # seek to just before the end → the speaker reports FINISHED → the next title is loaded
        duration = first["duration"]
        await post(s, "/api/player/seek", {"position": duration - 1.5})
        log = await fake(s, LIVING)
        seek = [m for m in log["messages"] if m["type"] == "SEEK"][-1]["data"]
        assert abs(seek["currentTime"] - (duration - 1.5)) < 0.01
        st = await wait_for(lambda: _state_if(s, lambda x: x["current"] and x["current"]["id"] != first["id"]
                                              and not x["player"]["buffering"]), 10, "next title")
        second = st["current"]
        log = await fake(s, LIVING)
        assert log["status"]["title"] == second["title"] and log["status"]["player_state"] == "PLAYING"
        assert st["history"][0]["id"] == first["id"]
        print(f"✓ End of title on the speaker → automatically on to \"{second['title']}\"")

        # voice command "stop" → the jukebox pauses, play reloads at the same position
        await asyncio.sleep(1.0)
        await fake(s, LIVING, "stop")
        st = await wait_for(lambda: _state_if(s, lambda x: x["player"]["state"] == "paused"), 5, "stop on the device")
        assert (st["player"]["notice"] or {}).get("key") == "msg.playback_stopped", st["player"]["notice"]
        stopped_at = st["player"]["position"]
        await post(s, "/api/player/play")
        log = await wait_for(lambda: _fake_playing(s, LIVING), 10, "reloaded")
        load = [m for m in log["messages"] if m["type"] == "LOAD"][-1]["data"]
        assert abs(load["currentTime"] - stopped_at) < 0.6, (load["currentTime"], stopped_at)
        print(f"✓ Stop by voice command → paused; ▶ reloads at the same position ({stopped_at:.1f} s)")

        # another app (Spotify) takes over the speaker
        await asyncio.sleep(0.8)
        await fake(s, LIVING, "takeover")
        st = await wait_for(lambda: _state_if(s, lambda x: x["player"]["state"] == "paused"), 6, "takeover")
        assert (st["player"]["notice"] or {}).get("key") in ("msg.taken_over", "msg.taken_over_app"), st["player"]["notice"]
        log = await fake(s, LIVING)
        assert log["status"]["app"] == "CC32E753", "the jukebox must not push Spotify away right away"
        await post(s, "/api/player/play")
        log = await wait_for(lambda: _fake_playing(s, LIVING), 10, "taken back")
        assert log["status"]["app"] == "CC1AD845"
        print("✓ Another app takes over → the jukebox pauses; ▶ takes the speaker back")

        # switch to the kitchen: the living room is released, the kitchen continues at the same position
        await asyncio.sleep(1.0)
        before = (await state(s))["player"]["position"]
        await post(s, "/api/output", {"id": names["Küche"]})
        log_k = await wait_for(lambda: _fake_playing(s, KITCHEN), 10, "kitchen plays")
        load = [m for m in log_k["messages"] if m["type"] == "LOAD"][-1]["data"]
        assert abs(load["currentTime"] - before) < 1.0, (load["currentTime"], before)
        await wait_for(lambda: _fake_if(s, LIVING, lambda log: log["status"]["app"] is None), 6, "living room released")
        print(f"✓ Switch Wohnzimmer → Küche at {load['currentTime']:.1f} s, Wohnzimmer was released")

        # network drop: pychromecast reconnects, playback continues and moves on at the end
        st = await state(s)
        current = st["current"]
        await post(s, "/api/player/seek", {"position": current["duration"] - 6})
        await fake(s, KITCHEN, "drop")
        await asyncio.sleep(1.0)
        st = await wait_for(lambda: _state_if(s, lambda x: x["current"] and x["current"]["id"] != current["id"]),
                            60, "continues after the network drop")
        print(f"✓ After the lost connection automatically on to \"{st['current']['title']}\"")

        # back to the browser: the kitchen is released
        await post(s, "/api/output", {"id": "browser"})
        await wait_for(lambda: _fake_if(s, KITCHEN, lambda log: log["status"]["app"] is None), 6, "kitchen released")
        st = await state(s)
        assert st["output"]["kind"] == "browser"
        print("✓ Back to browser only, Küche released")

        await post(s, "/api/output", {"id": "does-not-exist"}, expect=404)
        print("\nAll speaker tests passed.")


async def _speakers(s):
    st = await state(s)
    return st if len(st["speakers"]) >= 2 else None


async def _state_if(s, predicate):
    st = await state(s)
    return st if predicate(st) else None


async def _fake_playing(s, base):
    log = await fake(s, base)
    return log if log["status"]["player_state"] == "PLAYING" else None


async def _fake_if(s, base, predicate):
    log = await fake(s, base)
    return log if predicate(log) else None


asyncio.run(main())
