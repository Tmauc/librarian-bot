"""Headed-Chromium HTML fetcher for sites behind a JavaScript anti-bot gate.

Anna's Archive now serves its search and book pages behind DDoS-Guard's JS challenge:
plain httpx (and even *headless* Chromium) gets the « Checking your browser » page and no
results. A **headed** Chromium under Xvfb, with the automation flags masked, solves the
challenge and returns the real HTML — this module wraps exactly that.

One shared browser is launched lazily and reused across requests (a headed Chromium is
heavy to spawn). Concurrent page loads are capped by a small semaphore — DDoS-Guard is
happier with a couple of human-paced tabs than a burst of them, and it keeps RAM sane.
Everything fails soft: on any error the caller gets ``None`` and falls back.

Requires a running X server (the container CMD starts ``Xvfb :99`` and sets ``DISPLAY``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

logger = logging.getLogger(__name__)

# A real, current desktop Chrome UA — must look like the headed browser we actually run.
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")


class _Browser:
    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._ctx = None
        self._launch_lock = asyncio.Lock()      # only one launch at a time
        self._slots = asyncio.Semaphore(2)       # cap concurrent pages (headed = heavy)

    async def _ensure(self) -> None:
        if self._ctx is not None:
            return
        async with self._launch_lock:
            if self._ctx is not None:
                return
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
            # headless=False is REQUIRED: DDoS-Guard flags the headless shell; the headed
            # browser (under Xvfb) passes. The flags below hide the automation tells.
            self._browser = await self._pw.chromium.launch(
                headless=False,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            self._ctx = await self._browser.new_context(
                user_agent=_UA, locale="fr-FR", viewport={"width": 1280, "height": 900},
            )
            await self._ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            )
            logger.info("Headed Chromium ready (anti-bot gate bypass).")

    async def fetch(
        self, url: str, wait_selector: str | None = None,
        timeout: int = 45000, settle: int = 35000,
    ) -> str | None:
        """Load ``url`` in the shared browser and return its HTML once the anti-bot gate has
        resolved, or ``None`` on failure. If ``wait_selector`` is given, wait until it appears
        (the gate auto-redirects to the real page after solving); a timeout there is not fatal —
        the page may legitimately have no such element (e.g. a real « no results » page)."""
        try:
            await self._ensure()
        except Exception as e:
            logger.error(f"Headed Chromium launch failed: {e}")
            return None
        async with self._slots:
            page = await self._ctx.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                if wait_selector:
                    with contextlib.suppress(Exception):
                        await page.wait_for_selector(wait_selector, timeout=settle)
                return await page.content()
            except Exception as e:
                logger.warning(f"Headed Chromium fetch failed for {url!r}: {e}")
                return None
            finally:
                with contextlib.suppress(Exception):
                    await page.close()

    async def close(self) -> None:
        for obj in (self._ctx, self._browser):
            if obj is not None:
                with contextlib.suppress(Exception):
                    await obj.close()
        if self._pw is not None:
            with contextlib.suppress(Exception):
                await self._pw.stop()
        self._pw = self._browser = self._ctx = None


_instance = _Browser()


async def fetch(url: str, wait_selector: str | None = None, **kw) -> str | None:
    """Fetch ``url`` through the shared headed browser (see ``_Browser.fetch``)."""
    return await _instance.fetch(url, wait_selector, **kw)


async def close() -> None:
    """Tear the shared browser down (called on shutdown)."""
    await _instance.close()
