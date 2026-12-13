"""Synchronous refresh loop: the only ingest path in v1. No scheduler, no
background polling. Returns a per-source report so filter rules are easy
to tune interactively (design doc Part 2).

RSS sources are fetched concurrently (see _start_rss_fetches) — found live,
2026-08-13: 9 sequential RSS fetches took ~7.7s with no single dominant
outlier, just ordinary per-host TLS+network latency summed one at a time.
IMAP stays sequential over one shared connection — see
_refresh_imap_sequential for why.
"""
from __future__ import annotations

import concurrent.futures
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from typing import Callable

import httpx

from app.config import Config, Source, compile_rule
from app.connectors import imap as imap_connector
from app.connectors.base import NormalizedEntry
from app.connectors.http_fetch import FetchResult, conditional_get
from app.connectors.rss import FeedParseError, parse_feed
from app.connectors.webpage import MAX_ITEMS as WEB_MAX_ITEMS, extract_candidates, extract_with_selector
from app.ingest.dedup import canonicalize_url, content_hash
from app.ingest.hydrate import hydrate_pending
from app.ingest.rules import RawArticle, evaluate_rules
from app.ingest.textutil import (
    EXCERPT_LIMIT,
    plain_text_excerpt,
    proxy_image_urls,
    tighten_newsletter_whitespace,
)

Fetcher = Callable[[Source, str | None, str | None], FetchResult]
ImapSearchFn = Callable[..., list[str]]
ImapFetchFn = Callable[[object, str], bytes]
ImapConnectFn = Callable[[], object]

# Bounded pool for the RSS fetch phase. Sized so a typical config's feeds
# (9-14 here, almost all on distinct hosts) go out in a single wave: at 6,
# a 9-feed refresh ran as two waves, so a slow feed in the second wave
# (xilei alone is ~4.4s from the VM) stacked on top of the first wave's
# slowest instead of overlapping it. Still bounded, so a large OPML import
# doesn't open hundreds of simultaneous connections out of one process.
_RSS_FETCH_CONCURRENCY = 16


def _default_fetcher(client: httpx.Client) -> Fetcher:
    def fetch(source: Source, etag: str | None, last_modified: str | None) -> FetchResult:
        return conditional_get(client, source.url, etag, last_modified)

    return fetch


def get_or_create_source(conn: sqlite3.Connection, source: Source) -> tuple[int, str | None, str | None]:
    row = conn.execute(
        "SELECT id, etag, last_modified FROM sources WHERE key = ?", (source.key,)
    ).fetchone()
    if row:
        return row[0], row[1], row[2]

    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES (?, ?, ?, ?, ?)",
        (source.key, source.type, source.title, source.folder, source.url),
    )
    conn.commit()
    source_id = conn.execute("SELECT id FROM sources WHERE key = ?", (source.key,)).fetchone()[0]
    return source_id, None, None


def sync_sources(conn: sqlite3.Connection, config: Config) -> int:
    """Makes sure every configured source has a `sources` row, so it shows in
    the sidebar/Settings list right away — even with zero articles. Those
    lists read the DB, and a row otherwise appears only on the source's
    first refresh (or via the Add-source UI), which left a source added by
    hand-editing feeds.yaml invisible until someone pressed Refresh (found
    2026-09-28). Insert-only, like get_or_create_source; returns how many
    rows were created."""
    existing = {row[0] for row in conn.execute("SELECT key FROM sources")}
    created = 0
    for source in config.sources:
        if source.key not in existing:
            get_or_create_source(conn, source)
            created += 1
    return created


def _entry_to_raw_article(entry: NormalizedEntry) -> RawArticle:
    return RawArticle(
        title=entry.title,
        summary=entry.summary,
        content=entry.content_html,
        author=entry.author,
        url=entry.url,
    )


def _already_stored(conn: sqlite3.Connection, source_id: int, entry: NormalizedEntry) -> bool:
    """The dedup check (see _persist_entry for why both keys). Two point
    lookups rather than one `guid = ? OR content_hash = ?`: SQLite planned
    the OR as a range scan over every stored article of the source, once
    per feed entry on every refresh (2026-10-27)."""
    if conn.execute(
        "SELECT 1 FROM articles WHERE source_id = ? AND guid = ?", (source_id, entry.guid)
    ).fetchone():
        return True
    if not entry.url:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM articles WHERE content_hash = ? AND source_id = ?",
            (content_hash(entry.url, entry.title), source_id),
        ).fetchone()
        is not None
    )


_REPAIR_MARKERS = (
    "twitter-embed",
    "embedded-post",
    "<iframe",
    "wp-smiley",
    "images/core/emoji/",
    "twemoji",
)


def _repair_stored_body(conn: sqlite3.Connection, source_id: int, entry: NormalizedEntry) -> None:
    """Rebuilds the stored body of an already-ingested feed entry that
    carries embeds or CMS emoji images, if processing it today gives a
    different result.
    - Bodies ingested before 2026-12-03 had Substack's tweet JSON leaking
      into the text (rss.py decoded &quot; inside attributes) and no
      tweet/post/YouTube rewrite.
    - Bodies ingested before 2026-12-05 kept WordPress `wp-smiley` / Twemoji
      72x72 PNGs as full-width block images instead of inline emoji text.
    Refresh otherwise never revisits a stored row. Hydrated rows are left
    alone: their body came from the page."""
    raw_content = entry.content_html or entry.summary
    if not raw_content or not any(m in raw_content for m in _REPAIR_MARKERS):
        return
    row = conn.execute(
        "SELECT id, content_html FROM articles WHERE source_id = ? AND guid = ? AND hydrated_at IS NULL",
        (source_id, entry.guid),
    ).fetchone()
    if row is None:
        return
    content_html = proxy_image_urls(raw_content)
    if content_html != row[1]:
        conn.execute(
            "UPDATE articles SET content_html = ?, excerpt = ? WHERE id = ?",
            (content_html, plain_text_excerpt(raw_content, limit=EXCERPT_LIMIT), row[0]),
        )


def _persist_entry(
    conn: sqlite3.Connection,
    source_id: int,
    entry: NormalizedEntry,
    matched_rule,
    origin: str = "feed",
    fallback_published_at: str | None = None,
) -> bool:
    """Returns True if a new row was inserted, False if it already existed.

    Dedups on guid first, then content_hash (canonicalize_url(entry.url) +
    normalized title). guid alone isn't as stable as a feed's own <id>/
    <guid> is supposed to be — simonwillison.net's Atom feed started
    appending a #atom-everything fragment to entry ids that previously had
    none, partway through this app's lifetime, minting a "new" guid for
    every already-ingested post on the next refresh and duplicating ~30
    articles (found 2026-08-13 from a live duplicate-articles report).
    content_hash is built from a URL that's already had its fragment (and
    tracking params) stripped by canonicalize_url(), so it survives
    exactly this kind of superficial id drift where guid doesn't. The
    content_hash column and its index already existed for this — this was
    the missing other half, wiring the lookup up to actually use it.
    """
    if _already_stored(conn, source_id, entry):
        return False
    chash = content_hash(entry.url, entry.title) if entry.url else None

    # Prefer content:encoded, but many feeds (dapenti.com/xilei among them)
    # put the full HTML body — images included — straight into <description>
    # with no content:encoded at all. Falling back keeps that content instead
    # of silently dropping it and showing only a truncated excerpt forever.
    raw_content = entry.content_html or entry.summary
    excerpt = plain_text_excerpt(raw_content, limit=EXCERPT_LIMIT)
    content_html = proxy_image_urls(raw_content)
    if origin == "email":
        content_html = tighten_newsletter_whitespace(content_html)
    matched_rule_str = (
        f"{matched_rule.action}/{matched_rule.field}/{matched_rule.pattern}" if matched_rule else None
    )
    fetched_at = fallback_published_at if (entry.published_at is None and fallback_published_at) else datetime.now(UTC).isoformat()
    published_at = entry.published_at or fallback_published_at
    conn.execute(
        """INSERT INTO articles
           (source_id, guid, url, canonical_url, title, author, published_at,
            fetched_at, excerpt, content_html, content_hash, matched_rule, origin)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            source_id,
            entry.guid,
            entry.url,
            canonicalize_url(entry.url) if entry.url else None,
            entry.title,
            entry.author,
            published_at,
            fetched_at,
            excerpt,
            content_html,
            chash,
            matched_rule_str,
            origin,
        ),
    )
    return True


def refresh_source(conn: sqlite3.Connection, source: Source, fetcher: Fetcher) -> dict:
    """Single-source fetch + persist, both on the calling thread. The
    RSS batch path (_start_rss_fetches) instead fetches many sources
    concurrently first, then calls _persist_rss_result (this function's
    second half, factored out below) sequentially — this function stays
    as the direct single-source entry point tests and callers use."""
    source_id, etag, last_modified = get_or_create_source(conn, source)
    result, exc = _rss_fetch_only(fetcher, source, etag, last_modified)
    return _persist_rss_result(conn, source, source_id, result, exc)


def _rss_fetch_only(
    fetcher: Fetcher, source: Source, etag: str | None, last_modified: str | None
) -> tuple[FetchResult | None, Exception | None]:
    """The network-bound half of a source refresh — no DB access, safe to
    run on a worker thread. Never raises: catches and returns the
    exception instead, so a thread-pool map can collect every source's
    result (success or failure) without one bad source aborting the batch."""
    try:
        return fetcher(source, etag, last_modified), None
    except Exception as exc:  # noqa: BLE001 — isolates this source
        return None, exc


def _persist_rss_result(
    conn: sqlite3.Connection,
    source: Source,
    source_id: int,
    result: FetchResult | None,
    exc: Exception | None,
) -> dict:
    """The DB-writing half — always runs on the connection's own thread."""
    now = datetime.now(UTC).isoformat()

    if exc is not None:
        conn.execute(
            "UPDATE sources SET last_error = ?, last_error_at = ? WHERE id = ?",
            (str(exc), now, source_id),
        )
        conn.commit()
        return {"key": source.key, "status": "error", "error": str(exc)}

    if result.status == 304:
        conn.execute(
            "UPDATE sources SET last_fetched_at = ?, last_error = NULL WHERE id = ?",
            (now, source_id),
        )
        conn.commit()
        return {"key": source.key, "status": "not_modified"}

    try:
        entries = _parse_body(source, result.body, getattr(result, "content_type", ""))
    except FeedParseError as parse_exc:
        conn.execute(
            "UPDATE sources SET last_error = ?, last_error_at = ? WHERE id = ?",
            (str(parse_exc), now, source_id),
        )
        conn.commit()
        return {"key": source.key, "status": "error", "error": str(parse_exc)}

    rules = [compile_rule(r) for r in source.rules]
    base_now = datetime.now(UTC)
    new_count = 0
    filtered_count = 0
    kept_count = 0
    # When a web source carries filter rules, _parse_body returned all matched
    # links so rules can narrow a multi-section listing page before the
    # archive cap applies; enforce WEB_MAX_ITEMS on the rule-passing items.
    cap_kept = WEB_MAX_ITEMS if (source.type == "web" and rules) else None
    for idx, entry in enumerate(entries):
        if cap_kept is not None and kept_count >= cap_kept:
            break
        # Already-stored entries (most of any feed, on most refreshes) are
        # skipped before the rules, not after: their regex pass decided
        # nothing. Same order as the IMAP path below.
        if _already_stored(conn, source_id, entry):
            _repair_stored_body(conn, source_id, entry)
            kept_count += 1
            continue
        passed, matched = evaluate_rules(_entry_to_raw_article(entry), rules)
        if not passed:
            filtered_count += 1
            continue
        kept_count += 1
        # Undated entries (common on scraped listing pages without <time>) get
        # a page-ordered fallback timestamp equal to fetched_at so they appear
        # at the top of Unread/All instead of sorting below NULL, and so
        # hydration knows it may replace it with the article's real date.
        fallback_ts = (base_now - timedelta(seconds=idx)).isoformat() if entry.published_at is None else None
        if _persist_entry(conn, source_id, entry, matched, fallback_published_at=fallback_ts):
            new_count += 1

    conn.execute(
        """UPDATE sources
           SET etag = ?, last_modified = ?, last_fetched_at = ?, last_error = NULL
           WHERE id = ?""",
        (result.etag, result.last_modified, now, source_id),
    )
    conn.commit()

    return {
        "key": source.key,
        "status": "ok",
        "fetched": len(entries),
        "new": new_count,
        "filtered": filtered_count,
    }


def _parse_body(source: Source, body: bytes, content_type: str = "") -> list[NormalizedEntry]:
    """rss: the feed document. web: a scraped listing page — the source's
    saved item_selector, or the best auto-detected link group when it has
    none. A web page that yields nothing is an error (layout changed,
    selector stale), not a quiet empty refresh, so it shows on the source."""
    if source.type != "web":
        return parse_feed(body)
    if source.item_selector:
        max_items = None if source.rules else WEB_MAX_ITEMS
        entries = extract_with_selector(
            body, source.url, source.item_selector, content_type=content_type, max_items=max_items
        )
        if not entries:
            raise FeedParseError(f"selector {source.item_selector!r} matched no items on the page")
        return entries
    candidates = extract_candidates(body, source.url, limit=1, content_type=content_type)
    if not candidates:
        raise FeedParseError("auto-detect matched no items on the page — set item_selector")
    return candidates[0].entries


def _start_rss_fetches(
    conn: sqlite3.Connection,
    sources: list[Source],
    fetcher: Fetcher,
    pool: concurrent.futures.Executor,
) -> list[tuple[Source, int, concurrent.futures.Future]]:
    """First half of the RSS batch: submits every source's fetch to `pool`
    and returns without waiting, so refresh_all can run the IMAP pass while
    the HTTP requests are in flight. _persist_rss_fetches is the second.

    get_or_create_source() runs here, sequentially — it's a cheap local
    DB read/insert, not worth parallelizing, and it has to happen before
    the fetch anyway (need each source's etag/last_modified to send). The
    fetches themselves are the actual cost (network + TLS per distinct
    host) and the only part that's safe to run off-thread: sqlite3
    connections default to check_same_thread=True, so every DB write has
    to stay on the thread that opened `conn`, not a pool worker.
    """
    pending = []
    for source in sources:
        source_id, etag, last_modified = get_or_create_source(conn, source)
        future = pool.submit(_rss_fetch_only, fetcher, source, etag, last_modified)
        pending.append((source, source_id, future))
    return pending


def _persist_rss_fetches(
    conn: sqlite3.Connection, pending: list[tuple[Source, int, concurrent.futures.Future]]
) -> dict[str, dict]:
    """Second half: waits for each fetch and persists it on the calling
    thread (the connection's own). Returns reports keyed by source key so
    the caller can reassemble them in the original source order."""
    reports = {}
    for source, source_id, future in pending:
        result, exc = future.result()
        reports[source.key] = _persist_rss_result(conn, source, source_id, result, exc)
    return reports


_IMAP_OVERLAP_DAYS = 1  # IMAP SEARCH SINCE is date-only (no time-of-day), so
# the overlap has to be a whole day, not a few minutes — otherwise a message
# that arrives after this run's SINCE boundary but before the exact same
# calendar day next runs could be missed at the edge. Cheap: _persist_entry
# already dedupes on (source_id, guid), so re-seeing a day's worth of
# messages is a no-op, not a duplicate.
_IMAP_DEFAULT_WINDOW_DAYS = 30  # first-refresh bound when the source's query
# has no newer_than:Nd token, to avoid backfilling years of inbox history
# on the very first run.

_IMAP_SEARCH_LOOKBACK_CAP_DAYS = 7  # hard ceiling on how far back the actual
# SEARCH bound (min of the group's per-source `since` values) is allowed to
# reach, applied after the min — a brand-new source (no last_fetched_at,
# defaulting to the full 30-day window above) or an explicit `newer_than:Nd`
# with N > 7 would otherwise force every source sharing that folder to
# re-SEARCH+FETCH a much wider window on every refresh than steady-state
# sources need. A brand-new source's first sync backfills at most 7 days,
# not its full configured/default window — bounded cost beats full backfill
# here, matching this app's existing "no scheduler, adhoc/personal use"
# posture elsewhere.


def _scoped_imap_since(last_fetched_at: str | None, default_window_days: int) -> datetime:
    if last_fetched_at:
        return datetime.fromisoformat(last_fetched_at) - timedelta(days=_IMAP_OVERLAP_DAYS)
    return datetime.now(UTC) - timedelta(days=default_window_days)


def refresh_imap_source(
    conn: sqlite3.Connection,
    source: Source,
    imap_client,
    search_fn: ImapSearchFn = imap_connector.search_message_ids,
    fetch_fn: ImapFetchFn = imap_connector.fetch_message,
) -> dict:
    """Single-source convenience wrapper around refresh_imap_sources below
    — same shared-SEARCH machinery, just a group of one."""
    return refresh_imap_sources(conn, [source], imap_client, search_fn, fetch_fn)[source.key]


def refresh_imap_sources(
    conn: sqlite3.Connection,
    sources: list[Source],
    imap_client,
    search_fn: ImapSearchFn = imap_connector.search_message_ids,
    fetch_fn: ImapFetchFn = imap_connector.fetch_message,
) -> dict[str, dict]:
    """One SEARCH + one FETCH per distinct mailbox folder shared across
    `sources` — not one SEARCH per source. Each fetched message is parsed
    once and then matched locally against every source sharing its folder
    (from:/subject: query tokens via imap_connector.matches_query, then the
    regex rules engine) instead of letting IMAP's own FROM/SUBJECT SEARCH
    filter server-side per source. See docs/WORKLOG.md, 2026-08-14, for the
    tradeoff this makes: it can FETCH a message that ends up matching no
    source (never happens with per-source SEARCH), in exchange for cutting
    N round-trips to one per folder — a good trade for this app's usual
    shape (a dedicated newsletter mailbox where ~every message matches some
    configured source).

    The per-folder SEARCH is scoped to the *least recently* synced source in
    that folder (min of the group's per-source `since` values, then capped
    at `_IMAP_SEARCH_LOOKBACK_CAP_DAYS`) — not the most recently synced one.
    `min` matters for correctness: a brand-new source's `since` falls back
    to a wide default window, and its own per-source `since` check below
    can only *narrow* what it accepts from messages the SEARCH actually
    returned, never retroactively include messages the SEARCH never
    fetched — `max` would silently and permanently skip that source's
    intended backfill instead of just delaying it. In steady state (every
    source already synced together) `min` and `max` are identical, so this
    costs nothing in the common case; it only reaches further back than
    `max` when a source is genuinely behind, and even then no further back
    than the cap. Each message is FETCHed exactly once per folder no matter
    how many sources it ends up matching — dispatch across sources happens
    after the fetch, not before, so no source's presence causes a duplicate
    FETCH of the same message. Read-only throughout: opens each folder with
    readonly=True and only ever calls SEARCH/FETCH, never STORE/EXPUNGE.
    """
    now = datetime.now(UTC).isoformat()

    prepared = []
    for source in sources:
        source_id, _, _ = get_or_create_source(conn, source)
        last_fetched_at = conn.execute(
            "SELECT last_fetched_at FROM sources WHERE id = ?", (source_id,)
        ).fetchone()[0]
        from_filter, subject_filter, newer_than_days = imap_connector.parse_query(source.query)
        since = _scoped_imap_since(last_fetched_at, newer_than_days or _IMAP_DEFAULT_WINDOW_DAYS)
        prepared.append(
            {
                "source": source,
                "source_id": source_id,
                "folder": source.mailbox_folder or imap_connector.DEFAULT_FOLDER,
                "since": since,
                "from_filter": from_filter,
                "subject_filter": subject_filter,
                "rules": [compile_rule(r) for r in source.rules],
                "fetched": 0,
                "new": 0,
                "filtered": 0,
            }
        )

    groups: dict[str, list[dict]] = {}
    for p in prepared:
        groups.setdefault(p["folder"], []).append(p)

    reports: dict[str, dict] = {}
    for folder, group in groups.items():
        lookback_floor = datetime.now(UTC) - timedelta(days=_IMAP_SEARCH_LOOKBACK_CAP_DAYS)
        folder_since = max(min(p["since"] for p in group), lookback_floor)
        try:
            message_ids = search_fn(imap_client, folder, since=folder_since)
        except Exception as exc:  # noqa: BLE001 — isolates this folder's sources
            for p in group:
                conn.execute(
                    "UPDATE sources SET last_error = ?, last_error_at = ? WHERE id = ?",
                    (str(exc), now, p["source_id"]),
                )
                reports[p["source"].key] = {"key": p["source"].key, "status": "error", "error": str(exc)}
            conn.commit()
            continue

        for message_id in message_ids:
            # IMAP sequence/UID numbers aren't a stable guid across
            # sessions — the dedup check below is on the parsed entry's
            # Message-Id, after fetch, not on message_id itself.
            try:
                raw = fetch_fn(imap_client, message_id)
            except Exception:  # noqa: BLE001 — one bad message must not sink the refresh
                continue

            entry, from_header = imap_connector.parse_message_with_from_header(raw)

            for p in group:
                # This source's own since — narrower than folder_since for
                # anyone behind the most-recently-synced source in the
                # group — still gates what it personally accepts.
                if entry.published_at and datetime.fromisoformat(entry.published_at) < p["since"]:
                    continue
                if not imap_connector.matches_query(
                    from_header, entry.title, p["from_filter"], p["subject_filter"]
                ):
                    continue
                p["fetched"] += 1

                already = conn.execute(
                    "SELECT id FROM articles WHERE source_id = ? AND guid = ?",
                    (p["source_id"], entry.guid),
                ).fetchone()
                if already:
                    continue

                passed, matched = evaluate_rules(_entry_to_raw_article(entry), p["rules"])
                if not passed:
                    p["filtered"] += 1
                    continue
                if _persist_entry(conn, p["source_id"], entry, matched, origin="email"):
                    p["new"] += 1

        for p in group:
            conn.execute(
                "UPDATE sources SET last_fetched_at = ?, last_error = NULL WHERE id = ?",
                (now, p["source_id"]),
            )
            reports[p["source"].key] = {
                "key": p["source"].key,
                "status": "ok",
                "fetched": p["fetched"],
                "new": p["new"],
                "filtered": p["filtered"],
            }
        conn.commit()

    return reports


def _mark_source_error(conn: sqlite3.Connection, source: Source, exc: Exception) -> dict:
    """Records a source-level failure and returns its report dict — shared
    by callers that fail before ever reaching a per-source fetch (e.g. one
    connect_fn covering several sources), so the error is stamped on every
    affected source without re-deriving the same UPDATE at each call site."""
    source_id, _, _ = get_or_create_source(conn, source)
    conn.execute(
        "UPDATE sources SET last_error = ?, last_error_at = ? WHERE id = ?",
        (str(exc), datetime.now(UTC).isoformat(), source_id),
    )
    conn.commit()
    return {"key": source.key, "status": "error", "error": str(exc)}


def _refresh_imap_sequential(
    conn: sqlite3.Connection,
    sources: list[Source],
    connect_fn: ImapConnectFn,
    search_fn: ImapSearchFn = imap_connector.search_message_ids,
    fetch_fn: ImapFetchFn = imap_connector.fetch_message,
) -> dict[str, dict]:
    """One shared IMAP connection, reused sequentially across every source
    in this refresh (not one connection each, like RSS) — a concurrent
    per-source connection made Gmail silently stall connections from this
    app's datacenter IP; see docs/WORKLOG.md 2026-08-13. Logs out once at
    the end. Assumes a handful of imap sources, matching this app's
    single-user scope — a much larger source count would need pooling
    rather than one login serving all of them.
    """
    try:
        client = connect_fn()
    except Exception as exc:  # noqa: BLE001 — one failed connect fails every imap source this refresh
        return {s.key: _mark_source_error(conn, s, exc) for s in sources}

    try:
        return refresh_imap_sources(conn, sources, client, search_fn, fetch_fn)
    finally:
        try:
            client.logout()
        except Exception:  # noqa: BLE001 — best-effort cleanup only
            pass


def refresh_all(
    conn: sqlite3.Connection,
    sources: list[Source],
    fetcher: Fetcher | None = None,
    only_key: str | None = None,
    imap_connect: ImapConnectFn | None = None,
    hydrate: bool = True,
) -> dict:
    """hydrate=False skips the trailing full-text hydration phase, for a
    caller that runs it separately via hydrate_in_background (the API does,
    so the refresh response doesn't wait on up to 100 article fetches)."""
    if fetcher is None:
        # Pool sized to the RSS fan-out: httpx's default of 10 keep-alive
        # connections would otherwise park the extra fetch threads.
        limits = httpx.Limits(max_connections=_RSS_FETCH_CONCURRENCY)
        with httpx.Client(limits=limits) as client:
            return refresh_all(
                conn,
                sources,
                fetcher=_default_fetcher(client),
                only_key=only_key,
                imap_connect=imap_connect,
                hydrate=hydrate,
            )

    started = time.monotonic()
    to_refresh = [s for s in sources if only_key is None or s.key == only_key]

    # RSS sources are fetched as one concurrent batch, IMAP sequentially
    # over one shared connection — see _start_rss_fetches/_refresh_imap_sequential.
    # The two network phases overlap: the RSS fetches are submitted first,
    # the IMAP pass runs on this thread while they're in flight, and only
    # then are the RSS results persisted. Every DB write still happens on
    # this thread and connection. Before, IMAP waited for the whole RSS
    # batch, so a refresh cost the slowest feed *plus* the IMAP pass.
    # Results are keyed by source key so the final report list matches
    # `to_refresh`'s original order regardless of how source types are
    # interleaved in config.
    # type=web sources are plain HTTP pages, so they ride the same
    # concurrent conditional-GET batch; only parsing differs (_parse_body).
    rss_sources = [s for s in to_refresh if s.type in ("rss", "web")]
    imap_sources = [s for s in to_refresh if s.type == "imap"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=_RSS_FETCH_CONCURRENCY) as pool:
        pending = _start_rss_fetches(conn, rss_sources, fetcher, pool)

        if not imap_sources:
            imap_reports: dict[str, dict] = {}
        elif imap_connect is None:
            imap_reports = {
                s.key: {
                    "key": s.key,
                    "status": "error",
                    "error": "IMAP not configured — set READER_IMAP_HOST/_USER/_PASSWORD",
                }
                for s in imap_sources
            }
        else:
            imap_reports = _refresh_imap_sequential(conn, imap_sources, imap_connect)

        rss_reports = _persist_rss_fetches(conn, pending)

    reports_by_key: dict[str, dict] = {**rss_reports, **imap_reports}
    reports = [reports_by_key[s.key] for s in to_refresh]

    # Hydrate full text for eligible sources' newly (and not-so-newly)
    # fetched articles right here, in the refresh, rather than leaving it to
    # happen lazily and synchronously on the read path — see hydrate.py's
    # module docstring. Scoped to `to_refresh` (not all `sources`) so a
    # single-source refresh (?source=key) doesn't also hydrate backlog on
    # every other source.
    if hydrate:
        hydrate_pending(conn, hydration_scope(to_refresh), content_selectors=content_selectors(to_refresh))

    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {"elapsed_ms": elapsed_ms, "sources": reports}


def hydration_scope(sources: list[Source]) -> dict[str, bool]:
    """Source key -> fetch_full_text, the argument hydrate_pending takes."""
    return {s.key: s.fetch_full_text for s in sources}


def content_selectors(sources: list[Source]) -> dict[str, str]:
    """Source key -> content_selector, for the sources that set one."""
    return {s.key: s.content_selector for s in sources if s.content_selector}


def reconcile_read_state(conn: sqlite3.Connection, config: Config) -> int:
    """Runs when config is saved (PUT /api/config): any already-fetched,
    still-unread article whose source no longer exists in the new config,
    or whose source's current rules it no longer passes, gets marked
    read — same effect as the user reading it, via the same mark_read-
    style guarded UPDATE. Nothing is deleted or hidden; these articles
    stay fully visible in All items/Starred, same as any other read
    article (feedback 2026-08-13: "any feed items that don't meet the
    criteria should be marked as read... they can still stay in the DB").

    Only touches articles still unread — already-read ones need no action
    whether a person read them or this same function did on a previous
    config save, and read_at for a genuinely-user-read article is never
    re-stamped.

    Multi-user (2026-08-31): being out of scope is a property of the
    config, not of a person, so an affected article is marked read for
    *every* account that still has it unread — one config save shouldn't
    clear an item from one household member's Unread and leave it in the
    other's. The return value stays the number of distinct *articles*
    affected rather than the number of (user, article) states written, so
    the "reconciled" count surfaced by the config endpoints keeps its
    human-meaningful reading and doesn't multiply with the account count.
    """
    valid_keys = {s.key for s in config.sources}
    rules_by_key = {s.key: [compile_rule(r) for r in s.rules] for s in config.sources}
    now = datetime.now(UTC).isoformat()
    marked = 0

    # One upsert covering every account at once: CROSS JOIN users generates
    # the (user, article) pairs and the LEFT JOIN narrows them to the ones
    # actually still unread. {scope} is always a literal-free fragment with
    # its own bound parameter — never interpolated user input.
    sweep_sql = """
        INSERT INTO article_states (user_id, article_id, is_read, read_at)
        SELECT u.id, a.id, 1, ?
        FROM articles a
        CROSS JOIN users u
        LEFT JOIN article_states st ON st.article_id = a.id AND st.user_id = u.id
        WHERE {scope} AND COALESCE(st.is_read, 0) = 0
        ON CONFLICT(user_id, article_id) DO UPDATE SET
            is_read = 1, read_at = excluded.read_at
    """
    # "Unread for at least one account" — the candidate filter for both
    # branches below, and what keeps `marked` counting articles rather than
    # state rows.
    unread_for_anyone = """
        EXISTS (SELECT 1 FROM users u
                LEFT JOIN article_states st
                       ON st.user_id = u.id AND st.article_id = a.id
                WHERE COALESCE(st.is_read, 0) = 0)
    """

    for source_id, key in conn.execute("SELECT id, key FROM sources").fetchall():
        if key not in valid_keys:
            marked += conn.execute(
                f"""SELECT COUNT(*) FROM articles a
                    WHERE a.source_id = ? AND {unread_for_anyone}""",
                (source_id,),
            ).fetchone()[0]
            conn.execute(sweep_sql.format(scope="a.source_id = ?"), (now, source_id))
            continue

        rules = rules_by_key[key]
        if not rules:
            continue  # no rules on this source -> nothing can fail to pass

        # Rules are evaluated once per article regardless of how many
        # accounts are behind on it. Ids first, then one row at a time:
        # fetching every candidate's content_html up front held all of
        # those bodies in memory at once, on a ~1GB VM. The id list is
        # materialized before any write, so the sweeps below can't disturb
        # the query that found them.
        article_ids = [
            row[0]
            for row in conn.execute(
                f"""SELECT a.id FROM articles a
                    WHERE a.source_id = ? AND {unread_for_anyone}""",
                (source_id,),
            )
        ]
        for article_id in article_ids:
            title, excerpt, content_html, author, url = conn.execute(
                "SELECT title, excerpt, content_html, author, url FROM articles WHERE id = ?",
                (article_id,),
            ).fetchone()
            raw = RawArticle(
                title=title or "", summary=excerpt or "", content=content_html or "",
                author=author or "", url=url or "",
            )
            passed, _ = evaluate_rules(raw, rules)
            if not passed:
                conn.execute(sweep_sql.format(scope="a.id = ?"), (now, article_id))
                marked += 1

    conn.commit()
    return marked
