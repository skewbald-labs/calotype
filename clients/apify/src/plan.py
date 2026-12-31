"""Turn the Actor's input into a list of captures. No browser and no network here."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from calotype.params import ScreenshotParams

DEVICES = {
    "desktop": {"width": 1440, "height": 900, "device_scale_factor": 1},
    "tablet": {"width": 820, "height": 1180, "device_scale_factor": 1},
    "phone": {"width": 390, "height": 844, "device_scale_factor": 2},
}
THEMES = ("light", "dark")
FORMATS = ("png", "jpeg", "webp")
MAX_URLS = 500


class BadInput(ValueError):
    """The input cannot be used. The message is shown to the user."""


@dataclass(frozen=True)
class Shot:
    key: str
    url: str
    device: str
    theme: str
    params: ScreenshotParams


def _pick(raw: dict, name: str, allowed) -> list[str]:
    value = raw.get(name)
    if value is None:
        return list(allowed)
    if not isinstance(value, list) or not value:
        raise BadInput(f"{name} needs at least one of: {', '.join(allowed)}.")
    for v in value:
        if v not in allowed:
            raise BadInput(f"{name} can only hold: {', '.join(allowed)}.")
    return [a for a in allowed if a in value]


def _flag(raw: dict, name: str, default: bool) -> bool:
    value = raw.get(name)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise BadInput(f"{name} must be true or false.")
    return value


def clean_url(raw) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise BadInput("Every page must be an address, such as https://example.com.")
    url = raw.strip()
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
    if not host or parts.scheme.lower() not in ("http", "https") or len(url) > 2048:
        raise BadInput(f"Not a web address: {raw.strip()[:100]}")
    return url


def make_plan(raw: dict | None) -> list[Shot]:
    raw = raw or {}
    urls = raw.get("urls")
    if not isinstance(urls, list) or not urls:
        raise BadInput("Add at least one page address.")
    urls = list(dict.fromkeys(clean_url(u) for u in urls))
    if len(urls) > MAX_URLS:
        raise BadInput(f"Up to {MAX_URLS} pages in one run.")
    devices = _pick(raw, "devices", DEVICES)
    themes = _pick(raw, "themes", THEMES)
    fmt = raw.get("format") or "png"
    if fmt not in FORMATS:
        raise BadInput(f"format must be one of: {', '.join(FORMATS)}.")
    full_page = _flag(raw, "fullPage", False)
    hide = _flag(raw, "hideCookieBanners", True)
    shots = []
    for n, url in enumerate(urls, 1):
        name = re.sub(r"[^a-z0-9]+", "-", (urlsplit(url).hostname or "").lower()).strip("-")[:60] or "page"
        for device in devices:
            for theme in themes:
                shots.append(
                    Shot(
                        key=f"{n:03d}-{name}-{device}-{theme}.{'jpg' if fmt == 'jpeg' else fmt}",
                        url=url,
                        device=device,
                        theme=theme,
                        params=ScreenshotParams(
                            url=url,
                            format=fmt,
                            full_page=full_page,
                            dark_mode=theme == "dark",
                            hide_cookie_banners=hide,
                            **DEVICES[device],
                        ),
                    )
                )
    return shots
