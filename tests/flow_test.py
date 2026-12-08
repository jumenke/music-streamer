"""Flow test against a running server in browser mode.

Run: python tests/flow_test.py http://localhost:8088
Expects a playlist with at least four short titles (5–10 s) that are already cached.
Since the server normally only downloads the next title in advance, start it with MS_PREFETCH=4.
"""

import asyncio
import sys
import time

import aiohttp

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8088"
HEADERS = {"X-Requested-With": "music-streamer", "X-User-Name": "Anna"}


async def post(session, path, data=None, expect=200):
    async with session.post(BASE + path, json=data or {}, headers=HEADERS) as response:
        body = await response.json()
        assert response.status == expect, (path, response.status, body)
        return body


async def get_state(session):
    async with session.get(BASE + "/api/state") as response:
        return await response.json()


def title(item):
    return item and (item.get("title") or item.get("url"))


async def wait_for(session, predicate, timeout=20, label=""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = await get_state(session)
        if predicate(state):
            return state
        await asyncio.sleep(0.25)
    raise AssertionError(f"timeout: {label}")


async def listen(session, client_id, stop):
    async with session.get(f"{BASE}/api/events?client={client_id}&name=Anna") as response:
        async for _line in response.content:
            if stop.is_set():
                return


async def main():
    async with aiohttp.ClientSession() as session:
        state = await get_state(session)
        ready = [i for i in state["queue"] if i["status"] == "ready"]
        assert len(ready) >= 4, "at least four cached titles needed (start the server with MS_PREFETCH=4)"
        assert state["player"]["state"] == "stopped"
        print("✓ Start: stopped, because nobody is listening")

        stop = asyncio.Event()
        listener = asyncio.create_task(listen(session, "client-1", stop))
        await asyncio.sleep(0.5)
        await post(session, "/api/presence", {"client": "client-1", "listening": True})
        state = await wait_for(session, lambda s: s["player"]["state"] == "playing" and s["current"], label="autostart")
        first = state["current"]
        assert first["id"] == ready[0]["id"], "the first cached title should start"
        assert state["listeners"] == 1 and state["people"][0]["name"] == "Anna"
        print(f"✓ Autostart with a listener: {title(first)}")

        await asyncio.sleep(1.2)
        await post(session, "/api/player/pause")
        paused = await get_state(session)
        await asyncio.sleep(1.0)
        later = await get_state(session)
        assert paused["player"]["state"] == "paused"
        assert abs(later["player"]["position"] - paused["player"]["position"]) < 0.05
        assert paused["player"]["position"] > 0.9
        print(f"✓ Pause keeps the position ({paused['player']['position']:.2f} s)")

        await post(session, "/api/player/play")
        await asyncio.sleep(1.0)
        state = await get_state(session)
        assert state["player"]["state"] == "playing" and state["player"]["position"] > paused["player"]["position"] + 0.8
        print("✓ Play continues from the paused position")

        duration = state["current"]["duration"]
        await post(session, "/api/player/seek", {"position": duration - 1.5})
        state = await wait_for(session, lambda s: s["current"] and s["current"]["id"] != first["id"], timeout=6,
                               label="automatic next title")
        second = state["current"]
        assert state["history"][0]["id"] == first["id"]
        print(f"✓ Seeking to the end → automatically on to {title(second)}; the first one is in the history")

        await post(session, "/api/player/next")
        state = await get_state(session)
        third = state["current"]
        assert third["id"] != second["id"] and state["history"][0]["id"] == second["id"]
        print(f"✓ Skip → {title(third)}")

        await post(session, "/api/player/previous")
        state = await get_state(session)
        assert state["current"]["id"] == second["id"], "previous should play the title before"
        assert state["queue"][0]["id"] == third["id"], "the skipped title is back at the front"
        print("✓ Previous brings back the title before, the current one moves back to the front")

        # move, shuffle, play again, remove
        queue_ids = [i["id"] for i in state["queue"]]
        if len(queue_ids) >= 2:
            await post(session, f"/api/items/{queue_ids[-1]}/move", {"to": "next"})
            state = await get_state(session)
            assert state["queue"][0]["id"] == queue_ids[-1]
            await post(session, f"/api/items/{queue_ids[-1]}/move", {"to": "end"})
            state = await get_state(session)
            assert state["queue"][-1]["id"] == queue_ids[-1]
            print("✓ Move (play next / to the end)")
        await post(session, "/api/playlist/shuffle")
        state = await get_state(session)
        assert sorted(i["id"] for i in state["queue"]) == sorted(queue_ids)
        print("✓ Shuffle keeps all titles")

        await post(session, f"/api/items/{first['id']}/requeue", {"where": "next"})
        state = await get_state(session)
        assert state["queue"][0]["title"] == first["title"] and state["queue"][0]["added_by"] == "Anna"
        assert state["queue"][0]["status"] == "ready"
        requeued = state["queue"][0]["id"]
        print("✓ Queue a title from the history again (ready at once, from the cache)")

        await post(session, f"/api/items/{requeued}/play")
        state = await get_state(session)
        assert state["current"]["id"] == requeued and state["history"][0]["id"] == second["id"]
        print("✓ \"Play now\" jumps to the title, the previous one goes to the history")

        await post(session, f"/api/items/{requeued}/remove")
        state = await get_state(session)
        assert state["current"] is None or state["current"]["id"] != requeued
        assert all(i["id"] != requeued for i in state["history"])
        print("✓ Removing the current title = skip without a history entry")

        await post(session, "/api/player/repeat", {"on": True})
        state = await get_state(session)
        playing = state["current"]
        await post(session, "/api/player/seek", {"position": playing["duration"] - 1})
        state = await wait_for(session, lambda s: s["current"] and s["current"]["id"] != playing["id"], timeout=6,
                               label="repeat")
        assert state["queue"][-1]["title"] == playing["title"], "with repeat the title goes to the end"
        await post(session, "/api/player/repeat", {"on": False})
        print("✓ Repeat puts played titles back at the end")

        await post(session, "/api/items/doesnotexist/play", expect=404)
        await post(session, "/api/player/seek", {"position": "abc"}, expect=400)
        await post(session, "/api/player/volume", {"level": 0.5}, expect=400)
        print("✓ Error cases return understandable messages")

        # listener gone → paused after 20 s
        stop.set()
        listener.cancel()
        state = await wait_for(session, lambda s: s["listeners"] == 0, timeout=5, label="listener gone")
        if state["player"]["state"] == "playing":
            state = await wait_for(session, lambda s: s["player"]["state"] != "playing", timeout=40,
                                   label="pause without listeners")
            notice = (state["player"]["notice"] or {}).get("key", "")
            print(f"✓ Without listeners, playback pauses/ends ({state['player']['state']}: {notice})")
        print("\nAll flow tests passed.")


asyncio.run(main())
