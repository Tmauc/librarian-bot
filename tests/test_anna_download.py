"""Anna download loop: it must FAIL FAST on membership/DDoS-gated books instead of
grinding through every partner-index × tracking-query variant (was ~2.5 min/book).

Regression guard for the annas-archive.gl reality: fast_download 302s to
/fast_download_not_member (no membership) and slow_download 403s behind DDoS-Guard —
so once the first of each type fails that way, the rest are skipped.
"""

import asyncio

import pytest

from librarian.core.models import SearchResult
from librarian.sources import anna

MD5 = "a" * 32


def _page_html() -> str:
    # What Anna's md5 page really looks like: 28 fast partner-indices, each decorated
    # with 4 tracking-query variants, plus 8 slow indices. All gated, all useless.
    parts = []
    for i in range(28):
        for q in ("", "?viewer=1", "?no_redirect=1", "?short=1"):
            parts.append(f'<a href="/fast_download/{MD5}/0/{i}{q}">f</a>')
    for i in range(8):
        parts.append(f'<a href="/slow_download/{MD5}/0/{i}">s</a>')
    return "<html><body>" + "".join(parts) + "</body></html>"


class _Resp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


class _StreamCtx:
    def __init__(self, url, attempts):
        self.url = url
        self._attempts = attempts
        self.status_code = 200
        self.headers = {}

    async def __aenter__(self):
        self._attempts.append(self.url)
        if "/fast_download/" in self.url:  # no membership → SSRF-blocked redirect
            raise ValueError("Redirect blocked (SSRF): /fast_download_not_member")
        if "/slow_download/" in self.url:  # DDoS-Guard
            self.status_code = 403
        return self

    async def __aexit__(self, *a):
        return False


class _FakeClient:
    def __init__(self, attempts):
        self._attempts = attempts

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, *a, **k):
        return _Resp(_page_html())

    def stream(self, method, url, *a, **k):
        return _StreamCtx(url, self._attempts)


def _patch_browser(monkeypatch, html):
    """The md5 page / search page are fetched through the headed browser (DDoS-Guard) — stub it."""
    async def fake_fetch(url, wait_selector=None, **kw):
        return html
    monkeypatch.setattr(anna.browser, "fetch", fake_fetch)


def test_get_download_links_collapses_variants_and_caps(monkeypatch):
    monkeypatch.setattr(anna, "_is_safe_url", lambda u: True)
    _patch_browser(monkeypatch, _page_html())
    src = anna.AnnaArchiveSource("https://annas-archive.gl")
    links = asyncio.run(src._get_download_links(MD5))
    fast = [u for u in links if "/fast_download/" in u]
    slow = [u for u in links if "/slow_download/" in u]
    assert len(fast) <= 2  # 112 variants collapsed + capped
    assert len(slow) <= 3  # 8 indices capped (+ the appended last-resort)
    assert all("?" not in u for u in fast + slow)  # tracking-query variants stripped


def test_get_download_links_falls_back_to_slow_when_browser_returns_nothing(monkeypatch):
    # A gate not solved (browser returns None) must not crash: fall back to the slow_download URL.
    async def none_fetch(url, wait_selector=None, **kw):
        return None
    monkeypatch.setattr(anna.browser, "fetch", none_fetch)
    src = anna.AnnaArchiveSource("https://annas-archive.gl")
    links = asyncio.run(src._get_download_links(MD5))
    assert links == [f"https://annas-archive.gl/slow_download/{MD5}/0/0"]


def test_available_is_cheap_true():
    # Pre-filtering is disabled for Anna: confirming a mirror costs a full headed-browser load.
    src = anna.AnnaArchiveSource("https://annas-archive.gl")
    assert asyncio.run(src.available(SearchResult("anna", "x", "epub", ref={"md5": MD5}))) is True


def test_search_parses_md5_results_from_browser_html(monkeypatch):
    html = f'<html><body><a href="/md5/{MD5}">Dune (epub)</a></body></html>'
    _patch_browser(monkeypatch, html)
    src = anna.AnnaArchiveSource("https://annas-archive.gl")
    res = asyncio.run(src.search("dune"))
    assert len(res) == 1 and res[0].ref["md5"] == MD5


def test_search_ignores_recent_downloads_ticker(monkeypatch):
    # Anna's header « recent downloads » ticker is full of unrelated md5 links — they must not
    # flood the results. Only links under the real results list (js-aarecord-list-outer) count.
    md_a, md_b = "a" * 32, "b" * 32
    html = (
        f'<div class="js-recent-downloads"><a href="/md5/{md_a}">Unrelated ticker book (epub)</a></div>'
        f'<div class="js-aarecord-list-outer"><a href="/md5/{md_b}">Le Seigneur des Anneaux (epub)</a></div>'
    )
    _patch_browser(monkeypatch, html)
    src = anna.AnnaArchiveSource("https://annas-archive.gl")
    md5s = {r.ref["md5"] for r in asyncio.run(src.search("seigneur des anneaux"))}
    assert md_b in md5s and md_a not in md5s


def test_search_returns_empty_when_gate_not_solved(monkeypatch):
    async def none_fetch(url, wait_selector=None, **kw):
        return None
    monkeypatch.setattr(anna.browser, "fetch", none_fetch)
    src = anna.AnnaArchiveSource("https://annas-archive.gl")
    assert asyncio.run(src.search("dune")) == []


def test_download_short_circuits_gated_endpoints(monkeypatch):
    monkeypatch.setattr(anna, "_is_safe_url", lambda u: True)
    _patch_browser(monkeypatch, _page_html())  # md5 page (browser) yields only gated endpoints
    attempts: list[str] = []
    src = anna.AnnaArchiveSource("https://annas-archive.gl")
    monkeypatch.setattr(src, "_client", lambda timeout: _FakeClient(attempts))

    with pytest.raises(RuntimeError, match="All mirrors failed"):
        asyncio.run(src.download(SearchResult("anna", "x", "epub", ref={"md5": MD5})))

    # The first not-member fast and the first 403 slow are enough; the rest are skipped.
    assert sum("/fast_download/" in u for u in attempts) == 1
    assert sum("/slow_download/" in u for u in attempts) == 1
