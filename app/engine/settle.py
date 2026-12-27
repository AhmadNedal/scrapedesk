"""Wait until a browser page has finished loading its data.

The page scripts in app/engine/spider.py wait until the number of elements stops changing. That alone cannot tell a
finished page from one that shows a spinner while a slow request is still running. This module adds the missing fact:
which data requests the page is still waiting for. It only listens to Playwright's events; nothing is patched into the page.
"""

import asyncio
import time

from app.engine import browsercap

DATA_REQUESTS = ("xhr", "fetch", "script")  # what fills a page; pictures, media and event streams are not waited for
FIRST_WAIT_SECONDS = 15  # no selector to wait for: the longest one request is waited for
KNOWN_WAIT_SECONDS = 3  # the awaited selector was given, so only stragglers are left
PAGE_WAIT_SECONDS = 30  # the longest wait for one page in total, however many steps it has
QUIET_SECONDS = 0.5  # a finished request often starts the next one
POLL_SECONDS = 0.1


class Activity:
    """The data requests of one page that have not finished, with the time each one started."""

    def __init__(self):
        self.pending: dict = {}
        self.waited = 0.0

    def started(self, request) -> None:
        if request.resource_type in DATA_REQUESTS:
            self.pending[request] = time.monotonic()

    def ended(self, request) -> None:
        self.pending.pop(request, None)

    def busy(self, limit: float) -> bool:
        """Is a request running that is not older than `limit`? An older one is a long poll or a stream."""
        now = time.monotonic()
        return any(now - since < limit for since in self.pending.values())

    async def quiet(self, limit: float) -> bool:
        """Wait until no data request is running. Returns whether there was anything to wait for."""
        if not self.busy(limit):
            return False
        begin = last_busy = time.monotonic()
        while self.waited + (time.monotonic() - begin) < PAGE_WAIT_SECONDS:
            await asyncio.sleep(POLL_SECONDS)
            if self.busy(limit):
                last_busy = time.monotonic()
            elif time.monotonic() - last_busy >= QUIET_SECONDS:
                break
        self.waited += time.monotonic() - begin
        return True


async def attach(page, request) -> None:
    """scrapy-playwright calls this for every new page, before it navigates."""
    await browsercap.attach(page, request)
    activity = page._scrapedesk_activity = Activity()
    page.on("request", activity.started)
    page.on("requestfinished", activity.ended)
    page.on("requestfailed", activity.ended)


async def load(page, script: str, options: dict) -> None:
    """A Playwright page method: run a page script one step at a time and let the network finish after each step."""
    activity = getattr(page, "_scrapedesk_activity", None) or Activity()
    limit = KNOWN_WAIT_SECONDS if options.get("waitFor") else FIRST_WAIT_SECONDS
    idle = {"waitFor": "", "scrolls": 0, "loadMore": "", "clicks": 0, "settled": False}

    async def step(wait: float, **changes):
        result = await page.evaluate(script, {**idle, **changes})
        if await activity.quiet(wait):
            await page.evaluate(script, idle)  # the answer still has to be drawn
        return result

    await step(limit, waitFor=options.get("waitFor", ""))
    for _ in range(options.get("scrolls", 0)):
        await step(FIRST_WAIT_SECONDS, scrolls=1, settled=True)
    for _ in range(options.get("clicks", 0) if options.get("loadMore") else 0):
        if not await step(FIRST_WAIT_SECONDS, loadMore=options["loadMore"], clicks=1, settled=True):
            break
