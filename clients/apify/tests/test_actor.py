"""Run from the repository root: python -m pytest clients/apify/tests"""

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE.parents[1])]

from src.plan import DEVICES, FORMATS, MAX_URLS, THEMES, BadInput, make_plan  # noqa: E402

SCHEMA = json.loads((HERE / ".actor/input_schema.json").read_text())["properties"]


def test_one_address_gives_the_whole_set():
    shots = make_plan({"urls": ["example.com"]})
    assert [(s.device, s.theme) for s in shots] == [(d, t) for d in DEVICES for t in THEMES]
    assert len({s.key for s in shots}) == 6
    assert all(s.url == "https://example.com" and s.params.hide_cookie_banners for s in shots)
    assert [s.params.dark_mode for s in shots] == [False, True] * 3


def test_choices_are_kept():
    (s,) = make_plan(
        {"urls": ["http://a.example/x"], "devices": ["phone"], "themes": ["dark"], "format": "jpeg",
         "fullPage": True, "hideCookieBanners": False}
    )
    assert s.key == "001-a-example-phone-dark.jpg"
    assert (s.params.width, s.params.full_page, s.params.hide_cookie_banners) == (390, True, False)
    assert s.params.check_combinations() is None


def test_repeats_are_dropped_and_same_host_keys_differ():
    shots = make_plan({"urls": ["https://a.example/1", "https://a.example/2", "https://a.example/1"]})
    assert len(shots) == len({s.key for s in shots}) == 12


@pytest.mark.parametrize(
    "bad",
    [None, {}, {"urls": []}, {"urls": "https://a.example"}, {"urls": [""]}, {"urls": [3]},
     {"urls": ["ftp://a.example"]}, {"urls": ["file:///etc/passwd"]}, {"urls": ["https://[bad"]},
     {"urls": ["a.example"], "devices": []}, {"urls": ["a.example"], "devices": ["watch"]},
     {"urls": ["a.example"], "themes": ["sepia"]}, {"urls": ["a.example"], "format": "gif"},
     {"urls": ["a.example"], "fullPage": "false"},
     {"urls": [f"{i}.example" for i in range(MAX_URLS + 1)]}],
)
def test_bad_input_is_refused(bad):
    with pytest.raises(BadInput):
        make_plan(bad)


def test_schema_and_code_agree():
    assert SCHEMA["devices"]["items"]["enum"] == SCHEMA["devices"]["default"] == list(DEVICES)
    assert SCHEMA["themes"]["items"]["enum"] == SCHEMA["themes"]["default"] == list(THEMES)
    assert SCHEMA["format"]["enum"] == list(FORMATS)
    assert SCHEMA["urls"]["maxItems"] == MAX_URLS
    (first, *_) = make_plan({"urls": ["a.example"]})
    assert SCHEMA["fullPage"]["default"] == first.params.full_page
    assert SCHEMA["hideCookieBanners"]["default"] == first.params.hide_cookie_banners


def test_image_copies_every_engine_module_the_actor_imports():
    docker = (HERE / ".actor/Dockerfile").read_text()
    root, seen, todo = HERE.parents[1] / "calotype", set(), ["capture", "ssrf", "params"]
    import re
    while todo:
        m = todo.pop()
        if m in seen:
            continue
        seen.add(m)
        todo += re.findall(r"^from \.(\w+) import", (root / f"{m}.py").read_text(), re.M)
    assert all(f"calotype/{m}.py" in docker for m in seen)


def _page(bg, ink, words):
    import io
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (800, 600), bg)
    d = ImageDraw.Draw(im)
    for y in range(words):
        d.rectangle((40, 40 + y * 30, 500, 52 + y * 30), fill=ink)
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def test_a_dark_theme_is_told_from_a_page_that_moved():
    from src.look import same_look
    light = _page("#fff", "#222", 8)
    assert same_look(light, light)
    assert same_look(light, _page("#fff", "#222", 9))  # one more line had typed itself in
    assert not same_look(light, _page("#111", "#ddd", 8))
    assert not same_look(light, b"not an image")
