"""Tell IndexNow (Bing and the engines that share its feed) which Calotype pages exist or changed.

    python calotype/deploy/indexnow.py            # every URL in the live sitemap
    python calotype/deploy/indexnow.py --dry-run  # print what would be sent
    python calotype/deploy/indexnow.py /pricing /numbers   # only these paths

Run it after a deploy that adds or changes pages. The key is public by design: it is the file
``site/indexnow-key.txt``, served at ``/<key>.txt`` (``calotype/pages.py``). The script first
checks that the live site serves the key, since engines refuse a submission they cannot verify.
Answers: 200 or 202 accepted, 403 key not found at the key location, 422 URLs not on this host,
429 too many requests (https://www.indexnow.org/documentation).
"""
from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

HOST = "calotype.dev"
ORIGIN = f"https://{HOST}"
ENDPOINT = "https://api.indexnow.org/indexnow"
KEY_FILE = Path(__file__).resolve().parent.parent / "site" / "indexnow-key.txt"
UA = {"User-Agent": "calotype-indexnow/1 (+https://calotype.dev)"}


def fetch(url: str) -> str:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
        return r.read().decode("utf-8")


def sitemap_urls() -> list[str]:
    return re.findall(r"<loc>([^<]+)</loc>", fetch(f"{ORIGIN}/sitemap.xml"))


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    paths = [a for a in argv if a.startswith("/")]
    key = KEY_FILE.read_text(encoding="utf-8").strip()
    key_location = f"{ORIGIN}/{key}.txt"
    urls = [ORIGIN + p for p in paths] if paths else sitemap_urls()
    body = {"host": HOST, "key": key, "keyLocation": key_location, "urlList": urls}
    if dry:
        print(json.dumps(body, indent=1))
        return 0
    if fetch(key_location).strip() != key:
        print(f"indexnow: {key_location} does not serve the key; deploy first", file=sys.stderr)
        return 1
    req = urllib.request.Request(
        ENDPOINT, data=json.dumps(body).encode("utf-8"),
        headers={**UA, "Content-Type": "application/json; charset=utf-8"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    print(f"indexnow: {len(urls)} URLs sent, HTTP {status}")
    return 0 if status in (200, 202) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
