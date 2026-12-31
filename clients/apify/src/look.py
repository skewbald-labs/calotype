"""Does the dark image look like the light one? Then the page has no dark theme."""

from __future__ import annotations

import io

from PIL import Image

SIDE = 32
# Largest average difference in brightness, out of 255, still called the same page.
# Pages move between two captures (a headline typing itself), so it is not zero.
SAME_BELOW = 8


def _grid(image: bytes) -> bytes:
    with Image.open(io.BytesIO(image)) as im:
        return im.convert("L").resize((SIDE, SIDE), Image.Resampling.BOX).tobytes()


def same_look(light: bytes, dark: bytes) -> bool:
    try:
        a, b = _grid(light), _grid(dark)
    except Exception:
        return False  # cannot tell: treat it as a picture of its own
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a) < SAME_BELOW
