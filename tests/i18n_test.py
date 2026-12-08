"""Languages: both translations are complete, every text the code uses exists, the language choice works.

Run: python tests/i18n_test.py (from the project folder, with the dependencies installed)
"""

import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from music_streamer import i18n  # noqa: E402
from music_streamer.config import Config  # noqa: E402
from music_streamer.i18n import Message, from_accept_language, pick_language, translate  # noqa: E402
from music_streamer.web import build_index  # noqa: E402

PACKAGE = ROOT / "app" / "music_streamer"
KEY_RE = re.compile(r"""["'`]((?:ui|msg|log|server)\.[a-z0-9_.]+)["'`]""")
PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


def used_keys() -> set[str]:
    keys = set()
    for path in [*PACKAGE.glob("*.py"), PACKAGE / "web" / "app.js", PACKAGE / "web" / "index.html"]:
        keys.update(KEY_RE.findall(path.read_text(encoding="utf-8")))
    return keys


def test_catalogs_match():
    de, en = i18n.CATALOGS["de"], i18n.CATALOGS["en"]
    assert set(de) == set(en), f"only German: {sorted(set(de) - set(en))}, only English: {sorted(set(en) - set(de))}"
    for key in de:
        assert de[key].strip() and en[key].strip(), f"empty text: {key}"
        assert set(PLACEHOLDER_RE.findall(de[key])) == set(PLACEHOLDER_RE.findall(en[key])), f"placeholders differ: {key}"
    print(f"✓ German and English have the same {len(de)} texts with the same placeholders")


def test_every_used_key_exists():
    catalog = i18n.CATALOGS["en"]
    used = used_keys()
    missing = sorted(key for key in used if key not in catalog)
    assert not missing, f"used in the code but not translated: {missing}"
    # variants that are picked automatically
    derived = {k for k in catalog if (k.endswith("_one") and k[:-4] in catalog) or
               (k.endswith("_untitled") and k[:-9] in catalog)}
    unused = sorted(set(catalog) - used - derived)
    assert not unused, f"translated but never used: {unused}"
    print(f"✓ All {len(used)} texts used in Python, JavaScript and HTML exist, none is unused")


def test_no_german_left_in_code():
    """German belongs into lang/de.json only (comments and the catalogs aside)."""
    word = re.compile(r"[äöüÄÖÜß]|\b(?:nicht|wird|Fehler|bitte|Bitte|Titel|Wunsch|Lautsprecher)\b")
    problems = []
    for path in [*PACKAGE.glob("*.py"), PACKAGE / "web" / "app.js", PACKAGE / "web" / "index.html"]:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0] if path.suffix == ".py" else line.split("//", 1)[0]
            if word.search(code) and not re.search(r'lang="de">Deutsch<', code):
                problems.append(f"{path.name}:{number}: {line.strip()[:80]}")
    assert not problems, "German text in the code:\n" + "\n".join(problems)
    print("✓ No German texts left in the code")


def test_translate():
    assert translate("de", "msg.queue_full", {"limit": 5}) == "Die Playlist ist voll (höchstens 5 Titel)."
    assert translate("en", "msg.queue_full", {"limit": 5}) == "The playlist is full (at most 5 tracks)."
    # singular variant
    assert translate("en", "ui.status.browser_playing", {"n": 1}).startswith("Playing in the browser for one person")
    assert "3 people" in translate("en", "ui.status.browser_playing", {"n": 3})
    # nested messages (e.g. the reason why a title was skipped), also as stored JSON
    reason = Message("msg.fetch.private")
    skipped = Message("msg.skipped", title="Song", reason=reason)
    assert skipped.text("de") == "„Song“ übersprungen: Das Video ist privat."
    assert translate("en", "msg.skipped", skipped.to_json()["params"]) == "Skipped “Song”: The video is private."
    # unknown key and missing parameter do not crash
    assert translate("en", "ui.does_not_exist") == "ui.does_not_exist"
    assert translate("en", "msg.queue_full") == "The playlist is full (at most {limit} tracks)."
    print("✓ Texts, singular forms and nested messages are translated, gaps do not crash")


def test_language_choice():
    assert from_accept_language("de-DE,de;q=0.9,en;q=0.8") == "de"
    assert from_accept_language("fr-FR,fr;q=0.9,en-US;q=0.8,de;q=0.7") == "en"
    assert from_accept_language("en;q=0.2, de;q=0.9") == "de"
    assert from_accept_language("fr, es") is None
    assert from_accept_language("") is None
    # own choice (cookie) before the setting before the browser language
    assert pick_language("en", "de-DE", "de") == "en"
    assert pick_language(None, "de-DE", "en") == "en"
    assert pick_language(None, "de-DE", "auto") == "de"
    assert pick_language("xx", "fr", "auto") == "en"
    assert i18n.resolve("de") == "de"
    print("✓ Language: own choice, then the setting LANGUAGE, then the browser language, otherwise English")


def test_pages():
    cfg = Config()
    for lang in i18n.LANGUAGES:
        page = build_index(cfg, lang).decode("utf-8")
        assert f'<html lang="{lang}"' in page
        assert "{{" not in page, "unreplaced placeholder"
        for key, content in re.findall(r'data-t="([\w.]+)"[^>]*>([^<]*)<', page):
            assert content == html.escape(i18n.CATALOGS[lang][key], quote=False), key
        for attribute, key in re.findall(r'data-t-([a-z-]+)="([\w.]+)"', page):
            value = re.search(rf'\s{attribute}="([^"]*)"[^>]*data-t-{attribute}="{re.escape(key)}"|'
                              rf'data-t-{attribute}="{re.escape(key)}"[^>]*\s{attribute}="([^"]*)"', page)
            assert value and (value.group(1) or value.group(2)), f"{attribute} of {key} not filled in"
    de = build_index(cfg, "de").decode("utf-8")
    en = build_index(cfg, "en").decode("utf-8")
    assert "Song wünschen" in de and "Request a song" in en
    assert 'placeholder="Link einfügen oder Song suchen"' in de and 'placeholder="Paste a link or search for a song"' in en
    assert '"log.' not in de, "log texts do not belong into the page"
    print("✓ The page is filled in completely in both languages (texts and attributes)")


if __name__ == "__main__":
    test_catalogs_match()
    test_every_used_key_exists()
    test_no_german_left_in_code()
    test_translate()
    test_language_choice()
    test_pages()
    print("All language tests passed.")
