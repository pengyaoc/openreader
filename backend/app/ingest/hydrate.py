"""Full-text hydration (design doc Part 2).

Two entry points:
  hydrate_article  — synchronous, one article, backs GET /api/articles/:id's
                      passive on-open hydration. A stored hydrated_at
                      short-circuits every later call; a failure is retried
                      on a backoff (see retry_due) up to _MAX_ATTEMPTS.
  hydrate_pending   — batch, run after a refresh so most articles are
                      already hydrated by the time a user opens them,
                      instead of paying a live ~5s fetch inline on GET.
                      POST /api/refresh starts it via hydrate_in_background
                      so the response doesn't wait for it.
"""
from __future__ import annotations

import concurrent.futures
import logging
import re
import sqlite3
import threading
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable

import httpx

from app.connectors.encoding import decode_html
from app.connectors.http_fetch import USER_AGENT
from app.db import connect
from app.ingest.extract import extract_published_at, extract_readable
from app.ingest.textutil import EXCERPT_LIMIT, plain_text_excerpt, proxy_image_urls

_SUBSTANTIAL_LEN = 600

# Feeds like The Verge's send a ~150-word teaser that ends "… Read the full
# story at The Verge.", about 1,700 characters of HTML: over
# _SUBSTANTIAL_LEN, so it used to count as the article. Content this short
# (as text) that ends in a read-more line is a teaser and still gets fetched.
_TEASER_TEXT_LEN = 2000
# SQL pre-filter for the batch: HTML longer than this can't hold a teaser
# under _TEASER_TEXT_LEN of text worth checking in Python.
_TEASER_SCAN_LEN = 8000
_TEASER_TAIL = re.compile(
    r"(?i)(read the (full|rest of the) (story|article|post)|continue reading|keep reading|read more)\b[^.!?]{0,80}[.!?]?\s*$"
)
_TAG = re.compile(r"<[^>]+>")


def needs_full_text(content_html: str | None) -> bool:
    """Whether the feed's stored content is too little to be the article:
    empty, under _SUBSTANTIAL_LEN of HTML, or a short teaser ending in a
    read-more line."""
    if not content_html or len(content_html) < _SUBSTANTIAL_LEN:
        return True
    if len(content_html) > _TEASER_SCAN_LEN:
        return False
    text = " ".join(_TAG.sub(" ", content_html).split())
    return len(text) < _TEASER_TEXT_LEN and bool(_TEASER_TAIL.search(text))


Fetcher = Callable[[str, float], str]

# Same reasoning as refresh.py's _RSS_FETCH_CONCURRENCY: bounded overlap of
# per-host network latency, not an unbounded fan-out. Raised from 6 to 10 on
# 2026-10-17: the benchmark's first refresh spent 4.7s of its 5.2s here, in
# ~17 waves of 6. Full-text sources are mostly link aggregators whose
# articles are spread across many hosts, so this rarely means 10 requests
# to one site.
_HYDRATE_CONCURRENCY = 10

# Cap per refresh so a first refresh against a large backlog (e.g. importing
# an OPML with years of unread articles) doesn't turn one refresh into an
# unbounded batch of HTTP fetches. Anything left over gets picked up by the
# next refresh, or lazily on open same as before this change.
_HYDRATE_BATCH_LIMIT = 100


# Retries, 2026-12-26. hydrate_failed_at used to mean "never try again",
# so one timeout or a page fetched seconds before the site had finished
# publishing it left the article empty for good. It's now the time of the
# last failed attempt; the next one is due after _RETRY_BACKOFF[n - 1]
# following the n-th failure, and after _MAX_ATTEMPTS failures it stops.
_MAX_ATTEMPTS = 4
_RETRY_BACKOFF = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=6))

_log = logging.getLogger("reader.hydrate")


def _failed_attempts(hydrate_failed_at: str | None, attempts: int | None) -> int:
    """Failures so far. A row that failed before hydrate_attempts existed
    has a hydrate_failed_at but a count of 0, and counts as one failure."""
    if hydrate_failed_at is None:
        return attempts or 0
    return max(attempts or 0, 1)


def retry_due(hydrate_failed_at: str | None, attempts: int | None, now: datetime | None = None) -> bool:
    """Whether an unhydrated article may be fetched now: it has never
    failed, or its last failure's backoff has passed and it has attempts
    left."""
    if hydrate_failed_at is None:
        return True
    failures = _failed_attempts(hydrate_failed_at, attempts)
    if failures >= _MAX_ATTEMPTS:
        return False
    try:
        failed_at = datetime.fromisoformat(hydrate_failed_at)
    except ValueError:
        return True
    if failed_at.tzinfo is None:
        failed_at = failed_at.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - failed_at >= _RETRY_BACKOFF[failures - 1]


def _record_result(
    conn: sqlite3.Connection,
    article_id: int,
    attempts: int,
    hydrate_failed_at: str | None,
    extracted: str,
    page_date: str | None,
) -> bool:
    """Writes one fetch's outcome. Guarded on the hydrate_attempts value
    read before fetching: if an on-open fetch and a batch fetch raced, the
    first result written stays and the stale one is dropped. Returns
    whether this write landed."""
    now = datetime.now(UTC).isoformat()
    next_attempts = _failed_attempts(hydrate_failed_at, attempts) + 1
    guard = "WHERE id = ? AND hydrated_at IS NULL AND hydrate_attempts = ?"
    if extracted:
        excerpt = plain_text_excerpt(extracted, limit=EXCERPT_LIMIT)
        if page_date:
            cur = conn.execute(
                f"""UPDATE articles SET content_html = ?, excerpt = ?, hydrated_at = ?, published_at = ?,
                       hydrate_attempts = ? {guard}""",
                (extracted, excerpt, now, page_date, next_attempts, article_id, attempts),
            )
        else:
            cur = conn.execute(
                f"""UPDATE articles SET content_html = ?, excerpt = ?, hydrated_at = ?,
                       hydrate_attempts = ? {guard}""",
                (extracted, excerpt, now, next_attempts, article_id, attempts),
            )
    else:
        cur = conn.execute(
            f"UPDATE articles SET hydrate_failed_at = ?, hydrate_attempts = ? {guard}",
            (now, next_attempts, article_id, attempts),
        )
        if cur.rowcount:
            if next_attempts >= _MAX_ATTEMPTS:
                _log.warning("HYDRATE article %s: giving up after %d attempts", article_id, next_attempts)
            else:
                _log.warning(
                    "HYDRATE article %s: attempt %d failed, retrying in %s",
                    article_id, next_attempts, _RETRY_BACKOFF[next_attempts - 1],
                )
    conn.commit()
    return bool(cur.rowcount)


_shared_client: httpx.Client | None = None
_shared_client_lock = threading.Lock()


def _decode_response(resp) -> str:
    content = getattr(resp, "content", None)
    if isinstance(content, (bytes, bytearray)):
        headers = getattr(resp, "headers", None) or {}
        return decode_html(bytes(content), headers.get("Content-Type", ""))
    return resp.text


def _default_fetcher(url: str, timeout: float) -> str:
    """The on-open fetch's fetcher. One pooled client for the process
    (httpx.Client is thread-safe), so opening several articles from the
    same site reuses a connection instead of a new TCP+TLS handshake
    each time."""
    global _shared_client
    with _shared_client_lock:
        if _shared_client is None:
            _shared_client = httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        client = _shared_client
    resp = client.get(url, timeout=timeout)
    resp.raise_for_status()
    return _decode_response(resp)


def _client_fetcher(client: httpx.Client) -> Fetcher:
    """Batch counterpart to _default_fetcher: shares one connection pool
    across the batch, so articles on the same host reuse a connection
    instead of each paying its own TCP+TLS handshake."""

    def fetch(url: str, timeout: float) -> str:
        resp = client.get(url, timeout=timeout)
        resp.raise_for_status()
        return _decode_response(resp)

    return fetch


def _fetch_and_extract_with_date(
    url: str,
    timeout: float,
    fetcher: Fetcher | None = None,
    content_selector: str | None = None,
    *,
    want_date: bool = False,
) -> tuple[str, str | None]:
    """Pure network + parsing step, no DB — safe to run concurrently across a
    thread pool. Returns ("", None) on any failure. Extracts the page's publish
    date only when the article has no authoritative date yet."""
    if fetch_and_extract is not _default_fetch_and_extract:
        return fetch_and_extract(url, timeout, fetcher, content_selector), None
    fetcher = fetcher or _default_fetcher
    try:
        page_html = fetcher(url, timeout)
        extracted = proxy_image_urls(
            extract_readable(page_html, base_url=url, content_selector=content_selector)
        )
        if not extracted:
            _log.warning("HYDRATE no content extracted from %s (selector=%r)", url, content_selector)
            return "", None
        published_at = extract_published_at(page_html, base_url=url) if want_date else None
        return extracted, published_at
    except Exception as exc:  # noqa: BLE001 — any failure falls back to the excerpt
        _log.warning("HYDRATE fetch failed for %s: %s: %s", url, type(exc).__name__, exc)
        return "", None


def fetch_and_extract(
    url: str, timeout: float, fetcher: Fetcher | None = None, content_selector: str | None = None
) -> str:
    """Pure network + parsing step, no DB — the part of hydration that's
    safe to run concurrently across a thread pool. Returns "" (never
    raises) on any failure, mirroring hydrate_article's existing
    any-exception-falls-back-to-excerpt behavior."""
    extracted, _ = _fetch_and_extract_with_date(url, timeout, fetcher, content_selector)
    return extracted


_default_fetch_and_extract = fetch_and_extract


def hydrate_article(
    conn: sqlite3.Connection,
    article_id: int,
    fetch_full_text: bool,
    fetcher: Fetcher | None = None,
    timeout: float = 5.0,
    content_selector: str | None = None,
) -> dict:
    """Returns {"content_html": str} — either the existing/hydrated content,
    or "" to signal the caller should fall back to the stored excerpt."""
    row = conn.execute(
        """SELECT url, content_html, hydrated_at, hydrate_failed_at, hydrate_attempts, published_at, fetched_at
           FROM articles WHERE id = ?""",
        (article_id,),
    ).fetchone()
    if row is None:
        return {"content_html": ""}

    url, content_html, hydrated_at, hydrate_failed_at, attempts, published_at, fetched_at = row

    if hydrated_at is not None or not retry_due(hydrate_failed_at, attempts):
        return {"content_html": content_html or ""}

    if not needs_full_text(content_html):
        return {"content_html": content_html}

    if not fetch_full_text or not url:
        return {"content_html": content_html or ""}

    want_date = published_at is None or (fetched_at is not None and published_at == fetched_at)
    extracted, page_date = _fetch_and_extract_with_date(
        url, timeout, fetcher, content_selector, want_date=want_date
    )

    if _record_result(conn, article_id, attempts, hydrate_failed_at, extracted, page_date if want_date else None):
        return {"content_html": extracted}

    # Batch hydration or another open settled the row while we fetched.
    winner = conn.execute(
        "SELECT content_html FROM articles WHERE id = ? AND hydrated_at IS NOT NULL", (article_id,)
    ).fetchone()
    return {"content_html": (winner[0] or "") if winner else ""}


def hydrate_pending(
    conn: sqlite3.Connection,
    source_fetch_full_text: dict[str, bool],
    limit: int = _HYDRATE_BATCH_LIMIT,
    timeout: float = 5.0,
    fetcher: Fetcher | None = None,
    content_selectors: dict[str, str] | None = None,
) -> int:
    """Batch counterpart to hydrate_article, called at the end of a refresh
    so article bodies are usually already in SQLite by the time a user
    opens them — GET /api/articles/:id's hydrate_article call then just
    short-circuits on hydrated_at (an indexed row read) instead of doing a
    live fetch inline on the read path.

    source_fetch_full_text maps source key -> whether that source wants
    full-text hydration (same fetch_full_text resolution GET .../:id uses:
    per-source config falling back to config.defaults.fetch_full_text).
    Sources not in the map, or mapped to False, are skipped entirely.

    content_selectors maps source key -> that source's content_selector,
    for the sources that have one.

    Returns the number of articles successfully hydrated (failures and
    skips aren't counted).
    """
    content_selectors = content_selectors or {}
    eligible_keys = [k for k, v in source_fetch_full_text.items() if v]
    if not eligible_keys:
        return 0

    if fetcher is None:
        client = httpx.Client(
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
            limits=httpx.Limits(max_connections=_HYDRATE_CONCURRENCY),
        )
        with client:
            return hydrate_pending(
                conn,
                source_fetch_full_text,
                limit=limit,
                timeout=timeout,
                fetcher=_client_fetcher(client),
                content_selectors=content_selectors,
            )

    placeholders = ", ".join("?" for _ in eligible_keys)
    rows = conn.execute(
        f"""
        SELECT a.id, a.url, a.content_html, s.key, a.published_at, a.fetched_at,
               a.hydrate_failed_at, a.hydrate_attempts
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE a.origin = 'feed'
          AND a.hydrated_at IS NULL
          AND a.hydrate_attempts < ?
          AND (a.content_html IS NULL OR length(a.content_html) < ?)
          AND s.key IN ({placeholders})
        ORDER BY a.published_at DESC
        """,
        [_MAX_ATTEMPTS, _TEASER_SCAN_LEN, *eligible_keys],
    ).fetchall()
    now = datetime.now(UTC)
    rows = [
        (i, u, k, pub is None or (fetched is not None and pub == fetched), failed_at, attempts)
        for i, u, html, k, pub, fetched, failed_at, attempts in rows
        if needs_full_text(html) and retry_due(failed_at, attempts, now)
    ][:limit]
    if not rows:
        return 0

    # Network+parse fan-out happens off the calling connection entirely —
    # _fetch_and_extract_with_date is pure, and every write happens here on the
    # calling thread, avoiding any cross-thread sqlite3 connection use.
    # Each result is written as soon as its fetch finishes rather than after
    # the whole batch (2026-10-27): a batch is up to 100 fetches with 5s
    # timeouts, and until an article's row was written, opening it fell
    # back to a second, inline fetch that the reader had to wait for.
    hydrated = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=_HYDRATE_CONCURRENCY) as pool:
        futures = {
            pool.submit(
                _fetch_and_extract_with_date,
                url,
                timeout,
                fetcher,
                content_selectors.get(key),
                want_date=want_date,
            ): (article_id, want_date, failed_at, attempts)
            for article_id, url, key, want_date, failed_at, attempts in rows
            if url
        }
        for fut in concurrent.futures.as_completed(futures):
            article_id, want_date, failed_at, attempts = futures[fut]
            extracted, page_date = fut.result()
            # An on-open fetch may have settled this article while its
            # batch fetch was in flight; _record_result's guard keeps the
            # first result written.
            landed = _record_result(
                conn, article_id, attempts, failed_at, extracted, page_date if want_date else None
            )
            hydrated += bool(extracted) and landed
    return hydrated


# Single-flight state for hydrate_in_background. A refresh that arrives
# while a previous refresh's hydration is still running doesn't start a
# second batch, which could fetch the same articles twice. It queues its
# scope, and the running batch does one more pass when it's done.
_background_lock = threading.Lock()
_background_running = False
_background_queued: dict[str, bool] | None = None
# Each source's content_selector, from the latest call. Config, not scope:
# the newest values win rather than being merged.
_background_selectors: dict[str, str] = {}


def hydrate_in_background(
    db_path: str | Path,
    source_fetch_full_text: dict[str, bool],
    content_selectors: dict[str, str] | None = None,
) -> None:
    """Runs hydrate_pending on a daemon thread with its own connection and
    returns at once. Used by POST /api/refresh (2026-10-17) so the response,
    and the new articles in the list, don't wait on up to 100 page fetches.
    Failed fetches are retried by later batches on a backoff (retry_due). One opened before its batch
    reaches it falls back to the lazy on-open fetch in GET
    /api/articles/:id, as before batch hydration existed.

    Triggered by a refresh: the Refresh button or the auto-refresh timer
    (app/autorefresh.py).
    If the process stops mid-batch nothing is lost: hydrate_pending writes
    each article as it finishes, and the next refresh picks up the ones it
    hadn't reached."""
    global _background_running, _background_queued, _background_selectors
    if not any(source_fetch_full_text.values()):
        return
    with _background_lock:
        _background_selectors = dict(content_selectors or {})
        if _background_running:
            queued = _background_queued or {}
            _background_queued = {
                k: queued.get(k, False) or source_fetch_full_text.get(k, False)
                for k in queued.keys() | source_fetch_full_text.keys()
            }
            return
        _background_running = True

    threading.Thread(
        target=_run_background_hydration,
        args=(db_path, source_fetch_full_text),
        name="hydrate",
        daemon=True,
    ).start()


def _run_background_hydration(db_path: str | Path, scope: dict[str, bool]) -> None:
    global _background_running, _background_queued
    while True:
        try:
            conn = connect(db_path)
            try:
                with _background_lock:
                    selectors = _background_selectors
                hydrate_pending(conn, scope, content_selectors=selectors)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 — a background batch must not die silently
            traceback.print_exc()
        with _background_lock:
            if _background_queued is None:
                _background_running = False
                return
            scope, _background_queued = _background_queued, None
