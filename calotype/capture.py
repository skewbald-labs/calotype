"""Rendering: one Chromium, a fresh context per capture, closed after."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Browser, Error as PlaywrightError, Playwright, Route, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from .banners import HIDE_JS, INIT_JS, SETTLE_S as BANNER_SETTLE_S, hide_args
from .egress import UNREACHABLE_HEADER, EgressSession
from .logs import log_event
from .params import CONTENT_TYPES, ScreenshotParams
from .ssrf import AddressPolicy, BlockedTarget, is_blocked_hostname, parse_ip_literal

log = logging.getLogger("calotype.capture")

# Schemes a page may use for sub-resources. data: and blob: never touch the
# network; everything else that is not http(s) is aborted.
_INPAGE_LOCAL_SCHEMES = {"data", "blob"}

CHROMIUM_ARGS = [
    "--disable-dev-shm-usage",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--disable-sync",
    "--dns-prefetch-disable",
    "--no-pings",
    "--disable-quic",
    # WebRTC may not open UDP paths around the proxy.
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-features=WebRtcHideLocalIpsWithMdns,DialMediaRouteProvider,MediaRouter,Prerender2",
]


class CaptureError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}


@dataclass
class CaptureResult:
    image: bytes
    content_type: str
    target_status: int | None
    truncated: bool
    blocked_requests: int
    duration_ms: int
    meta: dict = field(default_factory=dict)
    # The page's address after redirects. Returned to the caller (the MCP tool
    # shows it); never stored or logged.
    final_url: str | None = None
    # True when the page had not reached the requested wait_until state by the load budget
    # (LOAD_RESERVE_S) and was captured as it stood. Sent as X-Calotype-Load: incomplete.
    incomplete: bool = False
    # True when the image is one flat colour, still, after the extra wait for a blank page
    # (BLANK_WAIT_S). Sent as X-Calotype-Blank: 1.
    blank: bool = False
    # How many cookie or consent banners were hidden, when hide_cookie_banners asked for it; None
    # when it did not, or when the page would not say. Sent as X-Calotype-Banners-Hidden.
    banners_hidden: int | None = None


# Said when no address of the page's host would accept a connection (egress.py).
UNREACHABLE_MESSAGE = (
    "The site did not accept a connection from Calotype's servers (it may refuse cloud servers)."
)


# The scroll pass before a full-page capture (Renderer._scroll_through).
SCROLL_PAUSE_MS = 120  # at each screen, long enough for an observer to fire and a section to mount
SCROLL_BUDGET_S = 6.0  # the whole pass, however tall the page
SCROLL_IDLE_S = 2.0  # then up to this long for lazily loaded images
SCROLL_RESERVE_S = 6.0  # time always left for the screenshot itself
# Reading the page's height or scroll position takes a few milliseconds, but on a page whose main
# thread is busy it waits for the page's script to yield; past this it is given up (None).
PAGE_READ_S = 1.0

# How a capture spends its time (capture_timeout_s, 30 s in production), counted back from the end.
# A page that has arrived but whose load (or networkidle) has not come, because one slow resource
# holds it up, is captured as it stands when LOAD_RESERVE_S remain: at 18 s of 30. That leaves a
# full-page capture its scroll pass (SCROLL_BUDGET_S, 6 s) and the screenshot and encoding their
# reserve (SCROLL_RESERVE_S, 6 s), so the stop is early enough never to end in a 504.
LOAD_RESERVE_S = SCROLL_BUDGET_S + SCROLL_RESERVE_S
# A page that has not started to arrive (no response committed) is given up when only the
# screenshot's reserve is left: at 24 s of 30, a 504. A committed page whose DOMContentLoaded has
# not come by the load budget gets the same time for it.
COMMIT_RESERVE_S = SCROLL_RESERVE_S

# A page that comes out blank (Renderer._capture). Some pages, client-rendered ones above all, draw
# nothing until well after load: their DOM is all there, and even reports a contentful paint, while
# the screen is still one flat colour. So the check looks at pixels, not the DOM, and at the image
# itself: blank when every pixel is within BLANK_TOLERANCE of every other. A flat image compresses
# to under 7 bytes per 1,000 pixels in PNG or JPEG, so any image over BLANK_MAX_BYTES_PER_PX is
# drawn without being decoded; that is nearly every page, at no cost, and the rest cost a decode of
# about 10 ms at 1280x800. A blank page then gets up to BLANK_WAIT_S more to draw, checked every
# BLANK_POLL_S with a screenshot about BLANK_PROBE_WIDTH px wide; once it draws, up to
# BLANK_SETTLE_S of that for its images to arrive (network idle), and it is captured again.
# 5 s: a page that draws after load does so within about 1 s on a desktop and 2 to 3 s on a busy
# server; one still blank after 5 s is usually waiting for a sign-in or will not draw for a headless
# browser at all. The wait never takes the screenshot's reserve (SCROLL_RESERVE_S), and fits whole
# after a page stopped at the load budget (12 s left, 6 s of them reserved).
BLANK_WAIT_S = 5.0
BLANK_POLL_S = 0.25
BLANK_SETTLE_S = 2.0
BLANK_TOLERANCE = 3
BLANK_MAX_BYTES_PER_PX = 0.02
BLANK_PROBE_WIDTH = 160
BLANK_PROBE_TIMEOUT_S = 2.0
_SCROLL_THROUGH_JS = """async ({step, pause, maxY, budget}) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const height = () => Math.max(document.documentElement ? document.documentElement.scrollHeight : 0,
                                document.body ? document.body.scrollHeight : 0);
  const end = performance.now() + budget;
  let y = 0;
  while (y < Math.min(maxY, height()) && performance.now() < end) {
    window.scrollTo(0, y);
    await sleep(pause);
    y += step;
  }
  if (performance.now() < end) { window.scrollTo(0, Math.min(maxY, height())); await sleep(pause); }
  window.scrollTo(0, 0);
  await sleep(pause);
}"""
# The scroll to one screen of the page (Renderer._scroll_to). With walk, it steps down a screen
# at a time first, as the full-page pass does, so sections above the target mount and take their
# height before the target is reached. A target past the last screen stops at the last screen
# (the page's height less the viewport's), as the browser itself would. Returns the y it used.
_SCROLL_TO_JS = """async ({target, step, pause, budget, walk}) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const height = () => Math.max(document.documentElement ? document.documentElement.scrollHeight : 0,
                                document.body ? document.body.scrollHeight : 0);
  const want = () => Math.max(0, Math.min(target, height() - window.innerHeight));
  const end = performance.now() + budget;
  if (walk) {
    for (let y = step; y < want() && performance.now() < end; y += step) {
      window.scrollTo(0, y);
      await sleep(pause);
    }
  }
  if (Math.abs(window.scrollY - want()) >= 1) {
    window.scrollTo(0, want());
    await sleep(pause);
  }
  return Math.round(window.scrollY);
}"""


def load_blocklist(path: Path) -> frozenset[str]:
    try:
        lines = Path(path).read_text().splitlines()
    except FileNotFoundError:
        return frozenset()
    return frozenset(ln.strip().lower() for ln in lines if ln.strip() and not ln.lstrip().startswith("#"))


def host_in_blocklist(host: str, blocklist: frozenset[str]) -> bool:
    h = host.lower().rstrip(".")
    while h:
        if h in blocklist:
            return True
        if "." not in h:
            return False
        h = h.split(".", 1)[1]
    return False


class Renderer:
    def __init__(
        self,
        policy: AddressPolicy,
        *,
        max_concurrency: int = 4,
        queue_timeout_s: float = 10,
        capture_timeout_s: float = 30,
        max_page_bytes: int = 50 * 1024 * 1024,
        blocklist: frozenset[str] = frozenset(),
    ):
        self.policy = policy
        self.max_concurrency = max_concurrency
        self.queue_timeout_s = queue_timeout_s
        self.capture_timeout_s = capture_timeout_s
        self.max_page_bytes = max_page_bytes
        self.blocklist = blocklist
        self._sem = asyncio.Semaphore(max_concurrency)
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._launch_lock = asyncio.Lock()
        self.in_flight = 0

    async def start(self) -> None:
        await self._get_browser()

    async def stop(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except PlaywrightError:
                pass
            self._browser = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None

    @property
    def browser_connected(self) -> bool:
        return self._browser is not None and self._browser.is_connected()

    async def _get_browser(self) -> Browser:
        async with self._launch_lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            if self._pw is None:
                self._pw = await async_playwright().start()
            log.info("launching chromium")
            self._browser = await self._pw.chromium.launch(headless=True, args=CHROMIUM_ARGS)
            return self._browser

    async def capture(self, params: ScreenshotParams) -> CaptureResult:
        try:
            await asyncio.wait_for(self._sem.acquire(), self.queue_timeout_s)
        except asyncio.TimeoutError:
            raise CaptureError(503, "busy", "All renderers are busy. Retry shortly.", {"Retry-After": "5"})
        self.in_flight += 1
        # The step a capture is on, so a capture cut off by the time limit says where it was.
        trace = {"step": "start", "started": time.monotonic()}
        try:
            async with asyncio.timeout(self.capture_timeout_s):
                return await self._capture(params, trace)
        except TimeoutError:
            log_event(
                log,
                "capture timeout",
                step=trace["step"],
                step_ms=int((time.monotonic() - trace.get("step_at", trace["started"])) * 1000),
                full_page=params.full_page,
                incomplete=trace.get("incomplete"),
            )
            raise CaptureError(504, "timeout", f"The page did not finish within {self.capture_timeout_s:g} seconds.")
        finally:
            self.in_flight -= 1
            self._sem.release()

    async def _capture(self, params: ScreenshotParams, trace: dict | None = None) -> CaptureResult:
        started = time.monotonic()
        deadline = started + self.capture_timeout_s
        trace = trace if trace is not None else {}

        def step(name: str) -> None:
            trace["step"], trace["step_at"] = name, time.monotonic()

        browser = await self._get_browser()
        session = await EgressSession(policy=self.policy, max_bytes=self.max_page_bytes).start()
        context = None
        blocked = 0
        try:
            context = await browser.new_context(
                viewport={"width": params.width, "height": params.height},
                device_scale_factor=params.device_scale_factor,
                color_scheme="dark" if params.dark_mode else "light",
                # A full-page capture, or one screen further down, asks the page for reduced motion:
                # sections that fade or slide in on scroll are then shown at rest instead of caught
                # mid-way or hidden.
                reduced_motion="reduce" if params.full_page or params.scroll_y else "no-preference",
                proxy={"server": session.proxy_url, "bypass": "<-loopback>"},
                service_workers="block",
                accept_downloads=False,
                ignore_https_errors=False,
            )

            async def route_handler(route: Route) -> None:
                nonlocal blocked
                url = route.request.url
                scheme = url.split(":", 1)[0].lower()
                if scheme in _INPAGE_LOCAL_SCHEMES:
                    await route.continue_()
                    return
                if scheme not in ("http", "https"):
                    blocked += 1
                    await route.abort("blockedbyclient")
                    return
                try:
                    host = (urlsplit(url).hostname or "").lower()
                except ValueError:
                    host = ""
                if not host or self._plainly_blocked(host, url):
                    blocked += 1
                    await route.abort("blockedbyclient")
                    return
                if params.block_ads and host_in_blocklist(host, self.blocklist):
                    await route.abort("blockedbyclient")
                    return
                await route.continue_()

            await context.route("**/*", route_handler)
            if params.hide_cookie_banners:
                await context.add_init_script(INIT_JS)
            page = await context.new_page()
            remaining_ms = max(1000, int((deadline - time.monotonic()) * 1000))
            page.set_default_timeout(remaining_ms)
            step("navigate")
            try:
                response, incomplete = await self._navigate(page, params, session, deadline)
                trace["incomplete"] = incomplete
            except PlaywrightError as e:
                raise self._navigation_error(e, session, blocked) from None

            if response is not None:
                if response.headers.get("x-calotype-blocked"):
                    raise CaptureError(
                        422, "blocked_target", "The page or a redirect pointed to a private or disallowed address."
                    )
                if response.headers.get(UNREACHABLE_HEADER.lower()) and session.unreachable_hosts:
                    raise CaptureError(422, "target_unreachable", UNREACHABLE_MESSAGE)
                req = response.request
                while req is not None:
                    if req.url.split(":", 1)[0].lower() not in ("http", "https"):
                        raise CaptureError(422, "blocked_target", "The page redirected to a disallowed scheme.")
                    req = req.redirected_from
            if page.url.split(":", 1)[0].lower() not in ("http", "https"):
                if session.exceeded:
                    raise CaptureError(
                        422, "page_too_large", f"The page downloaded more than {self.max_page_bytes} bytes."
                    )
                if page.url.startswith("chrome-error:"):
                    if session.blocked_hosts or blocked:
                        raise CaptureError(
                            422, "blocked_target", "The page or a redirect pointed to a private or disallowed address."
                        )
                    if session.unreachable_hosts:
                        raise CaptureError(422, "target_unreachable", UNREACHABLE_MESSAGE)
                    raise CaptureError(422, "target_unreachable", "The page could not be loaded.")
                raise CaptureError(422, "blocked_target", "The page ended on a disallowed scheme.")

            if params.delay_ms:
                step("delay")
                # Never so long that the screenshot's own reserve is eaten into.
                await asyncio.sleep(min(params.delay_ms / 1000, max(0.0, deadline - time.monotonic() - SCROLL_RESERVE_S)))

            banners = None
            if params.hide_cookie_banners:
                step("banners")
                # Before the scroll, since a banner can stop the page from scrolling.
                banners = await self._hide_banners(page, deadline)

            scroll_y = None
            step("scroll")
            if params.full_page:
                await self._scroll_through(page, params, deadline)
            elif params.scroll_y:
                scroll_y = await self._scroll_to(page, params, deadline)
            if params.hide_cookie_banners:
                step("banners")
                # One that came late, or that waited for the first scroll.
                banners = _add(banners, await self._hide_banners(page, deadline, settle_s=0))
            step("measure")
            page_height = await self._page_height(page)
            if not params.full_page and scroll_y is None:
                scroll_y = await self._scroll_position(page)
            step("screenshot")
            image = await self._screenshot(page, params, page_height)
            blank = await asyncio.to_thread(_is_blank, image)
            if blank and params.wait_until != "commit":
                step("wait_drawn")
            if blank and params.wait_until != "commit" and await self._wait_until_drawn(page, deadline):
                # It has drawn since: re-apply full-page scroll or scroll_y in case the content
                # mounted after load, then capture it again. A commit capture asked for the
                # earliest moment and is not held back.
                if params.full_page:
                    await self._scroll_through(page, params, deadline)
                elif params.scroll_y:
                    scroll_y = await self._scroll_to(page, params, deadline)
                else:
                    scroll_y = await self._scroll_position(page)
                if params.hide_cookie_banners:
                    banners = _add(banners, await self._hide_banners(page, deadline, settle_s=0))
                page_height = await self._page_height(page)
                step("screenshot_again")
                image = await self._screenshot(page, params, page_height)
                blank = await asyncio.to_thread(_is_blank, image)
            if params.format == "webp":
                step("webp")
                image = await asyncio.to_thread(_to_webp, image, params.effective_quality() or 80)
            return CaptureResult(
                image=image,
                content_type=CONTENT_TYPES[params.format],
                target_status=response.status if response is not None else None,
                truncated=session.exceeded,
                blocked_requests=blocked + len(session.blocked_hosts),
                duration_ms=int((time.monotonic() - started) * 1000),
                # page_height: the whole scrolling page in CSS pixels (None if it could not be
                # read), so a caller that asked for the first screen can tell how much is below it.
                # scroll_y: for a one-screen capture, the y of the screen's top in the page as
                # captured (a scroll_y past the last screen is moved up to it; None if unknown).
                meta={"egress_bytes": session.bytes_in, "page_height": page_height, "scroll_y": scroll_y},
                final_url=page.url,
                incomplete=incomplete,
                blank=blank,
                banners_hidden=banners,
            )
        finally:
            if context is not None:
                try:
                    await context.close()
                except PlaywrightError:
                    pass
            await session.close()

    async def _navigate(self, page, params: ScreenshotParams, session: EgressSession, deadline: float):
        """Open the page and wait for ``params.wait_until``, within the capture's budget.

        Returns ``(response, incomplete)``. The response is None when the byte cap cut the page
        off before it committed. ``incomplete`` is True when the page had arrived but the state
        asked for had not come when the load budget ran out (LOAD_RESERVE_S before the end): the
        page is stopped and captured as it stands, instead of the capture running into a 504.
        A page that never starts to arrive is a 504 at COMMIT_RESERVE_S before the end. Raises
        PlaywrightError when the navigation itself fails.
        """
        cap = self.capture_timeout_s
        started = deadline - cap
        # The reserves assume the 30 s cap; with a shorter one (CALOTYPE_CAPTURE_TIMEOUT_S), the
        # waits still get a quarter and a half of it rather than nothing.
        load_by = max(deadline - LOAD_RESERVE_S, started + cap / 4)
        commit_by = max(deadline - COMMIT_RESERVE_S, started + cap / 2)
        waited = f"{commit_by - started:.0f}"
        status, response = await _until(
            page.goto(params.url, wait_until="commit", timeout=_ms_until(commit_by) + 1000), session, commit_by
        )
        if status == "timeout":
            raise CaptureError(504, "timeout", f"The site did not start sending the page within {waited} seconds.")
        if status == "cut":
            await _stop(page)
            return None, False
        if params.wait_until == "commit":
            return response, False
        state = params.wait_until
        wait_by = commit_by if state == "domcontentloaded" else load_by
        status, _ = await _until(page.wait_for_load_state(state, timeout=_ms_until(wait_by) + 1000), session, wait_by)
        if status == "done":
            return response, False
        if status == "timeout" and state != "domcontentloaded":
            # The page is there but still loading. Its DOMContentLoaded nearly always came long ago;
            # if not, it gets until commit_by, as a page that is still arriving.
            status, _ = await _until(
                page.wait_for_load_state("domcontentloaded", timeout=_ms_until(commit_by) + 1000), session, commit_by
            )
        if status == "timeout" and not await _has_content(page):
            raise CaptureError(504, "timeout", f"The page did not show anything within {waited} seconds.")
        # Stop what is still loading, so nothing moves under the screenshot and it does not wait on
        # a font or image that will never come.
        await _stop(page)
        return response, status != "cut"

    def _navigation_error(self, e: PlaywrightError, session: EgressSession, blocked: int) -> CaptureError:
        if session.exceeded:
            return CaptureError(422, "page_too_large", f"The page downloaded more than {self.max_page_bytes} bytes.")
        if session.blocked_hosts or blocked:
            return CaptureError(
                422, "blocked_target", "The page or a redirect pointed to a private or disallowed address."
            )
        if session.unreachable_hosts:
            return CaptureError(422, "target_unreachable", UNREACHABLE_MESSAGE)
        if isinstance(e, PlaywrightTimeoutError) or "Timeout" in str(e).split("\n", 1)[0]:
            return CaptureError(504, "timeout", "The page did not load in time.")
        return CaptureError(422, "target_unreachable", _short_nav_error(str(e)))

    async def _wait_until_drawn(self, page, deadline: float) -> bool:
        """Give a page that came out blank up to BLANK_WAIT_S to draw; return True if it did.

        Checked every BLANK_POLL_S with a small screenshot of the screen (_looks_blank). Never runs
        into the screenshot's reserve. Best effort: a check that fails ends the wait.
        """
        until = min(time.monotonic() + BLANK_WAIT_S, deadline - SCROLL_RESERVE_S)
        if until <= time.monotonic():
            return False
        cdp = None
        try:
            cdp = await page.context.new_cdp_session(page)
            while time.monotonic() < until:
                await asyncio.sleep(max(0.0, min(BLANK_POLL_S, until - time.monotonic())))
                if not await _looks_blank(cdp):
                    # It has started to draw: give the images it has asked for a moment.
                    settle = min(BLANK_SETTLE_S, until - time.monotonic())
                    if settle > 0.1:
                        try:
                            await page.wait_for_load_state("networkidle", timeout=int(settle * 1000))
                        except (PlaywrightError, asyncio.TimeoutError):
                            pass
                    return True
            return False
        except (PlaywrightError, asyncio.TimeoutError, OSError, KeyError, ValueError):
            return False
        finally:
            if cdp is not None:
                try:
                    await cdp.detach()
                except PlaywrightError:
                    pass

    def _plainly_blocked(self, host: str, url: str) -> bool:
        """Cheap check in the router; the proxy does the full check with DNS."""
        literal = None
        try:
            literal = parse_ip_literal(host)
        except BlockedTarget:
            return True
        if literal is not None:
            parts = urlsplit(url)
            port = parts.port or (443 if parts.scheme == "https" else 80)
            return not self.policy.ip_allowed(literal, port)
        return is_blocked_hostname(host)

    async def _hide_banners(self, page, deadline: float, settle_s: float = BANNER_SETTLE_S) -> int | None:
        """Hide cookie and consent banners (banners.py); return how many, or None if the page will not say.

        Never runs into the screenshot's reserve. Best effort: a page that breaks the script is
        captured as it stands.
        """
        left = deadline - time.monotonic() - SCROLL_RESERVE_S
        if left <= 0.5:
            settle_s = 0
        try:
            return int(await _by(
                page.evaluate(HIDE_JS, hide_args(min(settle_s, max(0.0, left)))),
                max(deadline - SCROLL_RESERVE_S, time.monotonic() + PAGE_READ_S),
            ))
        except (PlaywrightError, asyncio.TimeoutError, TypeError, ValueError):
            return None

    async def _scroll_through(self, page, params: ScreenshotParams, deadline: float) -> None:
        """Before a full-page capture, scroll down the page one screen at a time and back to the top.

        Many pages mount or reveal a section only when it scrolls into view, and load images
        lazily; captured without scrolling, those parts of a full-page image are blank. The
        pass is bounded: it stops at the full-page height cap (a page that grows as it is
        scrolled cannot run on), keeps to a few seconds, and leaves time for the capture
        itself. Best effort: a page that breaks the script is captured as it stands.
        """
        left = deadline - time.monotonic() - SCROLL_RESERVE_S
        if left <= 0.5:
            return
        budget_ms = int(min(SCROLL_BUDGET_S, left) * 1000)
        try:
            # The script keeps to its budget between steps, but a busy page runs those steps late;
            # it is cut off at the screenshot's reserve whatever the page does.
            await _by(
                page.evaluate(
                    _SCROLL_THROUGH_JS,
                    {"step": params.height, "pause": SCROLL_PAUSE_MS, "maxY": params.full_page_height_cap(),
                     "budget": budget_ms},
                ),
                deadline - SCROLL_RESERVE_S,
            )
            idle_ms = int(min(SCROLL_IDLE_S, max(0.0, deadline - time.monotonic() - SCROLL_RESERVE_S)) * 1000)
            if idle_ms > 0:
                try:
                    await page.wait_for_load_state("networkidle", timeout=idle_ms)  # lazy images
                except (PlaywrightError, asyncio.TimeoutError):
                    pass
        except (PlaywrightError, asyncio.TimeoutError):
            pass

    async def _scroll_to(self, page, params: ScreenshotParams, deadline: float) -> int | None:
        """Scroll the window so the screen's top is at ``params.scroll_y``; return the y reached.

        Steps down a screen at a time first, inside the same bounds as the full-page pass, so
        sections that mount or reveal on scroll are drawn; then waits briefly for lazy images in
        view and scrolls again in case they moved the page. A y past the last screen stops at
        the last screen. Best effort: a page that breaks the script is captured where it stands.
        """
        left = deadline - time.monotonic() - SCROLL_RESERVE_S
        args = {
            "target": params.scroll_y,
            "step": params.height,
            "pause": SCROLL_PAUSE_MS,
            "budget": int(max(0.0, min(SCROLL_BUDGET_S, left)) * 1000),
            "walk": left > 0.5,
        }
        try:
            await _by(page.evaluate(_SCROLL_TO_JS, args), deadline - SCROLL_RESERVE_S)
            idle_ms = int(min(SCROLL_IDLE_S, max(0.0, deadline - time.monotonic() - SCROLL_RESERVE_S)) * 1000)
            if idle_ms > 0:
                try:
                    await page.wait_for_load_state("networkidle", timeout=idle_ms)  # lazy images
                except (PlaywrightError, asyncio.TimeoutError):
                    pass
            y = await _by(
                page.evaluate(_SCROLL_TO_JS, {**args, "walk": False}),
                max(deadline - SCROLL_RESERVE_S, time.monotonic() + PAGE_READ_S),
            )
            return int(y)
        except (PlaywrightError, asyncio.TimeoutError, TypeError, ValueError):
            return await self._scroll_position(page)

    async def _scroll_position(self, page) -> int | None:
        """How far down the window is scrolled, in CSS pixels, or None when the page will not say."""
        try:
            return int(round(await _by(page.evaluate("() => window.scrollY"), time.monotonic() + PAGE_READ_S)))
        except (PlaywrightError, asyncio.TimeoutError, TypeError, ValueError):
            return None

    async def _page_height(self, page) -> int | None:
        """The height of the whole scrolling page in CSS pixels, or None when the page will not say."""
        try:
            height = await _by(
                page.evaluate(
                    "() => Math.max(document.documentElement ? document.documentElement.scrollHeight : 0,"
                    " document.body ? document.body.scrollHeight : 0)"
                ),
                time.monotonic() + PAGE_READ_S,
            )
            return int(height) if height else None
        except (PlaywrightError, asyncio.TimeoutError, TypeError, ValueError):
            return None

    async def _screenshot(self, page, params: ScreenshotParams, page_height: int | None = None) -> bytes:
        """The PNG or JPEG screenshot; a WebP is converted from the PNG afterwards."""
        kind = "jpeg" if params.format == "jpeg" else "png"
        kwargs: dict = {"type": kind, "animations": "disabled", "caret": "hide"}
        if kind == "jpeg":
            kwargs["quality"] = params.effective_quality()
        if params.full_page:
            kwargs["full_page"] = True
            height = page_height if page_height is not None else await self._page_height(page)
            cap = params.full_page_height_cap()
            if int(height or 0) > cap:
                kwargs["clip"] = {"x": 0, "y": 0, "width": params.width, "height": cap}
        return await page.screenshot(**kwargs)


def _add(a: int | None, b: int | None) -> int | None:
    """The sum of two counts, where None is a count the page would not give."""
    return b if a is None else a if b is None else a + b


def _ms_until(t: float) -> int:
    return max(1000, int((t - time.monotonic()) * 1000))


async def _until(aw, session: EgressSession, by: float):
    """Await ``aw`` until monotonic time ``by``, or until the session passes its byte cap.

    Returns ``("done", result)``, ``("cut", None)`` or ``("timeout", None)``; a Playwright timeout
    from ``aw`` itself counts as ``"timeout"``, and its other errors are raised. ``aw`` is
    cancelled if it has not finished, and its outcome is always retrieved, so nothing is left to
    be logged as an exception that was never retrieved, even when the capture's own time limit
    cancels this.
    """
    task = asyncio.ensure_future(aw)
    cut = asyncio.ensure_future(session.exceeded_event.wait())
    try:
        done, _ = await asyncio.wait({task, cut}, timeout=max(0.0, by - time.monotonic()), return_when=asyncio.FIRST_COMPLETED)
    finally:
        cut.cancel()
        task.add_done_callback(_retrieve)
        if not task.done():
            task.cancel()
    if task in done:
        try:
            return "done", task.result()
        except PlaywrightTimeoutError:
            return "timeout", None
    if session.exceeded:
        return "cut", None
    return "timeout", None


def _retrieve(f: asyncio.Future) -> None:
    if not f.cancelled():
        f.exception()


async def _by(aw, by: float):
    """Await ``aw``, but only until monotonic time ``by``: past it, raise asyncio.TimeoutError.

    For the steps after a page has arrived (the scroll pass, reading its height or scroll
    position). Their own budgets are checked inside the page, between steps, so a page whose main
    thread is busy (scripts running in long bursts) answers late, and the step can run into the
    screenshot's reserve. ``aw`` is cancelled if it has not finished, and its outcome is always
    retrieved, as in _until. A script cut off this way may still be running in the page; it checks
    its own budget and ends soon after.
    """
    task = asyncio.ensure_future(aw)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, by - time.monotonic()))
    finally:
        task.add_done_callback(_retrieve)
        if not task.done():
            task.cancel()
    if task not in done:
        raise asyncio.TimeoutError
    return task.result()


async def _stop(page) -> None:
    try:
        await asyncio.wait_for(page.evaluate("() => window.stop()"), 2)
    except (PlaywrightError, asyncio.TimeoutError):
        pass


async def _has_content(page) -> bool:
    """Whether a page that has not reached DOMContentLoaded has drawn anything worth capturing."""
    try:
        return bool(await asyncio.wait_for(
            page.evaluate("() => !!document.body && document.body.childElementCount > 0"), 2
        ))
    except (PlaywrightError, asyncio.TimeoutError):
        return False


def _is_blank(image: bytes) -> bool:
    """Whether a PNG or JPEG screenshot is one flat colour (see BLANK_TOLERANCE).

    Anything over BLANK_MAX_BYTES_PER_PX is too varied to be flat and is not decoded. An image
    that cannot be read counts as drawn.
    """
    from PIL import Image

    try:
        with Image.open(io.BytesIO(image)) as im:
            width, height = im.size
            if len(image) > 1024 + width * height * BLANK_MAX_BYTES_PER_PX:
                return False
            return _flat(im)
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def _flat(im) -> bool:
    return all(hi - lo <= BLANK_TOLERANCE for lo, hi in im.convert("RGB").getextrema())


async def _looks_blank(cdp) -> bool:
    """Whether the screen is one flat colour now, from a screenshot about BLANK_PROBE_WIDTH px wide.

    Taken through CDP rather than page.screenshot, which would first wait for web fonts. The clip
    is the visual viewport where it stands (a clip outside it comes back white). Downscaled, a line
    of small text still leaves pixels far from the background, so only a screen with nothing on it
    passes as blank. Costs about 30 ms on a simple page, one frame on a busy one.
    """
    from PIL import Image

    async def send(method: str, args: dict | None = None) -> dict:
        return await asyncio.wait_for(cdp.send(method, args or {}), BLANK_PROBE_TIMEOUT_S)

    view = (await send("Page.getLayoutMetrics"))["cssVisualViewport"]
    width, height = view["clientWidth"], view["clientHeight"]
    shot = await send(
        "Page.captureScreenshot",
        {
            "format": "png",
            "optimizeForSpeed": True,
            "captureBeyondViewport": False,
            "clip": {"x": view["pageX"], "y": view["pageY"], "width": width, "height": height,
                     "scale": min(1.0, BLANK_PROBE_WIDTH / max(1, width))},
        },
    )
    with Image.open(io.BytesIO(base64.b64decode(shot["data"]))) as im:
        return _flat(im)


def _to_webp(png: bytes, quality: int) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(png)) as im:
        out = io.BytesIO()
        im.save(out, format="WEBP", quality=quality, method=4)
        return out.getvalue()


def _short_nav_error(msg: str) -> str:
    first = msg.split("\n", 1)[0]
    for token in first.split():
        if token.startswith("net::ERR_"):
            return f"The page could not be loaded ({token.rstrip(':;,')})."
    return "The page could not be loaded."
