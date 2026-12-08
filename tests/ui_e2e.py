"""Browser test of the real web interface: two people, listening along in the browser, speaker selection.

Requirements as for cast_test.py, plus a test server for audio files on 127.0.0.1:9876 serving
long1.mp3, long2.m4a and long3.opus (45 seconds each).
Run (with Playwright and Chrome): python3 tests/ui_e2e.py http://127.0.0.1:8088
The browsers ask for German (as most of the checks use the German texts); at the end one person
switches to English. If zxing-cpp is installed (pip install zxing-cpp), the QR code is decoded too.
"""

import asyncio
import json
import re
import sys
import urllib.request

from playwright.async_api import async_playwright, expect

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8088"
MEDIA = "http://127.0.0.1:9876"
SHOTS = sys.argv[2] if len(sys.argv) > 2 else "/tmp/e2e"


def fake_log(host):
    with urllib.request.urlopen(f"http://{host}:8008/control/log") as response:
        return json.load(response)


async def login(browser, name, viewport):
    context = await browser.new_context(viewport=viewport, locale="de-DE")
    page = await context.new_page()
    errors = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    await page.goto(BASE)
    await expect(page.locator("#name-dialog")).to_be_visible()
    await page.fill("#name-input", name)
    await page.click("#name-save")
    await expect(page.locator("#me-name")).to_have_text(name)
    return context, page, errors


async def add(page, url, next_=False):
    await page.fill("#add-input", url)
    if next_:
        await page.check("#add-next")
    await page.click("#add-submit")
    await expect(page.locator("#add-input")).to_have_value("", timeout=15000)
    if next_:
        await page.uncheck("#add-next")


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path="/usr/bin/google-chrome",
                                          args=["--autoplay-policy=no-user-gesture-required"])
        alex_ctx, alex, alex_errors = await login(browser, "Alex", {"width": 390, "height": 844})
        anna_ctx, anna, anna_errors = await login(browser, "Anna", {"width": 1280, "height": 900})
        print("✓ Name prompt for both people")

        await expect(alex.locator("#people")).to_be_hidden()  # hidden on phones
        await expect(anna.locator(".person")).to_have_count(2)
        await expect(anna.locator("#people")).to_be_visible()
        print("✓ Anna sees that two people are online")

        await add(alex, f"{MEDIA}/long1.mp3")
        strip = alex.locator("#queue .strip").first
        await expect(strip.locator(".band-label")).to_have_text("Alex")
        await expect(strip.locator(".strip-time")).to_have_text("0:45", timeout=20000)
        await expect(anna.locator("#queue .strip")).to_have_count(1)
        print("✓ Link added, cached (band full, length 0:45), visible for Anna right away")

        # browser mode: nobody listens yet, so no autostart
        await expect(alex.locator("#now-title")).to_have_text("Bereit")
        await alex.click("#btn-play")
        await expect(alex.locator("#btn-listen")).to_have_attribute("aria-pressed", "true")
        await expect(alex.locator("#now-title")).to_have_text("long1", timeout=10000)
        await alex.wait_for_function("() => { const a = document.querySelector('#audio'); return !a.paused && a.currentTime > 1.0; }",
                                       timeout=15000)
        print("✓ ▶ starts playback and listening along – audio plays in the browser")

        await add(anna, f"{MEDIA}/long2.m4a")
        await expect(alex.locator("#queue .strip .band-label")).to_have_text(["Anna"], timeout=20000)
        await add(anna, f"{MEDIA}/long3.opus", next_=True)
        await expect(alex.locator("#queue .strip .strip-title")).to_have_text(["long3", "long2"], timeout=20000)
        print("✓ Anna's requests show up for Alex, \"play next\" queues at the front")

        await anna.click("#btn-play")  # currently playing → pause
        await alex.wait_for_function("() => document.querySelector('#audio').paused", timeout=8000)
        await expect(alex.locator("#btn-play")).to_have_attribute("aria-label", "Abspielen")
        await anna.click("#btn-play")
        await alex.wait_for_function("() => !document.querySelector('#audio').paused", timeout=8000)
        print("✓ Pause/play by Anna also controls Alex's playback")

        # action menu: long2 next
        await alex.locator("#queue .strip-card").nth(1).click()
        await alex.click("#item-actions >> text=Als Nächstes spielen")
        await expect(anna.locator("#queue .strip .strip-title")).to_have_text(["long2", "long3"], timeout=8000)
        print("✓ Action menu: order changed, updated for everyone")

        # choose a speaker
        await anna.click("#btn-output")
        await expect(anna.locator("#speaker-list .speaker")).to_have_count(3)
        await anna.click("#speaker-list >> text=Wohnzimmer")
        await expect(anna.locator("#output-name")).to_have_text("Wohnzimmer", timeout=15000)
        await expect(anna.locator("#volume-row")).to_be_visible()
        await anna.wait_for_function("() => document.querySelector('#status-line').textContent === ''", timeout=15000)
        log = fake_log("127.0.0.2")
        assert log["status"]["player_state"] == "PLAYING" and log["status"]["title"] == "long1", log["status"]
        await expect(alex.locator("#output-name")).to_have_text("Wohnzimmer")
        print("✓ Wohnzimmer chosen – the simulated Xiaomi continues \"long1\", volume visible")

        await anna.locator("#volume").fill("25")
        await anna.wait_for_timeout(800)
        assert abs(fake_log("127.0.0.2")["status"]["volume"] - 0.25) < 0.01
        print("✓ The volume slider sets the speaker")

        # a state update right after moving the slider (here: someone changes a setting at the same moment)
        # must not put the old value back before the new one is sent
        await anna.locator("#volume").fill("60")
        await anna.evaluate("""() => fetch('/api/player/repeat', {method: 'POST', body: JSON.stringify({on: false}),
            headers: {'Content-Type': 'application/json', 'X-Requested-With': 'music-streamer', 'X-User-Name': 'Alex'}})""")
        await anna.wait_for_timeout(800)
        volume = fake_log("127.0.0.2")["status"]["volume"]
        assert abs(volume - 0.6) < 0.01, volume
        await expect(anna.locator("#volume-value")).to_have_text("60 %")
        print("✓ An update arriving at the same moment does not undo the volume change")

        await anna.click("#btn-next")
        await expect(alex.locator("#now-title")).to_have_text("long2", timeout=10000)
        await anna.wait_for_timeout(1500)
        assert fake_log("127.0.0.2")["status"]["title"] == "long2"
        await expect(alex.locator("#history .hist-title").first).to_have_text("long1")
        print("✓ Skip: the speaker plays the next request, history updated")

        # search: YouTube cannot be reached from the test environment → understandable message instead of a crash
        await alex.fill("#add-input", "some song")
        await expect(alex.locator("#add-submit")).to_have_text("Suchen")
        await alex.click("#add-submit")
        await alex.wait_for_function(
            "() => { const n = document.querySelector('#results'); return n && !n.hidden && !n.textContent.startsWith('Suche auf YouTube'); }",
            timeout=70000)
        note = await alex.locator("#results").inner_text()
        assert "Netzwerkfehler" in note or "Treffer" in note, note
        print(f"✓ Search without internet shows a message: {note.strip()[:90]}")

        await alex.screenshot(path=f"{SHOTS}-alex.png", full_page=True)
        await anna.screenshot(path=f"{SHOTS}-anna.png", full_page=True)

        await anna.click("#btn-output")
        await anna.click("#speaker-list >> text=Nur im Browser")
        await expect(anna.locator("#output-name")).to_have_text("Nur Browser", timeout=10000)
        print("✓ Back to browser only")

        # QR code for joining: the address this browser uses, as a readable code
        await anna.click("#btn-invite")
        await expect(anna.locator("#invite-url")).to_have_text(BASE + "/", timeout=8000)
        await anna.wait_for_function("() => { const i = document.querySelector('#invite-qr'); return i.complete && i.naturalWidth > 0; }")
        try:
            import io

            import numpy
            import zxingcpp
            from PIL import Image
            shot = await anna.locator("#invite-qr").screenshot()
            found = zxingcpp.read_barcodes(numpy.array(Image.open(io.BytesIO(shot)).convert("L")))
            assert found and found[0].text == BASE + "/", found
            print(f"✓ Invite: QR code shows {BASE}/ and decodes correctly")
        except ImportError:
            print(f"✓ Invite: QR code for {BASE}/ is shown (install zxing-cpp to decode it as well)")
        await anna.click("#invite-close")

        # Anna switches to English: texts change without reloading, server messages follow
        await anna.locator("footer .lang[data-lang=en]").click()
        await expect(anna.locator("html")).to_have_attribute("lang", "en")
        await expect(anna.locator("#queue-heading")).to_contain_text("Up next")
        await expect(anna.locator("#add-submit")).to_have_text("Add")
        await expect(anna.locator("#output-name")).to_have_text("Browser only")
        await expect(anna.locator("#btn-play")).to_have_attribute("aria-label", re.compile("^(Play|Pause)$"))
        await expect(alex.locator("#queue-heading")).to_contain_text("Als Nächstes")   # Alex stays German
        reply = await anna.evaluate("""() => fetch('/api/player/volume', {method: 'POST', body: '{"level": "loud"}',
            headers: {'Content-Type': 'application/json', 'X-Requested-With': 'music-streamer', 'X-User-Name': 'Anna'}})
            .then((r) => r.json())""")
        assert reply["error"] == "Invalid volume." and reply["code"] == "msg.invalid_volume", reply
        await anna.reload()
        await expect(anna.locator("#add-submit")).to_have_text("Add")   # the choice survives a reload (cookie)
        print("✓ Language switch: English without reloading, kept after reloading, errors from the server in English")

        errors = alex_errors + anna_errors
        relevant = [e for e in errors if "Failed to load resource" not in e]
        assert not relevant, relevant
        print(f"✓ No JavaScript errors ({len(errors) - len(relevant)} expected loading errors, e.g. search without internet)")
        await alex_ctx.close()
        await anna_ctx.close()
        await browser.close()
        print("\nAll browser tests passed.")


asyncio.run(main())
