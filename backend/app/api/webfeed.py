"""Web feed builder: POST /api/webfeed/preview {url, selector?}.

Fetches a page the user pasted, and returns what a type=web source built
from it would ingest — the auto-detected candidate link groups (plus the
user's own selector, when given), the page's advertised RSS/Atom feeds,
and its title. Subscribing is then just POST /api/sources with
`type: web` and the chosen selector; nothing here writes.

Signed-in only: this makes the server fetch an arbitrary URL, so anonymous
visitors of the public demo must not be able to drive it. Every hop is
also SSRF-checked (app/netsafety.py), same as the image proxy.
"""
from __future__ import annotations

import asyncio
from urllib.parse import urlsplit, urlunsplit

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.api._common import AnonymousUserError, require_user_id
from app.connectors.rss import FeedParseError, parse_feed
from app.connectors.webpage import (
    extract_candidates,
    extract_with_selector,
    find_feed_links,
    page_title,
)
from app.ingest.dedup import canonicalize_url
from app.netsafety import FetchTooLarge, SsrfBlocked, safe_get

_PREVIEW_ITEMS = 10  # items shown per candidate — the full count is reported separately
_PREVIEW_CANDIDATES = 10  # enough to surface distinct sections on multi-section homepages


def _normalize_url(raw: str) -> str:
    raw = raw.strip()
    if "://" not in raw:
        raw = "https://" + raw
    return raw


def _is_feed(content_type: str, body: bytes) -> bool:
    if not any(t in content_type for t in ("xml", "rss", "atom")):
        return False
    try:
        parse_feed(body)
    except FeedParseError:
        return False
    return True


def _candidate_json(selector: str, entries, custom: bool = False, label: str | None = None) -> dict:
    return {
        "selector": selector,
        "custom": custom,
        "label": label,
        "count": len(entries),
        "items": [
            {
                "title": e.title,
                "url": e.url,
                "published_at": e.published_at,
                "summary": e.summary,
            }
            for e in entries[:_PREVIEW_ITEMS]
        ],
    }


def _parent_listing_url(url: str) -> str | None:
    """When the user pasted an individual article URL (e.g.
    `https://site/blog/more.asp?name=xilei&id=197288` or
    `https://site/blog/some-post`), return its parent directory URL
    (`https://site/blog/`). Returns None for root or single-segment paths
    without a query string so normal listing URLs like `/blog` don't trigger
    an extra fetch."""
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) < 2 and not parts.query:
        return None
    parent_path = "/" + "/".join(segments[:-1]) + ("/" if len(segments) > 1 else "")
    parent = urlunsplit((parts.scheme, parts.netloc, parent_path, "", ""))
    return parent if canonicalize_url(parent) != canonicalize_url(url) else None


def _prioritize_matching_article(candidates, article_url: str):
    """When we fell back from an article URL to its parent listing page, put
    the candidate that contains that article first — preferring a focused,
    labeled section over an unlabelled whole-page list."""
    target = canonicalize_url(article_url)

    def rank(item):
        idx, cand = item
        contains = any(canonicalize_url(e.url) == target for e in cand.entries)
        if not contains:
            return (2, idx)
        return (0 if cand.label else 1, idx)

    return [cand for _, cand in sorted(enumerate(candidates), key=rank)]


def build_preview(url: str, selector: str | None) -> dict:
    """Blocking: fetch + extract. Raises PreviewError with a user-facing
    message for every expected failure."""
    try:
        fetched = safe_get(url)
    except SsrfBlocked:
        raise PreviewError("That address can't be fetched — only public websites are allowed.")
    except FetchTooLarge as exc:
        raise PreviewError(f"Couldn't load the page: {exc}.")
    except httpx.HTTPError as exc:
        raise PreviewError(f"Couldn't load the page: {exc.__class__.__name__}: {exc}")

    if fetched.status != 200:
        raise PreviewError(f"The site responded with HTTP {fetched.status}.")

    if _is_feed(fetched.content_type.lower(), fetched.body):
        return {
            "final_url": fetched.url,
            "page_title": "",
            "feed_links": [fetched.url],
            "candidates": [],
        }

    content_type = fetched.content_type.lower()
    if content_type and "html" not in content_type:
        raise PreviewError(f"That URL isn't a web page (it's {content_type.split(';')[0]}).")

    auto_candidates = extract_candidates(
        fetched.body, fetched.url, limit=_PREVIEW_CANDIDATES, content_type=fetched.content_type
    )
    feed_links = find_feed_links(fetched.body, fetched.url, content_type=fetched.content_type)
    resolved = fetched

    # If the user pasted an individual article URL (not a listing page), try
    # its parent directory and promote whichever section contains that article.
    # Run even if the article advertises an RSS <link>: the user may be here
    # precisely because that feed is broken or teaser-only.
    if not selector and not auto_candidates:
        parent_url = _parent_listing_url(fetched.url)
        if parent_url:
            try:
                parent_fetch = safe_get(parent_url)
            except (SsrfBlocked, FetchTooLarge, httpx.HTTPError):
                parent_fetch = None
            if parent_fetch and parent_fetch.status == 200 and "html" in (parent_fetch.content_type.lower() or "html"):
                parent_candidates = extract_candidates(
                    parent_fetch.body,
                    parent_fetch.url,
                    limit=_PREVIEW_CANDIDATES,
                    content_type=parent_fetch.content_type,
                )
                parent_feeds = find_feed_links(
                    parent_fetch.body, parent_fetch.url, content_type=parent_fetch.content_type
                )
                if parent_candidates:
                    resolved = parent_fetch
                    auto_candidates = _prioritize_matching_article(parent_candidates, fetched.url)
                    feed_links = parent_feeds or feed_links
                elif parent_feeds and not feed_links:
                    resolved = parent_fetch
                    feed_links = parent_feeds

    candidates = []
    if selector:
        candidates.append(
            _candidate_json(
                selector,
                extract_with_selector(resolved.body, resolved.url, selector, content_type=resolved.content_type),
                custom=True,
            )
        )
    for candidate in auto_candidates:
        if candidate.selector != selector:
            candidates.append(_candidate_json(candidate.selector, candidate.entries, label=candidate.label))

    return {
        "final_url": resolved.url,
        "page_title": page_title(resolved.body, content_type=resolved.content_type),
        "feed_links": feed_links,
        "candidates": candidates,
    }


class PreviewError(Exception):
    pass


async def preview(request: Request) -> JSONResponse:
    try:
        require_user_id(request)
    except AnonymousUserError:
        return JSONResponse({"error": "not authenticated"}, status_code=401)

    try:
        body = await request.json()
    except ValueError:
        body = {}
    raw_url = (body.get("url") or "").strip() if isinstance(body, dict) else ""
    if not raw_url:
        return JSONResponse({"error": "url is required"}, status_code=400)
    selector = (body.get("selector") or "").strip() or None

    try:
        result = await asyncio.to_thread(build_preview, _normalize_url(raw_url), selector)
    except PreviewError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(result)
