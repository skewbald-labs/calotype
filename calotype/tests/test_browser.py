"""Tests that drive real Chromium against servers on 127.0.0.1.

The API is built with an exact exception for the test page's (ip, port), as
a deployment cannot do. Every other loopback port, name and address stays
blocked, and a second "canary" server records any request that reaches it.
"""

from __future__ import annotations

import asyncio
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from calotype.app import create_app
from calotype.storage import current_month
from calotype.capture import Renderer
from calotype.ssrf import AddressPolicy

from .conftest import Blackhole, LocalServer, fake_resolver, hang


@pytest.fixture
def store(sqlite_store):
    """Browser tests check rendering and SSRF, not storage: SQLite only."""
    return sqlite_store


def html(body: str):
    return lambda _s: (200, {"Content-Type": "text/html; charset=utf-8"}, body.encode())


def late_data(_s):
    """The content /late-fetch asks for, answered after 1.5 s."""
    import time

    time.sleep(1.5)
    return 200, {"Content-Type": "text/html; charset=utf-8"}, b"<div style='height:2000px;background:#00f'><h1>Content</h1></div>"


@pytest.fixture
def canary():
    with LocalServer() as s:
        yield s


@pytest.fixture
def site(canary):
    c = canary.port
    routes = {
        "/": html(
            "<!doctype html><html><head><style>html,body{margin:0;background:#ff0000}"
            "@media (prefers-color-scheme: dark){html,body{background:#0000ff}}</style></head>"
            "<body><h1>Calotype test page</h1></body></html>"
        ),
        # The flat test pages carry a small label at their top left, so they are not blank images
        # (which would get the extra wait for a page that has not drawn): pixels are checked elsewhere.
        "/tall": html("<!doctype html><body style='margin:0'><div style='height:30000px;background:#0f0'>tall</div></body>"),
        # Sections that stay invisible until they scroll into view, as many marketing pages do.
        "/reveal": html(
            "<!doctype html><style>body{margin:0;background:#fff}"
            ".s{height:900px;opacity:0;transition:opacity 2s;background:#00f}.s.in{opacity:1}</style>"
            "<body><div style='height:900px'>reveal</div><div class='s'></div><div class='s'></div><div class='s'></div>"
            "<script>const o=new IntersectionObserver(es=>es.forEach(e=>{if(e.isIntersecting)e.target.classList.add('in')}),"
            "{threshold:0.1});document.querySelectorAll('.s').forEach(e=>o.observe(e));</script></body>"
        ),
        # 4,000 px in five 800 px bands, each its own colour, and a band at 800-1600 that is
        # transparent until it scrolls into view (as /reveal), over a white page.
        "/bands": html(
            "<!doctype html><style>body{margin:0;background:#fff}div{height:800px}"
            ".r{opacity:0;transition:opacity 2s}.r.in{opacity:1}</style><body>"
            "<div style='background:#f00'>1</div><div class='r' style='background:#00f'>2</div>"
            "<div style='background:#0f0'>3</div><div style='background:#ff0'>4</div><div style='background:#0ff'>5</div>"
            "<script>const o=new IntersectionObserver(es=>es.forEach(e=>{if(e.isIntersecting)e.target.classList.add('in')}),"
            "{threshold:0.1});document.querySelectorAll('.r').forEach(e=>o.observe(e));</script></body>"
        ),
        "/short": html("<!doctype html><body style='margin:0;background:#f0f'><div style='height:300px'>short</div></body>"),
        # A page that grows every time it is scrolled: the scroll pass must not run on.
        "/endless": html(
            "<!doctype html><body style='margin:0;background:#fff'><div style='height:1200px'>endless</div>"
            "<script>addEventListener('scroll',()=>{const d=document.createElement('div');"
            "d.style.height='1500px';document.body.appendChild(d)});</script></body>"
        ),
        # A page that tries to reach loopback every way a page can.
        "/ssrf": html(
            f"""<!doctype html><body style="background:#fff"><p>ssrf</p>
            <img src="http://127.0.0.1:{c}/img">
            <img src="http://localhost:{c}/img-localhost">
            <img src="http://[::1]:{c}/img-v6">
            <img src="http://2130706433:{c}/img-decimal">
            <img src="http://rebind.example:{c}/img-rebind">
            <iframe src="http://127.0.0.1:{c}/iframe"></iframe>
            <link rel="stylesheet" href="http://127.0.0.1:{c}/css">
            <script>
              fetch("http://127.0.0.1:{c}/fetch").catch(() => {{}});
              fetch("http://rebind.example:{c}/fetch-rebind").catch(() => {{}});
              try {{ new WebSocket("ws://127.0.0.1:{c}/ws"); }} catch (e) {{}}
              navigator.sendBeacon && navigator.sendBeacon("http://127.0.0.1:{c}/beacon", "x");
            </script></body>"""
        ),
        "/redirect": lambda _s: (302, {"Location": f"http://127.0.0.1:{c}/redirected"}, b""),
        "/redirect-meta": html(f"<meta http-equiv='refresh' content='0;url=http://127.0.0.1:{c}/meta'>"),
        "/redirect-file": lambda _s: (302, {"Location": "file:///etc/passwd"}, b""),
        # A red page whose load event never comes: one image on it never arrives.
        "/stuck": html(
            "<!doctype html><style>html,body{margin:0;background:#f00}</style>"
            "<body><h1>Most of the page</h1><img src='/never.png'></body>"
        ),
        # The same, waiting on a script in the head: the page stays blank until DOMContentLoaded.
        "/stuck-head": html("<!doctype html><head><script src='/never.js'></script></head><body></body>"),
        # Pages that draw nothing at load. /late-reveal has all its content in the DOM but keeps it
        # under a white cover until 1.5 s after load, as some client-rendered pages do; /late-fetch is
        # an empty shell that fetches its content after load (the server takes 1.5 s to answer);
        # /never-draws stays white.
        "/late-reveal": html(
            "<!doctype html><style>body{margin:0;background:#fff}#c{position:fixed;inset:0;background:#fff;"
            "pointer-events:none}</style><body><div style='height:2000px;background:#00f'><h1>Content</h1></div>"
            "<div id='c'></div><script>addEventListener('load',()=>setTimeout(()=>"
            "document.getElementById('c').remove(),1500))</script></body>"
        ),
        "/late-fetch": html(
            "<!doctype html><body style='margin:0;background:#fff'><div id='app'></div><script>"
            "addEventListener('load',()=>fetch('/late-data').then(r=>r.text()).then(t=>{"
            "document.getElementById('app').innerHTML=t}))</script></body>"
        ),
        "/late-data": late_data,
        "/late-mount": html(
            "<!doctype html><body style='margin:0;background:#fff'><div id='app'></div><script>"
            "addEventListener('load',()=>setTimeout(()=>{"
            "document.getElementById('app').innerHTML="
            "'<div style=\"height:300px;background:#00f\"><h1>Top</h1></div>"
            "<div style=\"height:1700px;background:#0a0\"><h2>Below</h2></div>'},1500))</script></body>"
        ),
        "/never-draws": html(
            "<!doctype html><body style='margin:0;background:#fff'><div id='app'></div>"
            "<script>window.app = 'waiting for a sign-in that never comes'</script></body>"
        ),
        "/never.png": hang,
        "/never.js": hang,
        "/never": hang,
        # 3 MB of HTML: the main document itself crosses a 1 MB cap.
        "/big": html("<!doctype html><p>big</p><!--" + "x" * (3 * 1024 * 1024) + "-->"),
    }
    with LocalServer(routes) as s:
        yield s


async def resolver_with_rebind(host, port):
    return await fake_resolver(host, port)


@pytest.fixture
def make_client(settings, store, site):
    clients = []

    def _make(**renderer_kwargs):
        policy = AddressPolicy(resolver=resolver_with_rebind, exceptions=frozenset({("127.0.0.1", site.port)}))
        renderer = Renderer(policy, **renderer_kwargs)
        app = create_app(settings, policy=policy, storage=store, renderer=renderer)
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


def auth(key):
    return {"Authorization": f"Bearer {key}"}


def test_end_to_end_screenshot(make_client, site, free_key):
    client = make_client()
    r = client.get("/v1/screenshot", params={"url": site.url("/"), "width": 400, "height": 300}, headers=auth(free_key))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-calotype-target-status"] == "200"
    img = Image.open(io.BytesIO(r.content))
    assert img.size == (400, 300)
    assert img.convert("RGB").getpixel((200, 250)) == (255, 0, 0)

    # Same page: dark mode, JPEG, 2x scale.
    r = client.post(
        "/v1/screenshot",
        json={"url": site.url("/"), "width": 200, "height": 150, "dark_mode": True, "format": "jpeg",
              "device_scale_factor": 2},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/jpeg"
    img = Image.open(io.BytesIO(r.content)).convert("RGB")
    assert img.size == (400, 300)
    rr, gg, bb = img.getpixel((200, 280))
    assert bb > 200 and rr < 50

    # Full page of a 30,000px page is capped at 20,000px (PNG) and at WebP's 16,383px limit.
    r = client.get(
        "/v1/screenshot",
        params={"url": site.url("/tall"), "width": 320, "height": 200, "full_page": "true"},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    img = Image.open(io.BytesIO(r.content))
    assert img.size == (320, 20000)
    assert img.convert("RGB").getpixel((100, 19990)) == (0, 255, 0)
    assert r.headers["x-calotype-page-height"] == "30000"
    # A default capture is the first screen; the header says how tall the whole page is.
    first = client.get(
        "/v1/screenshot", params={"url": site.url("/tall"), "width": 320, "height": 200}, headers=auth(free_key)
    )
    assert first.status_code == 200 and Image.open(io.BytesIO(first.content)).size == (320, 200)
    assert first.headers["x-calotype-page-height"] == "30000"
    r = client.get(
        "/v1/screenshot",
        params={"url": site.url("/tall"), "width": 320, "height": 200, "full_page": "true", "format": "webp"},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/webp"
    assert Image.open(io.BytesIO(r.content)).size == (320, 16383)


def test_page_requests_to_loopback_are_blocked(make_client, site, canary, free_key):
    client = make_client()
    r = client.get(
        "/v1/screenshot",
        params={"url": site.url("/ssrf"), "wait_until": "networkidle", "delay_ms": 300},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    assert canary.hits == [], f"page reached the canary: {canary.hits}"


@pytest.mark.parametrize("path", ["/redirect", "/redirect-meta"])
def test_redirect_to_loopback_is_blocked(make_client, site, canary, free_key, path):
    client = make_client()
    r = client.get("/v1/screenshot", params={"url": site.url(path), "delay_ms": 300}, headers=auth(free_key))
    assert canary.hits == []
    if path == "/redirect":
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "blocked_target"


def test_redirect_to_file_is_blocked(make_client, site, free_key):
    client = make_client()
    r = client.get("/v1/screenshot", params={"url": site.url("/redirect-file")}, headers=auth(free_key))
    assert r.status_code == 422, r.text


def test_initial_loopback_url_refused(make_client, canary, free_key):
    client = make_client()
    r = client.get("/v1/screenshot", params={"url": canary.url("/")}, headers=auth(free_key))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "blocked_target"
    assert canary.hits == []


def test_page_byte_cap(make_client, site, free_key):
    """A page past the byte cap is cut off quickly, not left to time out."""
    client = make_client(max_page_bytes=1024 * 1024)
    r = client.get("/v1/screenshot", params={"url": site.url("/big")}, headers=auth(free_key))
    if r.status_code == 200:
        assert r.headers.get("x-calotype-truncated") == "1"
    else:
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "page_too_large"
    assert int(r.elapsed.total_seconds()) < 10


def test_control_ssrf_page_does_reach_canary_when_allowed(settings, store, site, canary, free_key):
    """Control for the test above: with the canary allowed, the same page reaches it.

    This shows the blocking test is not passing because the page never asked.
    The proxy, not the router, must be what stops rebind.example: the router
    lets that name through, and only the proxy resolves it to loopback.
    """
    policy = AddressPolicy(
        resolver=resolver_with_rebind,
        exceptions=frozenset({("127.0.0.1", site.port), ("127.0.0.1", canary.port)}),
    )
    app = create_app(settings, policy=policy, storage=store, renderer=Renderer(policy))
    with TestClient(app) as client:
        r = client.get(
            "/v1/screenshot",
            params={"url": site.url("/ssrf"), "wait_until": "networkidle", "delay_ms": 300},
            headers=auth(free_key),
        )
    assert r.status_code == 200, r.text
    paths = set(canary.hits)
    assert {"/img", "/fetch", "/iframe", "/img-rebind", "/fetch-rebind"} <= paths, paths


def test_end_to_end_try_returns_an_inline_jpeg_and_keeps_the_policy(make_client, site, canary):
    import base64
    import re

    client = make_client()
    r = client.post("/try", data={"url": site.url("/")})
    assert r.status_code == 200, r.text
    m = re.search(r'<img src="data:image/jpeg;base64,([A-Za-z0-9+/=]+)"', r.text)
    assert m
    img = Image.open(io.BytesIO(base64.b64decode(m.group(1))))
    assert img.format == "JPEG" and img.size == (1280, 800)
    rr, gg, bb = img.convert("RGB").getpixel((640, 700))
    assert rr > 200 and gg < 60 and bb < 60  # the test page's red, through JPEG

    # A page that tries every way to reach loopback reaches nothing, as with a key.
    r = client.post("/try", data={"url": site.url("/ssrf")})
    assert r.status_code == 200, r.text
    assert canary.hits == [], f"page reached the canary: {canary.hits}"
    # A redirect to loopback is refused in the browser, with the keyed call's error.
    r = client.post("/try", data={"url": site.url("/redirect")})
    assert r.status_code == 422 and "<img" not in r.text
    assert canary.hits == []


def test_a_full_page_capture_scrolls_through_first_so_revealed_sections_show(make_client, site, free_key):
    client = make_client()
    r = client.get(
        "/v1/screenshot",
        params={"url": site.url("/reveal"), "width": 320, "height": 200, "full_page": "true"},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    img = Image.open(io.BytesIO(r.content)).convert("RGB")
    assert img.size == (320, 3600)
    # Every revealed section is drawn, down to the last one; unscrolled they would be white.
    for y in (1000, 2300, 3500):
        assert img.getpixel((160, y)) == (0, 0, 255), y
    assert img.getpixel((160, 100)) == (255, 255, 255)  # and the capture starts at the top again

    # A page that grows on every scroll still finishes, inside the height cap.
    r = client.get(
        "/v1/screenshot",
        params={"url": site.url("/endless"), "width": 320, "height": 200, "full_page": "true", "format": "jpeg"},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    assert Image.open(io.BytesIO(r.content)).size[1] <= 20000
    assert int(r.headers["x-calotype-duration-ms"]) < 20000


def _pixels(r, *points):
    img = Image.open(io.BytesIO(r.content)).convert("RGB")
    return img.size, [img.getpixel(p) for p in points]


def test_scroll_y_captures_one_screen_further_down_with_its_revealed_section(make_client, site, free_key):
    client = make_client()
    shot = lambda **p: client.get(
        "/v1/screenshot", params={"url": site.url("/bands"), "width": 400, "height": 800, **p}, headers=auth(free_key)
    )
    # The first screen is the red band.
    r = shot()
    assert r.status_code == 200, r.text
    assert _pixels(r, (200, 400)) == ((400, 800), [(255, 0, 0)])
    assert r.headers["x-calotype-scroll-y"] == "0" and r.headers["x-calotype-page-height"] == "4000"

    # scroll_y=800 is the band at 800-1600: blue, and drawn, though it shows only once scrolled into view.
    r = shot(scroll_y=800)
    assert r.status_code == 200, r.text
    assert _pixels(r, (200, 5), (200, 400), (200, 795)) == ((400, 800), [(0, 0, 255)] * 3)
    assert r.headers["x-calotype-scroll-y"] == "800"

    # Between bands: the screen's top is exactly at scroll_y.
    r = shot(scroll_y=2000)
    assert _pixels(r, (200, 300), (200, 500)) == ((400, 800), [(0, 255, 0), (255, 255, 0)])

    # Past the end: the last full screen (4000 - 800), and the header says so.
    r = shot(scroll_y=15000, format="jpeg")
    assert r.status_code == 200, r.text
    assert r.headers["x-calotype-scroll-y"] == "3200"
    size, (px,) = _pixels(r, (200, 400))
    assert size == (400, 800) and px[0] < 40 and px[1] > 215 and px[2] > 215  # cyan, through JPEG

    # With full_page, refused before anything is captured or counted.
    r = shot(scroll_y=800, full_page="true")
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_parameters"
    assert "full_page" in r.json()["error"]["message"]
    assert client.get("/v1/usage", headers=auth(free_key)).json()["used"] == 4


def test_scroll_y_on_a_page_shorter_than_a_screen_captures_its_top(make_client, site, free_key):
    client = make_client()
    r = client.get(
        "/v1/screenshot", params={"url": site.url("/short"), "width": 400, "height": 600, "scroll_y": 800},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    assert r.headers["x-calotype-scroll-y"] == "0"
    assert _pixels(r, (200, 100)) == ((400, 600), [(255, 0, 255)])


def test_the_mcp_tool_text_follows_the_screens_of_a_real_page(make_client, site, free_key):
    client = make_client()

    from .test_remote_mcp import call, tool_result

    def text(**args):
        result = tool_result(call(client, free_key, {"url": site.url("/bands"), "width": 400, **args}))
        assert result["isError"] is False, result
        return result["content"][1]["text"]

    first = text()
    assert "This is screen 1 of about 5 (the top 800 px of a page about 4,000 px tall)." in first
    assert "call again with scroll_y=800;" in first
    middle = text(scroll_y=800)
    assert "This is screen 2 of about 5 (y = 800 to 1,600 of about 4,000 px)." in middle
    assert "call again with scroll_y=1600." in middle
    last = text(scroll_y=9000)
    assert "scroll_y=9000 is past the end of the page, so the last screen was captured instead." in last
    assert "This is screen 5 of about 5 (y = 3,200 to 4,000 of about 4,000 px): the bottom of the page." in last
    short = text(url=site.url("/short"))
    assert "This is screen" not in short and "scroll_y" not in short


# --- pages that do not finish, and hosts that cannot be reached -------------------------------
#
# These run with a 14 s capture limit instead of 30 s, so the budgets fall 16 s earlier: the load
# wait ends at 2 s (LOAD_RESERVE_S, 12 s, before the end) and the wait for a page to start
# arriving at 8 s (COMMIT_RESERVE_S, 6 s, before the end).


OVERLAY = "position:fixed;left:0;right:0;bottom:0;height:400px;background:#f00"
# Each page is white with a red banner over its lower half; only the pixels say whether it went.
BANNER_PAGES = {
    "listed": f"<div id='onetrust-consent-sdk'><div style='{OVERLAY}'>We value your privacy</div></div>",
    "unlisted": f"<div style='{OVERLAY}'>We use cookies to improve things.<button>Accept all</button></div>",
    "german": f"<div style='{OVERLAY}'>Wir verwenden Cookies.<button>Alle akzeptieren</button></div>",
    "in shadow": (
        "<div id='h'></div><script>const r=document.getElementById('h').attachShadow({mode:'open'});"
        f"r.innerHTML=\"<div style='{OVERLAY}'>This site uses cookies <button>Got it</button></div>\"</script>"
    ),
    "named, in the page's flow": (
        "<div class='site-cookie-banner' style='margin-top:380px;height:420px;background:#f00'>"
        "Cookies on this site <button>Reject additional cookies</button></div>"
    ),
    "late": (
        "<script>setTimeout(()=>{const d=document.createElement('div');"
        f"d.style.cssText='{OVERLAY}';d.innerHTML='Cookies? <button>OK</button>';document.body.append(d)}},900)</script>"
    ),
    "with a dimmed layer and a locked page": (
        "<style>body{overflow:hidden}</style><div style='position:fixed;inset:0;background:rgba(255,0,0,.6)'></div>"
        f"<div role='dialog' style='{OVERLAY}'>Your consent <a href='#'>Continue without accepting</a></div>"
    ),
}
KEPT_PAGES = {
    "a sign-up box": f"<div style='{OVERLAY}'>Join our newsletter <button>OK</button></div>",
    "a bakery's header": f"<header style='{OVERLAY}'>Fresh cookies daily <nav><a href='#'>Continue to order</a></nav></header>",
    "a sticky bar with no answer": f"<div style='{OVERLAY}'>Our cookie recipes <a href='#'>Recipes</a></div>",
}


def _shot(make_client, site, key, body: str, **extra):
    site.routes["/banner"] = html(
        f"<!doctype html><body style='margin:0;background:#fff'><p>page</p>{body}<div style='height:2000px'></div></body>")
    r = make_client().post("/v1/screenshot", json={"url": site.url("/banner"), **extra}, headers=auth(key))
    assert r.status_code == 200, r.text
    return r


def _red(r) -> bool:
    red, green, _ = Image.open(io.BytesIO(r.content)).convert("RGB").getpixel((900, 700))
    return red > 200 and green < 200


@pytest.mark.parametrize("name", BANNER_PAGES)
def test_a_cookie_banner_is_hidden_only_when_asked(make_client, site, free_key, name):
    r = _shot(make_client, site, free_key, BANNER_PAGES[name], hide_cookie_banners=True)
    assert not _red(r) and int(r.headers["X-Calotype-Banners-Hidden"]) >= 1
    # The late one may not be there yet in a plain capture, which waits for load only.
    plain = _shot(make_client, site, free_key, BANNER_PAGES[name], delay_ms=1200 if name == "late" else 0)
    assert _red(plain) and "X-Calotype-Banners-Hidden" not in plain.headers


@pytest.mark.parametrize("name", KEPT_PAGES)
def test_what_is_not_a_cookie_banner_stays(make_client, site, free_key, name):
    r = _shot(make_client, site, free_key, KEPT_PAGES[name], hide_cookie_banners=True)
    assert _red(r) and r.headers["X-Calotype-Banners-Hidden"] == "0"


def test_a_page_locked_behind_its_banner_is_captured_whole(make_client, site, free_key):
    body = BANNER_PAGES["with a dimmed layer and a locked page"]
    r = _shot(make_client, site, free_key, body, hide_cookie_banners=True, full_page=True)
    image = Image.open(io.BytesIO(r.content)).convert("RGB")
    assert image.height > 1900 and image.getpixel((900, 1500)) == (255, 255, 255)


def _never_retrieved(caplog) -> list[str]:
    import gc

    gc.collect()
    return [r.getMessage() for r in caplog.records if "never retrieved" in r.getMessage()]


def test_a_page_whose_load_never_comes_is_captured_as_it_stands(make_client, site, free_key, store, caplog):
    client = make_client(capture_timeout_s=14)
    r = client.get("/v1/screenshot", params={"url": site.url("/stuck"), "width": 400, "height": 300}, headers=auth(free_key))
    assert r.status_code == 200, r.text
    assert r.headers["x-calotype-load"] == "incomplete"
    assert r.elapsed.total_seconds() < 7
    assert _pixels(r, (200, 250)) == ((400, 300), [(255, 0, 0)])  # what had arrived is there
    # It is an image, so it counts like any other.
    assert store.get_usage(store.get_key(free_key).id, current_month()) == 1
    assert _never_retrieved(caplog) == []


def test_networkidle_and_full_page_that_never_come_are_captured_too(make_client, site, free_key):
    client = make_client(capture_timeout_s=14)
    for extra in ({"wait_until": "networkidle"}, {"full_page": "true"}):
        r = client.get("/v1/screenshot", params={"url": site.url("/stuck"), **extra}, headers=auth(free_key))
        assert r.status_code == 200, (extra, r.text)
        assert r.headers["x-calotype-load"] == "incomplete", extra


@pytest.mark.parametrize("extra", [{"full_page": "true"}, {"scroll_y": "300"}])
def test_a_scroll_pass_the_page_never_finishes_is_cut_off_before_the_screenshot(
    make_client, site, free_key, caplog, monkeypatch, extra
):
    # On a page whose main thread is busy, the scroll script runs its steps late and overruns its
    # own budget. Here it never returns at all: it is cut off at the screenshot's reserve, and the
    # capture comes back instead of a 504 at the limit.
    from calotype import capture

    monkeypatch.setattr(capture, "_SCROLL_THROUGH_JS", "async () => new Promise(() => {})")
    monkeypatch.setattr(capture, "_SCROLL_TO_JS", "async () => new Promise(() => {})")
    client = make_client(capture_timeout_s=14)
    r = client.get(
        "/v1/screenshot",
        params={"url": site.url("/stuck"), "width": 400, "height": 300, **extra},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    assert r.headers["x-calotype-load"] == "incomplete"
    assert r.elapsed.total_seconds() < 11  # the reserve starts at 8 s of 14
    assert _never_retrieved(caplog) == []


def test_a_capture_cut_off_by_the_limit_logs_the_step_it_was_on(make_client, site, free_key, capsys):
    import json

    def timeouts():
        out = capsys.readouterr()
        lines = [json.loads(x) for x in (out.out + out.err).splitlines() if x.startswith("{")]
        return [x for x in lines if x.get("message") == "capture timeout"]

    client = make_client(capture_timeout_s=14)
    r = client.get(
        "/v1/screenshot",
        params={"url": site.url("/stuck"), "width": 400, "height": 300, "delay_ms": 10000},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text  # the delay never takes the screenshot's reserve
    assert timeouts() == []

    from calotype import capture

    async def stuck_screenshot(self, page, params, page_height=None):
        await asyncio.sleep(60)

    original = capture.Renderer._screenshot
    capture.Renderer._screenshot = stuck_screenshot
    try:
        r = client.get("/v1/screenshot", params={"url": site.url("/"), "width": 400}, headers=auth(free_key))
    finally:
        capture.Renderer._screenshot = original
    assert r.status_code == 504, r.text
    [line] = timeouts()
    assert line["step"] == "screenshot"
    assert line["incomplete"] is False
    assert line["step_ms"] > 10_000
    assert "target" not in line and "url" not in line  # the request line already has the host


def test_a_page_that_loads_has_no_load_header(make_client, site, free_key):
    client = make_client(capture_timeout_s=14)
    for wait_until in ("load", "networkidle", "domcontentloaded", "commit"):
        r = client.get("/v1/screenshot", params={"url": site.url("/"), "wait_until": wait_until}, headers=auth(free_key))
        assert r.status_code == 200, r.text
        assert "x-calotype-load" not in r.headers, wait_until


def test_the_mcp_tool_says_when_the_page_had_not_finished_loading(make_client, site, free_key):
    from .test_remote_mcp import call, tool_result

    client = make_client(capture_timeout_s=14)
    result = tool_result(call(client, free_key, {"url": site.url("/stuck"), "width": 400}))
    assert result["isError"] is False, result
    assert "The page had not finished loading when it was captured, so parts may be missing" in result["content"][1]["text"]
    result = tool_result(call(client, free_key, {"url": site.url("/"), "width": 400}))
    assert "finished loading" not in result["content"][1]["text"]


def test_a_page_that_never_starts_to_arrive_is_a_504_before_the_limit(make_client, site, free_key, store, caplog):
    client = make_client(capture_timeout_s=14)
    r = client.get("/v1/screenshot", params={"url": site.url("/never")}, headers=auth(free_key))
    assert r.status_code == 504, r.text
    assert r.json()["error"]["code"] == "timeout"
    assert "did not start sending the page within 8 seconds" in r.json()["error"]["message"]
    assert 7 < r.elapsed.total_seconds() < 12
    assert store.get_usage(store.get_key(free_key).id, current_month()) == 0
    assert _never_retrieved(caplog) == []


def test_a_blank_page_that_never_reaches_domcontentloaded_is_a_504_not_a_blank_image(make_client, site, free_key, store):
    client = make_client(capture_timeout_s=14)
    r = client.get("/v1/screenshot", params={"url": site.url("/stuck-head")}, headers=auth(free_key))
    assert r.status_code == 504, r.text
    assert "did not show anything" in r.json()["error"]["message"]
    assert store.get_usage(store.get_key(free_key).id, current_month()) == 0


# --- pages that draw nothing at first ------------------------------------------------------------


@pytest.mark.parametrize("path", ["/late-reveal", "/late-fetch"])
def test_a_page_that_draws_after_load_gets_a_short_wait_and_is_captured_drawn(make_client, site, free_key, path):
    from calotype.capture import BLANK_WAIT_S

    client = make_client()
    r = client.get("/v1/screenshot", params={"url": site.url(path), "width": 400, "height": 300}, headers=auth(free_key))
    assert r.status_code == 200, r.text
    assert "x-calotype-blank" not in r.headers
    assert _pixels(r, (200, 200)) == ((400, 300), [(0, 0, 255)])  # drawn, not the white it showed at load
    # It waited for the page to draw (1.5 s after load), and not the whole of the extra wait.
    assert 1.5 < int(r.headers["x-calotype-duration-ms"]) / 1000 < 1.5 + BLANK_WAIT_S


def test_scroll_y_is_reapplied_when_a_late_mounting_page_draws(make_client, site, free_key):
    client = make_client()
    r = client.get(
        "/v1/screenshot",
        params={"url": site.url("/late-mount"), "width": 400, "height": 300, "scroll_y": 300},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    assert "x-calotype-blank" not in r.headers
    assert int(r.headers["x-calotype-page-height"]) >= 2000
    assert int(r.headers["x-calotype-scroll-y"]) == 300
    assert _pixels(r, (200, 200)) == ((400, 300), [(0, 170, 0)])


def test_a_page_that_never_draws_is_returned_blank_and_says_so(make_client, site, free_key, store):
    from calotype.capture import BLANK_WAIT_S

    from .test_remote_mcp import call, tool_result

    client = make_client(capture_timeout_s=14)
    for params in ({}, {"format": "jpeg"}, {"format": "webp"}, {"full_page": "true"}, {"scroll_y": 500}):
        r = client.get(
            "/v1/screenshot", params={"url": site.url("/never-draws"), "width": 400, "height": 300, **params},
            headers=auth(free_key),
        )
        assert r.status_code == 200, (params, r.text)
        assert r.headers["x-calotype-blank"] == "1", params
        size, (px,) = _pixels(r, (200, 150))
        assert size == (400, 300) and min(px) > 250, params  # the image, white, is returned
        # It got the extra wait, and no more: well inside the capture's limit.
        assert BLANK_WAIT_S - 0.5 < int(r.headers["x-calotype-duration-ms"]) / 1000 < BLANK_WAIT_S + 3, params
    # A blank page can be the real page: it counts like any other screenshot.
    assert store.get_usage(store.get_key(free_key).id, current_month()) == 5

    result = tool_result(call(client, free_key, {"url": site.url("/never-draws"), "width": 400}))
    assert result["isError"] is False, result
    assert "The page looked blank (one flat colour) when it was captured" in result["content"][1]["text"]
    result = tool_result(call(client, free_key, {"url": site.url("/"), "width": 400}))
    assert "blank" not in result["content"][1]["text"]


def test_a_commit_capture_of_a_blank_page_says_so_without_waiting(make_client, site, free_key):
    client = make_client()
    r = client.get(
        "/v1/screenshot", params={"url": site.url("/never-draws"), "width": 400, "height": 300, "wait_until": "commit"},
        headers=auth(free_key),
    )
    assert r.status_code == 200, r.text
    assert r.headers["x-calotype-blank"] == "1"
    assert int(r.headers["x-calotype-duration-ms"]) < 2000


def test_a_page_that_is_drawn_gets_no_extra_wait(make_client, site, free_key):
    client = make_client()
    for params in ({}, {"format": "jpeg"}, {"full_page": "true"}, {"device_scale_factor": 2}):
        r = client.get(
            "/v1/screenshot", params={"url": site.url("/"), "width": 400, "height": 300, **params}, headers=auth(free_key)
        )
        assert r.status_code == 200, r.text
        assert "x-calotype-blank" not in r.headers, params
        assert int(r.headers["x-calotype-duration-ms"]) < 1000, params


def test_the_blank_check_reads_pixels_and_skips_images_too_varied_to_be_flat():
    from calotype.capture import _is_blank

    def encoded(im, fmt, **kw):
        out = io.BytesIO()
        im.save(out, format=fmt, **kw)
        return out.getvalue()

    flat = Image.new("RGB", (1280, 800), (18, 52, 86))
    assert _is_blank(encoded(flat, "PNG")) and _is_blank(encoded(flat, "JPEG", quality=90))
    dot = flat.copy()
    dot.putpixel((640, 400), (0, 0, 0))  # one pixel is enough to be drawn
    assert not _is_blank(encoded(dot, "PNG"))
    noisy = Image.effect_noise((1280, 800), 50).convert("RGB")  # far over the size a flat image can be
    assert not _is_blank(encoded(noisy, "PNG"))
    assert not _is_blank(b"not an image")


@pytest.fixture
def blackhole():
    with Blackhole() as b:
        yield b


@pytest.fixture
def unreachable_client(settings, store, site, blackhole, monkeypatch):
    """A client whose policy lets ``unreachable.example`` through to two addresses that never connect.

    One refuses (127.0.0.2, where nothing listens) and one drops the connection attempt (the
    blackhole on 127.0.0.1), the two ways a site that turns cloud servers away behaves.
    """
    from calotype import egress

    monkeypatch.setattr(egress, "CONNECT_TIMEOUT_S", 2.0)

    async def resolver(host, port):
        import ipaddress

        if host == "unreachable.example":
            return [ipaddress.ip_address("127.0.0.2"), ipaddress.ip_address("127.0.0.1")]
        return await fake_resolver(host, port)

    exceptions = {("127.0.0.1", site.port), ("127.0.0.1", blackhole.port), ("127.0.0.2", blackhole.port)}
    policy = AddressPolicy(resolver=resolver, exceptions=frozenset(exceptions))
    app = create_app(settings, policy=policy, storage=store, renderer=Renderer(policy))
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_host_that_accepts_no_connection_fails_fast_and_says_so(unreachable_client, blackhole, free_key, store, scheme):
    from calotype.capture import UNREACHABLE_MESSAGE

    url = f"{scheme}://unreachable.example:{blackhole.port}/"
    r = unreachable_client.get("/v1/screenshot", params={"url": url}, headers=auth(free_key))
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert (err["code"], err["message"]) == ("target_unreachable", UNREACHABLE_MESSAGE)
    # One connect timeout (2 s here), not one per address, and Chromium does not try the tunnel again.
    assert r.elapsed.total_seconds() < 4.5
    assert store.get_usage(store.get_key(free_key).id, current_month()) == 0


def test_a_subresource_host_that_accepts_no_connection_does_not_fail_the_capture(
    unreachable_client, site, blackhole, free_key
):
    site.routes["/with-dead-image"] = html(
        f"<!doctype html><body style='margin:0;background:#00f'><img src='http://unreachable.example:{blackhole.port}/a.png'>"
        f"<script src='https://unreachable.example:{blackhole.port}/a.js'></script></body>"
    )
    r = unreachable_client.get("/v1/screenshot", params={"url": site.url("/with-dead-image")}, headers=auth(free_key))
    assert r.status_code == 200, r.text
    assert "x-calotype-load" not in r.headers
