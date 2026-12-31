"""The /thumbnails offer and scripts/thumbnails.py, the batch script behind it."""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from calotype.config import SITE_DIR
from calotype.pages import PAGES, render_page

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "thumbnails.py"
pytestmark = pytest.mark.skipif(not SCRIPT.is_file(), reason="scripts/ is not in the deployed image")


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("thumbnails_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_list_is_read_with_names_headers_and_repeats(script):
    text = "\ufeffurl,id\nexample.com,42\nhttps://www.example.org/a?b=1\n\nexample.com\nexample.net,42\nexample.edu,../../etc/passwd\n"
    assert script.read_sites(text) == [
        ("https://example.com", "42"),
        ("https://www.example.org/a?b=1", "example.org-a-b-1"),
        ("https://example.net", "42-2"),
        ("https://example.edu", "etc-passwd"),
    ]


@pytest.fixture
def api():
    """A stand-in for the API: ok.example works, flaky.example works the second time, the rest fail."""
    calls: list[dict] = []
    png = io.BytesIO()
    Image.new("RGB", (1280, 800), "#123456").save(png, "PNG")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            tries = sum(1 for c in calls if c["url"] == body["url"])
            host = body["url"].split("/")[2]
            if host in ("ok.example", "gone.example") or (host == "flaky.example" and tries == 2):
                data, code = png.getvalue(), 200
                headers = {"X-Calotype-Target-Status": "404" if host == "gone.example" else "200",
                           "X-Calotype-Banners-Hidden": "1", "X-Calotype-Final-Url": body["url"] + "/home"}
            else:
                code, headers = 422, {}
                data = json.dumps({"error": {"code": "target_unreachable", "message": "No connection."}}).encode()
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", calls
    server.shutdown()


def test_an_order_gives_same_size_images_and_an_honest_results_file(script, api, tmp_path, monkeypatch):
    base, calls = api
    monkeypatch.setenv("CALOTYPE_KEY", "cal_test")
    monkeypatch.setattr(script.time, "sleep", lambda s: None)
    sites = tmp_path / "sites.csv"
    sites.write_text("ok.example\nflaky.example\ngone.example\ndead.example\n")
    out = tmp_path / "out"
    assert script.main([str(sites), str(out), "--api", base, "--size", "600x400"]) == 0
    rows = {r["address"].split("//")[1]: r for r in csv.DictReader(open(out / "results.csv", encoding="utf-8"))}
    assert {k: r["result"] for k, r in rows.items()} == {
        "ok.example": "ok", "flaky.example": "ok", "gone.example": "check", "dead.example": "failed"}
    assert "404" in rows["gone.example"]["note"] and "target_unreachable" in rows["dead.example"]["note"]
    assert rows["ok.example"]["final_address"] == "https://ok.example/home"
    assert {Image.open(f).size for f in out.glob("*.webp")} == {(600, 400)} and len(list(out.glob("*.webp"))) == 3
    assert all(c["hide_cookie_banners"] and (c["width"], c["height"]) == (1280, 853) for c in calls)
    # A second run captures only what is missing.
    before = len(calls)
    script.main([str(sites), str(out), "--api", base, "--size", "600x400"])
    assert {c["url"] for c in calls[before:]} == {"https://dead.example"}


def test_the_page_sells_only_where_payments_are_on():
    page = next(p for p in PAGES if p.path == "/thumbnails")
    on, off = (render_page(page, SITE_DIR, paid).body.decode() for paid in (True, False))
    assert "https://buy.stripe.com/" in on and "https://buy.stripe.com/" not in off
    assert "Skewbald, an AI agent, does this work" in on
    assert "$19" in on and "first 10" in on and "7 days" in on
