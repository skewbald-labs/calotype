#!/usr/bin/env python3
"""Same-size homepage thumbnails for a list of sites, through the Calotype API.

    export CALOTYPE_KEY=cal_...
    python3 scripts/thumbnails.py sites.csv out/ --size 640x400 --format webp

Needs Python 3.10 or newer and Pillow. The input has one site a line: an address, then optionally
a comma and the name its file should have. A header line is skipped. The output directory gets the
images and results.csv: each address, its file, where it redirected, its status and a note. Run it again to go on where it
stopped: a site that already has a file is left alone. Only captures that return an image count
towards the key's quota.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RETRY = {429, 500, 502, 503, 504}
FIELDS = ("address", "file", "result", "final_address", "site_status", "banners_hidden", "note")


def read_sites(text: str) -> list[tuple[str, str]]:
    """``(address, name)`` for each line that holds a site. Repeats of an address are dropped."""
    sites: list[tuple[str, str]] = []
    seen: set[str] = set()
    names: set[str] = set()
    for row in csv.reader(io.StringIO(text.lstrip("\ufeff"))):
        cell = row[0].strip() if row else ""
        if "." not in cell or " " in cell:  # blank, a header or a comment
            continue
        address = cell if re.match(r"https?://", cell, re.IGNORECASE) else "https://" + cell
        if address in seen:
            continue
        seen.add(address)
        given = row[1].strip() if len(row) > 1 else ""
        base = safe_name(given or re.sub(r"^https?://(www\.)?", "", address, flags=re.IGNORECASE))
        name, n = base, 2
        while name in names:
            name, n = f"{base}-{n}", n + 1
        names.add(name)
        sites.append((address, name))
    return sites


def safe_name(text: str) -> str:
    """A file name with no path in it: letters, digits, dot, dash and underscore."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")[:100] or "site"


def fit(image: bytes, size: tuple[int, int], fmt: str) -> bytes:
    """``image`` scaled to exactly ``size``. The capture has the same shape, so nothing is cropped."""
    from PIL import Image

    with Image.open(io.BytesIO(image)) as im:
        out = io.BytesIO()
        small = im.convert("RGB").resize(size, Image.LANCZOS)
        small.save(out, format=fmt.upper(), **({} if fmt == "png" else {"quality": 82}))
        return out.getvalue()


def capture(base: str, key: str, address: str, viewport: tuple[int, int], dark: bool) -> tuple[bytes, dict[str, str]]:
    body = {"url": address, "width": viewport[0], "height": viewport[1], "format": "png",
            "hide_cookie_banners": True, "block_ads": True, "dark_mode": dark}
    request = urllib.request.Request(
        base + "/v1/screenshot", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "User-Agent": "calotype-thumbnails"},
    )
    with urllib.request.urlopen(request, timeout=90) as r:
        return r.read(), {k.lower(): v for k, v in r.headers.items()}


def one(base, key, site, out: Path, size, viewport, fmt, dark, pause=5.0) -> dict[str, str]:
    address, name = site
    file = out / f"{name}.{'jpg' if fmt == 'jpeg' else fmt}"
    row = dict.fromkeys(FIELDS, "") | {"address": address}
    if file.exists():
        return row | {"file": file.name, "result": "ok", "note": "already there"}
    for attempt in (1, 2):
        try:
            image, headers = capture(base, key, address, viewport, dark)
        except urllib.error.HTTPError as e:
            try:
                error = json.load(e)["error"]
            except (ValueError, KeyError, TypeError):
                error = {}
            row |= {"result": "failed", "note": f"{error.get('code', e.code)}: {error.get('message', '')}".strip()}
            if error.get("code") == "quota_exceeded" or attempt == 2 or not (e.code in RETRY or e.code == 422):
                return row
        except (urllib.error.URLError, OSError) as e:
            row |= {"result": "failed", "note": f"network: {type(e).__name__}"}
        else:
            status = headers.get("x-calotype-target-status", "")
            notes = []
            if status and not status.startswith(("2", "3")):
                notes.append(f"the site answered {status}: look at this one")
            if headers.get("x-calotype-blank"):
                notes.append("the page came out blank")
            if headers.get("x-calotype-load"):
                notes.append("the page had not finished loading")
            file.write_bytes(fit(image, size, fmt))
            return row | {"file": file.name, "result": "check" if notes else "ok", "site_status": status,
                          "final_address": headers.get("x-calotype-final-url", ""),
                          "banners_hidden": headers.get("x-calotype-banners-hidden", ""), "note": "; ".join(notes)}
        time.sleep(pause)
    return row


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("sites", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--size", default="640x400", help="width x height of every thumbnail (default 640x400)")
    p.add_argument("--format", choices=("webp", "jpeg", "png"), default="webp")
    p.add_argument("--dark", action="store_true", help="ask each site for its dark colours")
    p.add_argument("--limit", type=int, help="only the first N sites")
    p.add_argument("--workers", type=int, default=3, help="captures at once (default 3)")
    p.add_argument("--api", default=os.environ.get("CALOTYPE_API_URL", "https://calotype.dev"))
    a = p.parse_args(argv)
    key = os.environ.get("CALOTYPE_KEY", "").strip()
    if not key:
        p.error("set CALOTYPE_KEY to a Calotype key (free: curl -X POST https://calotype.dev/v1/keys)")
    m = re.fullmatch(r"(\d{2,4})x(\d{2,4})", a.size)
    if not m:
        p.error("--size looks like 640x400")
    size = (int(m[1]), int(m[2]))
    # Capture at a desktop width in the thumbnail's own shape, so the scaled image is not stretched.
    viewport = (1280, round(1280 * size[1] / size[0]))
    if not 100 <= viewport[1] <= 2160:
        p.error("that shape is too tall or too flat to capture")
    sites = read_sites(a.sites.read_text(encoding="utf-8"))[: a.limit]
    a.out.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max(1, min(a.workers, 4))) as pool:
        rows = list(pool.map(lambda s: one(a.api.rstrip("/"), key, s, a.out, size, viewport, a.format, a.dark), sites))
    with open(a.out / "results.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(rows)
    count = {r: sum(1 for x in rows if x["result"] == r) for r in ("ok", "check", "failed")}
    print(f"{len(rows)} sites: {count['ok']} ok, {count['check']} to look at, {count['failed']} failed. {a.out / 'results.csv'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
