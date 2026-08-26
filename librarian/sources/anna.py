"""Anna's Archive source (ported from anna_archive.py)."""

import logging
import re
from urllib.parse import urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from librarian import config
from librarian.core import browser
from librarian.core.models import ProgressCallback, SearchResult
from librarian.core.netfetch import BROWSER_HEADERS, stream_to_tempfile
from librarian.core.security import _is_safe_url
from librarian.sources.base import Source

logger = logging.getLogger(__name__)

_MD5_RE = re.compile(r"^[a-f0-9]{32}$")
MAX_HTML_SIZE = 5 * 1024 * 1024  # 5 MB max for intermediate HTML pages

# External mirror hosts Anna links out to (books work through these).
_MIRROR_HOSTS = ("libgen", "booksdl", "books.ms", "library.lol", "1lib", "z-lib", "zlib")
# Mirrors that reliably waste our time (blocked in FR → connect timeout, or always-503):
# keep them, but try them after the good ones.
_DEPRIORITIZE = ("libgen.is", "z-library", "z-lib", "1lib", "libgen.rs")


def _link_rank(url: str) -> int:
    """Order download links: good external mirrors first (0), known-slow ones next (1),
    Anna's own membership-gated fast/slow_download last (2) — they 403 without an account."""
    u = url.lower()
    if "/fast_download/" in u or "/slow_download/" in u:
        return 2
    return 1 if any(bad in u for bad in _DEPRIORITIZE) else 0


def _in_recent_ticker(node) -> bool:
    """True if ``node`` sits inside Anna's « recent downloads » header ticker (class
    ``js-recent-downloads``) — those md5 links are unrelated to the query."""
    n = node
    while n is not None and getattr(n, "get", None) is not None:
        if any("js-recent-download" in c for c in (n.get("class") or [])):
            return True
        n = n.parent
    return False


def _is_download_link(url: str, md5: str, base_host: str) -> bool:
    """Whether a scraped link is a real download route (not a search/account page).

    Anna keeps changing this page: the working libgen mirror is now
    ``libgen.li/file.php?id=<num>`` — NO md5 in the URL — so we must accept mirror hosts
    and download endpoints, not only links that literally contain the md5."""
    parsed = urlparse(url.lower())
    host, path = parsed.netloc, parsed.path
    if base_host and base_host in host:  # Anna's own domain: only its download endpoints
        return "/fast_download/" in path or "/slow_download/" in path
    if any(m in host for m in _MIRROR_HOSTS):
        return True
    return any(s in url.lower() for s in ("get.php", "file.php", "ads.php")) or md5.lower() in url.lower()


def _validate_md5(md5: str) -> bool:
    return bool(_MD5_RE.match(md5))


def _sanitize_ext(ext: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]", "", (ext or "").lower())[:10]
    return cleaned or "epub"


def _redact_url(url: str) -> str:
    """Strip query params from logged URLs (may contain auth tokens)."""
    try:
        p = urlparse(url)
        return urlunparse(p._replace(query="[redacted]" if p.query else ""))
    except Exception:
        return "[url]"


def _parse_size_from_text(text: str) -> int:
    """Extract a size in bytes from text like '2.3 MB' or '450 Ko'."""
    m = re.search(r"([\d.,]+)\s*(MB|KB|GB|Mo|Ko|Go)", text, re.IGNORECASE)
    if not m:
        return 0
    try:
        value = float(m.group(1).replace(",", "."))
        unit = m.group(2).upper()
        if unit in ("KB", "KO"):
            return int(value * 1024)
        if unit in ("MB", "MO"):
            return int(value * 1024 * 1024)
        if unit in ("GB", "GO"):
            return int(value * 1024 * 1024 * 1024)
    except ValueError:
        pass
    return 0


def _extract_download_link(html: str, source_url: str) -> str | None:
    """Find the real file link inside an intermediate HTML page (e.g. libgen.li/ads.php)."""
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.select("a[href]"):
        href = a.get("href", "")
        if not href:
            continue
        lower = href.lower()
        if any(lower.endswith(ext) for ext in [".epub", ".pdf", ".mobi", ".azw3", ".fb2"]):
            return href if href.startswith("http") else urljoin(source_url, href)
        if "get.php" in lower and "md5" in lower:
            return href if href.startswith("http") else urljoin(source_url, href)
    return None


def _extract_card_meta(anchor) -> dict:
    """From a result's title anchor, pull display metadata off the surrounding card.

    Structure (Anna's Archive search result):
      metadata line (anchor.parent): <div>filename</div> <a>title</a> <a>author</a> <a>publisher, …, year</a>
      card (anchor.parent.parent): + a description div + a technical div
                                   ("English [en] · EPUB · 1.8MB · 2003 · …")
    Best-effort — any field that can't be found stays "".
    """
    meta = {"author": "", "year": "", "language": "", "ext": "", "cover": "", "description": "", "size_bytes": 0}
    line = anchor.parent
    card = line.parent if line is not None else None

    if line is not None:
        links = line.find_all("a")  # [title, author, publisher]
        if len(links) >= 2:
            meta["author"] = links[1].get_text(" ", strip=True)[:80]

    if card is not None:
        description = ""
        for div in card.find_all("div"):
            t = div.get_text(" ", strip=True)
            if not t:
                continue
            # Technical line, e.g. "English [en] · EPUB · 1.8MB · 2003 · 📕 Book (fiction) · …"
            if "·" in t and re.search(r"\d[.,\d]*\s*(MB|KB|GB|Mo|Ko|Go)", t, re.I):
                mlang = re.match(r"([A-Za-zÀ-ÿ]+)", t)
                if mlang:
                    meta["language"] = mlang.group(1)
                myear = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", t)
                if myear:
                    meta["year"] = myear.group(1)
                mext = re.search(r"\b(EPUB|PDF|MOBI|AZW3|FB2)\b", t, re.I)
                if mext:
                    meta["ext"] = mext.group(1).lower()
                meta["size_bytes"] = _parse_size_from_text(t)
            elif "·" not in t and "score:" not in t and "/" not in t[:40] and len(t) > len(description):
                description = t
        meta["description"] = description[:600]

    # Cover: climb to the nearest ancestor holding an <img>, but stop before ascending
    # into a container that describes more than one result (avoids a neighbour's cover).
    node = anchor
    for _ in range(4):
        node = node.parent
        if node is None:
            break
        md5s = {x.get("href", "").split("/md5/")[-1].split("?")[0] for x in node.select("a[href^='/md5/']")}
        if len(md5s) > 1:
            break
        img = node.select_one("img")
        if img is not None:
            src = img.get("src") or img.get("data-src") or ""
            if src.startswith("http"):
                meta["cover"] = src
            break
    return meta


class AnnaArchiveSource(Source):
    name = "anna"

    def __init__(self, base_url: str | None = None):
        self.base_url = (base_url if base_url is not None else config.ANNA_ARCHIVE_URL).rstrip("/")

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    # -- SSRF helpers (base_url is admin-configured, hence trusted) ----------
    def _is_trusted_url(self, url: str) -> bool:
        if self.base_url and url.startswith(self.base_url):
            return True
        return _is_safe_url(url)

    async def _check_redirect(self, response: httpx.Response) -> None:
        if response.is_redirect:
            location = str(response.headers.get("location", ""))
            if location and not self._is_trusted_url(location):
                raise ValueError(f"Redirect blocked (SSRF): {_redact_url(location)}")

    def _client(self, timeout: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers=BROWSER_HEADERS,
            # Cap the CONNECT phase hard: a dead/blocked mirror (e.g. libgen.is in FR)
            # otherwise hangs ~75s exhausting every A-record before we move on.
            timeout=httpx.Timeout(timeout, connect=8),
            follow_redirects=True,
            event_hooks={"response": [self._check_redirect]},
        )

    # -- search -------------------------------------------------------------
    async def search(self, query: str) -> list[SearchResult]:
        if not self.enabled:
            return []
        url = f"{self.base_url}/search?" + urlencode(
            {"q": query, "lang": "", "content": "book_any", "ext": "epub,pdf,mobi"}
        )
        # Anna sits behind DDoS-Guard's JS challenge — plain HTTP (and even a headless browser)
        # only gets the « Checking your browser » page. A headed Chromium solves it; we wait for a
        # link INSIDE the results list (not just any /md5/ link — the header « recent downloads »
        # ticker renders one instantly, and grabbing the page then yields zero real results).
        html = await browser.fetch(url, wait_selector=".js-aarecord-list-outer a[href^='/md5/']")
        if not html:
            logger.error(f"Anna's Archive search returned nothing (gate not solved?) for {query!r}")
            return []
        return self._parse_search(html)

    def _parse_search(self, html: str) -> list[SearchResult]:
        soup = BeautifulSoup(html, "html.parser")
        seen: dict[str, SearchResult] = {}
        # Only parse the real results list. Anna's page header carries a « recent downloads »
        # ticker (« js-recent-downloads ») full of unrelated md5 links that would otherwise flood
        # the top of the list; the actual hits live under « js-aarecord-list-outer ».
        scope = soup.select(".js-aarecord-list-outer a[href^='/md5/']")
        if not scope:  # markup fallback: take everything except the header ticker
            scope = [a for a in soup.select("a[href^='/md5/']") if not _in_recent_ticker(a)]
        for a in scope:
            href = a.get("href", "")
            md5 = href.split("/md5/")[-1].split("?")[0].strip()
            if not md5 or not _validate_md5(md5):
                continue
            text = a.get_text(" ", strip=True)
            if not text:
                continue
            if md5 in seen:
                if len(text) > len(seen[md5].title):
                    seen[md5].title = text[:120]
                continue
            ext = "epub"
            for e in ("epub", "pdf", "mobi"):
                if e in text.lower():
                    ext = e
                    break
            meta = _extract_card_meta(a)
            seen[md5] = SearchResult(
                source=self.name,
                title=text[:120],
                author=meta["author"],
                ext=_sanitize_ext(meta["ext"] or ext),
                size_bytes=meta["size_bytes"] or _parse_size_from_text(text),
                is_torrent=False,
                year=meta["year"],
                language=meta["language"],
                cover=meta["cover"],
                description=meta["description"],
                ref={"md5": md5},
            )
            if len(seen) >= 60:  # gather generously; search_service dedups + caps at MAX_RESULTS
                break
        return list(seen.values())

    # -- download -----------------------------------------------------------
    async def download(
        self,
        result: SearchResult,
        on_progress: ProgressCallback | None = None,
        max_bytes: int = 0,
    ) -> str:
        md5 = result.ref.get("md5", "")
        ext = _sanitize_ext(result.ext)
        # Anna's own endpoints are uniformly gated: fast_download needs a paid membership
        # (302 → /fast_download_not_member) and slow_download sits behind a DDoS-Guard JS
        # challenge (403) we can't solve. Once the FIRST of either type fails that way, every
        # other partner-index behaves identically — so bail on the whole type instead of
        # grinding through dozens of dead links (was ~2.5 min/book).
        membership_dead = slow_dead = False
        dead_hosts: set[str] = set()  # a mirror host that already failed won't recover mid-run
        links = await self._get_download_links(md5)  # md5 page via headed browser (DDoS-Guard)
        async with self._client(90) as client:
            for url in links:
                low = url.lower()
                is_fast = "/fast_download/" in low
                is_slow = "/slow_download/" in low
                host = urlparse(low).netloc
                if (is_fast and membership_dead) or (is_slow and slow_dead) or host in dead_hosts:
                    continue
                try:
                    if ".onion" in url or not self._is_trusted_url(url):
                        continue
                    logger.info(f"Trying download URL: {_redact_url(url)}")
                    async with client.stream("GET", url) as resp:
                        if resp.status_code != 200:
                            logger.warning(f"URL {_redact_url(url)} returned {resp.status_code}")
                            if is_slow and resp.status_code in (403, 429, 503) and not slow_dead:
                                slow_dead = True
                                logger.info("Anna slow_download gated (DDoS-Guard/rate) → skipping the rest")
                            elif not (is_fast or is_slow) and resp.status_code >= 500:
                                dead_hosts.add(host)  # flaky external mirror; don't retry same host
                            continue
                        ctype = resp.headers.get("content-type", "").split(";")[0].strip()
                        if "text/html" in ctype:
                            real_url = await self._resolve_html_link(resp, url)
                            if real_url:
                                result_path = await self._open_and_stream(
                                    client, real_url, ext, on_progress, max_bytes
                                )
                                if result_path:
                                    return result_path
                            logger.warning(f"URL {_redact_url(url)} was HTML, no real link found")
                            continue
                        path = await stream_to_tempfile(resp, ext, on_progress, max_bytes)
                        if path:
                            logger.info(f"Downloaded from {_redact_url(url)}")
                            return path
                except Exception as e:
                    if is_fast and "not_member" in str(e) and not membership_dead:
                        membership_dead = True
                        logger.info("No Anna membership → skipping the rest of the fast_download links")
                    elif not (is_fast or is_slow) and isinstance(e, httpx.TransportError):
                        dead_hosts.add(host)  # unreachable/timed-out mirror; don't retry same host
                    logger.warning(f"URL {_redact_url(url)} failed: {e}")
            # Last resort for books with NO free libgen mirror (only Anna's gated endpoints):
            # Anna's own slow_download is 403 to httpx (DDoS-Guard), but the HEADED browser passes
            # it and the page reveals a direct partner-CDN file link we can then stream.
            path = await self._slow_download_via_browser(client, md5, ext, on_progress, max_bytes)
            if path:
                return path
        raise RuntimeError(f"All mirrors failed for md5={md5}")

    async def _slow_download_via_browser(
        self, client: httpx.AsyncClient, md5: str, ext: str,
        on_progress: ProgressCallback | None, max_bytes: int,
    ) -> str | None:
        """Open Anna's DDoS-Guard-gated slow_download page in the headed browser and stream the
        partner-CDN file link it reveals. Fails soft (None) — the page is rate-limited for anonymous
        users, so no link may appear; that's fine, it's only reached once every mirror has failed."""
        slow_url = f"{self.base_url}/slow_download/{md5}/0/0"
        html = await browser.fetch(
            slow_url,
            wait_selector="a[href*='.epub'], a[href*='.pdf'], a[href*='.mobi'], a[href*='.azw3']",
            settle=25000,
        )
        if not html:
            return None
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select("a[href]"):
            href = (a.get("href") or "").strip()
            if not re.search(r"\.(epub|pdf|mobi|azw3)(\?|$)", href, re.I):
                continue
            if not href.startswith("http") or ".onion" in href or not self._is_trusted_url(href):
                continue
            try:
                logger.info(f"Trying Anna slow_download partner link: {_redact_url(href)}")
                async with client.stream("GET", href) as resp:
                    if resp.status_code != 200:
                        logger.warning(f"slow_download partner returned {resp.status_code}")
                        continue
                    path = await stream_to_tempfile(resp, ext, on_progress, max_bytes)
                    if path:
                        logger.info(f"Downloaded via Anna slow_download partner for md5={md5}")
                        return path
            except Exception as e:
                logger.warning(f"slow_download partner link failed: {e}")
        return None

    async def available(self, result: SearchResult) -> bool:
        """Kept cheap on purpose (always True). Confirming a live mirror means loading the md5
        page, and that page is behind DDoS-Guard too — it costs a full headed-browser navigation.
        Probing every search result that way would make search unusably slow, so we DON'T pre-filter
        here; the download step already retries across a book's editions and fails honestly if all
        its mirrors are dead."""
        return True

    async def _get_download_links(self, md5: str) -> list[str]:
        try:
            return await self._scrape_download_links(md5)
        except Exception as e:
            logger.warning(f"Could not scrape book page for md5={md5}: {e}")
            return [f"{self.base_url}/slow_download/{md5}/0/0"]

    async def _scrape_download_links(self, md5: str) -> list[str]:
        """Scrape the md5 page for usable download links. That page is behind DDoS-Guard, so it is
        fetched through the headed browser (the shared context reuses the challenge cookie from the
        search, so it rarely re-challenges). RAISES on fetch failure so ``_get_download_links`` can
        fall back to the last-resort slow_download."""
        page_url = f"{self.base_url}/md5/{md5}"
        slow = f"{self.base_url}/slow_download/{md5}/0/0"
        base_host = urlparse(self.base_url).netloc
        html = await browser.fetch(page_url, wait_selector="a[href*='download']")
        if not html:
            raise RuntimeError(f"md5 page not fetched for {md5}")
        soup = BeautifulSoup(html, "html.parser")
        mirrors: list[str] = []
        own: list[str] = []  # Anna's own fast/slow_download endpoints
        seen: set[str] = set()
        for a in soup.select("a[href]"):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:")):
                continue
            full = href if href.startswith("http") else urljoin(f"{self.base_url}/", href)
            if not _is_safe_url(full) or not _is_download_link(full, md5, base_host):
                continue
            low = full.lower()
            is_own = "/fast_download/" in low or "/slow_download/" in low
            # Anna decorates each endpoint with tracking-only query variants
            # (?viewer=1, ?no_redirect=1, ?short=1) that all behave identically —
            # collapse them so we don't try the same dead endpoint 4×.
            key = full.split("?", 1)[0] if is_own else full
            if key in seen:
                continue
            seen.add(key)
            (own if is_own else mirrors).append(key if is_own else full)
        # Good external mirrors first, Anna's membership-gated endpoints last. All
        # partner-indices are gated the same way, so keep only a couple of each as a
        # last resort (the download loop short-circuits once it sees the gate).
        mirrors.sort(key=_link_rank)
        fast = [u for u in own if "/fast_download/" in u.lower()][:2]
        slows = [u for u in own if "/slow_download/" in u.lower()][:2]
        if slow.split("?", 1)[0] not in {u.split("?", 1)[0] for u in slows}:
            slows.append(slow)  # always keep the last-resort slow_download
        links = mirrors + fast + slows
        logger.info(
            f"Found {len(links)} download links for md5={md5} "
            f"({len(mirrors)} mirror, {len(fast) + len(slows)} anna-own)"
        )
        return links

    async def _resolve_html_link(self, resp, source_url: str) -> str | None:
        chunks, size = [], 0
        async for chunk in resp.aiter_bytes(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_HTML_SIZE:
                logger.warning("HTML page too large, skipping")
                break
        html = b"".join(chunks).decode("utf-8", errors="ignore")
        real_url = _extract_download_link(html, source_url)
        if real_url and not _is_safe_url(real_url):
            logger.warning(f"Real link rejected (SSRF): {_redact_url(real_url)}")
            return None
        if real_url:
            logger.info(f"Found real link in HTML: {_redact_url(real_url)}")
        return real_url

    async def _open_and_stream(self, client, url, ext, on_progress, max_bytes) -> str | None:
        try:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return None
                ctype = resp.headers.get("content-type", "").split(";")[0].strip()
                if "text/html" in ctype:
                    return None
                return await stream_to_tempfile(resp, ext, on_progress, max_bytes)
        except Exception as e:
            logger.warning(f"Stream failed for {_redact_url(url)}: {e}")
            return None

    # -- detail card --------------------------------------------------------
    async def details(self, result: SearchResult) -> dict:
        """Fetch the book page for a fuller description + cover (for the detail card)."""
        md5 = result.ref.get("md5", "")
        if not self.enabled or not md5:
            return {}
        out: dict = {}
        try:
            # md5 page is DDoS-Guard-gated → fetch via the headed browser (cookie reused from the
            # search, so this is fast and doesn't re-challenge). Best-effort: the card works without it.
            html = await browser.fetch(f"{self.base_url}/md5/{md5}", wait_selector="a[href*='download']")
            if not html:
                return {}
            soup = BeautifulSoup(html, "html.parser")
            m = soup.find("meta", attrs={"name": "description"})
            if m and m.get("content"):
                # content is "Author\n\nDescription\n\nPublisher" — keep the longest chunk.
                chunks = [c.strip() for c in str(m["content"]).split("\n") if c.strip()]
                if chunks:
                    out["description"] = max(chunks, key=len)[:800]
            og = soup.find("meta", attrs={"property": "og:image"})
            if og and str(og.get("content", "")).startswith("http"):
                out["cover"] = str(og["content"])
        except Exception as e:
            logger.warning(f"Anna details failed for md5={md5}: {e}")
        return out
