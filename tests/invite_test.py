"""QR code for joining: the encoder produces valid codes, the address in it is the one others can use.

Run: python tests/invite_test.py (from the project folder, with the dependencies installed).
If zxing-cpp and numpy are installed, the codes are also decoded (pip install zxing-cpp numpy).
"""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from music_streamer import qr, web  # noqa: E402
from music_streamer.config import Config  # noqa: E402


def finder_at(modules, x0, y0):
    """7×7 finder pattern: dark ring, light ring, dark 3×3 centre."""
    for dy in range(7):
        for dx in range(7):
            ring = max(abs(dx - 3), abs(dy - 3))
            if modules[y0 + dy][x0 + dx] != (ring != 2):
                return False
    return True


def test_matrix():
    for text, size in (("http://192.168.1.10:8088/", 25), ("A", 21), ("x" * 100, 41)):
        modules = qr.matrix(text)
        assert len(modules) == size and all(len(row) == size for row in modules), (text, len(modules))
        assert finder_at(modules, 0, 0) and finder_at(modules, size - 7, 0) and finder_at(modules, 0, size - 7)
        assert modules[size - 8][8], "the dark module is missing"
        assert all(modules[6][x] == (x % 2 == 0) for x in range(8, size - 8)), "timing pattern"
    try:
        qr.matrix("x" * 3000)
    except qr.QRError:
        pass
    else:
        raise AssertionError("a text that is too long must be refused")
    print("✓ QR matrix: right size, finder and timing patterns; too long texts are refused")


def test_svg():
    svg = qr.svg("http://192.168.1.10:8088/")
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg") and root.get("viewBox") == "0 0 33 33"   # 25 modules + 2 × 4 quiet zone
    assert "script" not in svg.lower()
    print("✓ SVG: valid XML with a quiet zone, no scripts")


def test_decodes():
    try:
        import numpy
        import zxingcpp
    except ImportError:
        print("· zxing-cpp not installed – decoding skipped")
        return
    texts = ["http://192.168.1.10:8088/", "https://jukebox.example.org:8443/", "Grüße ✓", "y" * 500]
    for text in texts:
        modules = qr.matrix(text)
        size = len(modules) + 8
        image = numpy.full((size * 4, size * 4), 255, numpy.uint8)
        for y, row in enumerate(modules):
            for x, dark in enumerate(row):
                if dark:
                    image[(y + 4) * 4:(y + 5) * 4, (x + 4) * 4:(x + 5) * 4] = 0
        found = zxingcpp.read_barcodes(image)
        assert found and found[0].text == text, (text[:30], found)
    print(f"✓ zxing reads all {len(texts)} test codes back correctly")


def request(host, public_url=None, port=8088):
    cfg = Config(port=port, public_url=public_url)
    return SimpleNamespace(app={web.JUKEBOX: SimpleNamespace(cfg=cfg)}, headers={"Host": host} if host else {})


def test_join_url():
    ip = web.lan_ip()
    assert web.join_url(request("192.168.1.10:8088", "http://jukebox.lan:8088")) == "http://jukebox.lan:8088/"
    assert web.join_url(request("192.168.1.10:8088")) == "http://192.168.1.10:8088/"
    assert web.join_url(request("partyraum.fritz.box")) == "http://partyraum.fritz.box/"
    assert web.join_url(request("localhost:8088")) == f"http://{ip}:8088/"
    assert web.join_url(request("127.0.0.1:8088")) == f"http://{ip}:8088/"
    assert web.join_url(request("[::1]:8088")) == f"http://{ip}:8088/"
    assert web.join_url(request(None, port=80)) == f"http://{ip}/"
    print("✓ Invite address: PUBLIC_URL, else the address in use, for localhost the LAN address")


if __name__ == "__main__":
    test_matrix()
    test_svg()
    test_decodes()
    test_join_url()
    print("All invite tests passed.")
