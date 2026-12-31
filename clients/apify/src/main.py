"""The Actor: a set of screenshots for each page, charged per image that worked."""

from __future__ import annotations

import asyncio
from itertools import groupby

from apify import Actor

from calotype.capture import CaptureError, Renderer
from calotype.ssrf import AddressPolicy

from .look import same_look
from .plan import BadInput, Shot, make_plan

EVENT = "screenshot"
CONCURRENCY = 3
RETRY_STATUS = {502, 503, 504}


async def _capture(renderer: Renderer, shot: Shot):
    try:
        return await renderer.capture(shot.params)
    except CaptureError as e:
        if e.status not in RETRY_STATUS:
            raise
        return await renderer.capture(shot.params)


async def main(renderer: Renderer | None = None) -> None:
    async with Actor:
        try:
            shots = make_plan(await Actor.get_input())
        except BadInput as e:
            await Actor.fail(status_message=str(e))
            return

        # Kept across a move to another server, so a restarted run neither repeats
        # nor charges an image twice.
        state = await Actor.use_state(default_value={"done": {}})
        done: dict = state["done"]
        todo = [s for s in shots if s.key not in done]

        # Never render more than the user's spending limit covers.
        room = Actor.get_charging_manager().calculate_max_event_charge_count_within_limit(EVENT)
        if room is not None and room < len(todo):
            todo = todo[:room]

        store = await Actor.open_key_value_store()
        renderer = renderer or Renderer(AddressPolicy(), max_concurrency=CONCURRENCY, queue_timeout_s=120)
        gate = asyncio.Semaphore(CONCURRENCY)
        stop = asyncio.Event()

        async def pair(group: list[Shot]) -> None:
            """The themes of one page at one size, light first, so dark can be compared with it."""
            async with gate:
                light = None
                for shot in group:
                    if stop.is_set():
                        return
                    light = await one(shot, light)

        async def one(shot: Shot, light: bytes | None) -> bytes | None:
            """Make one image and store its row. Returns the image if it is a light one."""
            row = {"url": shot.url, "device": shot.device, "theme": shot.theme}
            try:
                r = await _capture(renderer, shot)
            except CaptureError as e:
                await Actor.push_data({**row, "status": "failed", "image": None, "error": e.message})
                done[shot.key] = "failed"
                return None
            except Exception:
                Actor.log.exception("Capture stopped unexpectedly")
                await Actor.push_data(
                    {**row, "status": "failed", "image": None, "error": "The capture stopped unexpectedly."}
                )
                done[shot.key] = "failed"
                return None
            row.update(finalUrl=r.final_url, pageStatus=r.target_status, key=shot.key, error=None)
            # Not worth paying for: one flat colour, an error page, or a dark image of a page with no dark theme.
            free = None
            if r.blank:
                free = ("blank", "The page came out as one flat colour. Not charged.")
            elif (r.target_status or 0) >= 400:
                free = ("http-error", f"The page answered with an error ({r.target_status}). Not charged.")
            elif light and same_look(light, r.image):
                free = ("same", "This page has no dark theme, so this matches the light image. Not charged.")
            if free:
                await store.set_value(shot.key, r.image, content_type=r.content_type)
                await Actor.push_data(
                    {**row, "status": free[0], "image": await store.get_public_url(shot.key), "error": free[1]}
                )
                done[shot.key] = free[0]
                return None
            await store.set_value(shot.key, r.image, content_type=r.content_type)
            result = await Actor.push_data(
                {
                    **row,
                    "status": "ok",
                    "image": await store.get_public_url(shot.key),
                    "stillLoading": r.incomplete,
                    "cutShort": r.truncated,
                    "bannersHidden": r.banners_hidden,
                },
                charged_event_name=EVENT,
            )
            # At the limit the row is not stored, so the image does not count as made.
            if result.charged_count or not Actor.get_charging_manager().get_pricing_info().is_pay_per_event:
                done[shot.key] = "ok"
            if result.event_charge_limit_reached:
                stop.set()
            return r.image if shot.theme == "light" else None

        try:
            async with asyncio.TaskGroup() as tasks:
                for _, group in groupby(todo, key=lambda s: (s.url, s.device)):
                    tasks.create_task(pair(list(group)))
        finally:
            await renderer.stop()

        ok = sum(v == "ok" for v in done.values())
        left = len(shots) - len(done)
        message = f"{ok} of {len(shots)} screenshots made."
        if len(done) - ok:
            message += f" {len(done) - ok} were free: failed, blank, an error page or no dark theme."
        if left:
            message += f" {left} left out: your spending limit was reached."
        if ok == 0 and not left:
            await Actor.fail(status_message=message)
        else:
            await Actor.set_status_message(message, is_terminal=True)
