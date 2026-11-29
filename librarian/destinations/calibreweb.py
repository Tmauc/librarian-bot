"""Calibre-Web destination — add the book to a self-hosted Calibre-Web library.

The file is POSTed to Calibre-Web's ``/upload`` endpoint as the configured user, so
it lands in the central library: searchable and readable from any browser, and
syncable to a Kobo. When Google Drive is also configured, this destination *also*
reuses the Drive upload so the same book reaches a Kobo that syncs that folder —
one pick, both places (archive + reader).

Configure with ``CALIBREWEB_URL`` / ``CALIBREWEB_USER`` / ``CALIBREWEB_PASSWORD``.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import httpx

from librarian import config
from librarian.destinations.base import Destination
from librarian.destinations.gdrive import GoogleDriveDestination

if TYPE_CHECKING:
    from librarian.clients.base import ClientContext

logger = logging.getLogger(__name__)

# Calibre-Web renders its CSRF token either as a hidden form input or a meta tag.
_CSRF_INPUT = re.compile(r'name="csrf_token"[^>]*value="([^"]+)"')
_CSRF_META = re.compile(r'name="csrf-token"[^>]*content="([^"]+)"')


def _csrf(html: str) -> str:
    m = _CSRF_INPUT.search(html) or _CSRF_META.search(html)
    return m.group(1) if m else ""


class CalibreWebDestination(Destination):
    name = "calibreweb"
    label = "📚 Calibre-Web + Kobo"

    async def available(self, ctx: ClientContext) -> bool:
        return bool(
            config.CALIBREWEB_URL and config.CALIBREWEB_USER and config.CALIBREWEB_PASSWORD
        )

    async def deliver(
        self, ctx: ClientContext, path: str, filename: str, title: str, caption: str, meta=None
    ) -> None:
        # 1) archive it in Calibre-Web (the central library + web reader).
        try:
            await ctx.say("📚 Ajout à Calibre-Web…")
            await self._upload(path, filename)
            await ctx.say("✅ Ajouté à Calibre-Web (lisible dans le navigateur)")
        except Exception as e:
            logger.warning(f"calibreweb upload failed: {e}")
            await ctx.say("❌ Ajout à Calibre-Web échoué. Vérifie CALIBREWEB_URL et les identifiants.")

        # 2) also drop it on the cloud folder a Kobo syncs, reusing the Drive
        #    destination (same account/folder the bot already uses). Best-effort.
        gdrive = GoogleDriveDestination()
        if await gdrive.available(ctx):
            await gdrive.deliver(ctx, path, filename, title, caption, meta)

    async def _upload(self, path: str, filename: str) -> None:
        base = config.CALIBREWEB_URL.rstrip("/")
        async with httpx.AsyncClient(timeout=180, follow_redirects=True) as client:
            # Log in (carry the CSRF token through the session cookies).
            r = await client.get(f"{base}/login")
            r.raise_for_status()
            token = _csrf(r.text)
            form = {"username": config.CALIBREWEB_USER, "password": config.CALIBREWEB_PASSWORD, "next": "/"}
            if token:
                form["csrf_token"] = token
            r = await client.post(f"{base}/login", data=form)
            r.raise_for_status()
            if 'name="password"' in r.text:  # login form re-rendered → bad credentials
                raise RuntimeError("Calibre-Web login failed (check user/password)")

            # Fresh CSRF from an authenticated page, then upload the file.
            r = await client.get(f"{base}/")
            r.raise_for_status()
            token = _csrf(r.text) or token
            with open(path, "rb") as f:
                files = {"btn-upload": (filename, f, "application/octet-stream")}
                data = {"csrf_token": token} if token else {}
                r = await client.post(f"{base}/upload", files=files, data=data)
            r.raise_for_status()
            if 'name="password"' in r.text:  # bounced to login → session/CSRF rejected
                raise RuntimeError("Calibre-Web upload rejected (not authenticated)")
