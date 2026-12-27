"""Tests for per-article full-text hydration: fetch + extract succeeds at
most once, with a summary fallback on failure and retries on a backoff.
"""
from pathlib import Path

import pytest

from app.db import connect, init_schema
from app.ingest.hydrate import hydrate_article, hydrate_pending

FIXTURES = Path(__file__).parent / "fixtures"


def seed_article(conn, *, content_html="", url="https://example.com/post"):
    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES ('s1', 'rss', 'S', 'F', 'https://x')"
    )
    source_id = conn.execute("SELECT id FROM sources").fetchone()[0]
    conn.execute(
        """INSERT INTO articles (source_id, guid, url, title, excerpt, content_html, origin)
           VALUES (?, 'g1', ?, 'Title', 'short excerpt', ?, 'feed')""",
        (source_id, url, content_html),
    )
    conn.commit()
    return conn.execute("SELECT id FROM articles").fetchone()[0]


@pytest.mark.parametrize("fetch_fails", [True, False])
def test_foreground_hydration_preserves_the_body_saved_by_another_fetch(tmp_path, fetch_fails):
    db = tmp_path / "reader.db"
    conn = connect(db)
    init_schema(conn)
    article_id = seed_article(conn, content_html="<p>Teaser</p>")
    saved_body = "<p>Full body saved by the other fetch.</p>"

    def fetcher(_url, _timeout):
        other = connect(db)
        try:
            with other:
                other.execute(
                    "UPDATE articles SET content_html = ?, hydrated_at = 'winner' WHERE id = ?",
                    (saved_body, article_id),
                )
        finally:
            other.close()
        if fetch_fails:
            raise OSError("The slower fetch failed")
        return (FIXTURES / "article_page.html").read_text()

    assert hydrate_article(conn, article_id, fetch_full_text=True, fetcher=fetcher) == {"content_html": saved_body}
    assert conn.execute(
        "SELECT content_html, hydrated_at, hydrate_failed_at FROM articles WHERE id = ?", (article_id,)
    ).fetchone() == (saved_body, "winner", None)


def test_hydrate_fetches_and_stores_content_when_truncated(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn)
    page_html = (FIXTURES / "article_page.html").read_text()

    calls = []

    def fetcher(url, timeout):
        calls.append(url)
        return page_html

    result = hydrate_article(conn, article_id, fetch_full_text=True, fetcher=fetcher)

    assert len(calls) == 1
    assert "first real paragraph" in result["content_html"]
    row = conn.execute(
        "SELECT content_html, excerpt, hydrated_at FROM articles WHERE id = ?", (article_id,)
    ).fetchone()
    assert "first real paragraph" in row[0]
    assert "first real paragraph" in row[1]
    assert row[2] is not None


def test_hydrate_is_a_noop_on_second_call(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn)
    page_html = (FIXTURES / "article_page.html").read_text()
    calls = []

    def fetcher(url, timeout):
        calls.append(url)
        return page_html

    hydrate_article(conn, article_id, fetch_full_text=True, fetcher=fetcher)
    hydrate_article(conn, article_id, fetch_full_text=True, fetcher=fetcher)

    assert len(calls) == 1  # second call must not re-fetch


def test_hydrate_skips_when_content_already_substantial(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn, content_html="<p>" + ("word " * 200) + "</p>")
    calls = []

    def fetcher(url, timeout):
        calls.append(url)
        return "<html><body><article><p>should not be used</p></article></body></html>"

    hydrate_article(conn, article_id, fetch_full_text=True, fetcher=fetcher)

    assert len(calls) == 0


def test_hydrate_skips_when_fetch_full_text_disabled(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn)
    calls = []

    def fetcher(url, timeout):
        calls.append(url)
        return "<html></html>"

    hydrate_article(conn, article_id, fetch_full_text=False, fetcher=fetcher)

    assert len(calls) == 0


def test_hydrate_falls_back_to_excerpt_on_fetch_failure(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn)

    def fetcher(url, timeout):
        raise ConnectionError("timed out")

    result = hydrate_article(conn, article_id, fetch_full_text=True, fetcher=fetcher)

    assert result["content_html"] == ""  # caller falls back to excerpt
    row = conn.execute(
        "SELECT hydrate_failed_at FROM articles WHERE id = ?", (article_id,)
    ).fetchone()
    assert row[0] is not None


def test_hydrate_resolves_relative_image_urls_against_article_url(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn, url="https://blog.example.com/posts/1")
    page_html = """
    <html><body><article>
      <p>Long enough first paragraph to be picked up by the density scorer here.</p>
      <img src="/images/photo.png"/>
      <p>Long enough second paragraph to keep this the winning content block.</p>
    </article></body></html>
    """

    result = hydrate_article(
        conn, article_id, fetch_full_text=True, fetcher=lambda url, timeout: page_html
    )

    # Relative -> absolute resolution AND the image proxy rewrite both apply:
    # the proxied URL should wrap the fully-resolved absolute image URL.
    assert "/api/img?url=https%3A%2F%2Fblog.example.com%2Fimages%2Fphoto.png" in result["content_html"]


def test_hydrate_does_not_retry_after_a_recorded_failure(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn)
    calls = []

    def failing_fetcher(url, timeout):
        calls.append(url)
        raise ConnectionError("timed out")

    hydrate_article(conn, article_id, fetch_full_text=True, fetcher=failing_fetcher)
    hydrate_article(conn, article_id, fetch_full_text=True, fetcher=failing_fetcher)

    assert len(calls) == 1


# ---------------------------- hydrate_pending -------------------------------
# Batch counterpart, called from refresh_all so most articles are already
# hydrated by the time GET /api/articles/:id's passive hydrate_article call
# runs — see hydrate.py's module docstring.


def seed_source(conn, key, url="https://x"):
    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES (?, 'rss', ?, 'F', ?)",
        (key, key, url),
    )
    conn.commit()
    return conn.execute("SELECT id FROM sources WHERE key = ?", (key,)).fetchone()[0]


def seed_pending_article(conn, source_id, guid, *, origin="feed", url="https://example.com/post"):
    conn.execute(
        """INSERT INTO articles (source_id, guid, url, title, excerpt, content_html, origin)
           VALUES (?, ?, ?, 'Title', 'short excerpt', '', ?)""",
        (source_id, guid, url, origin),
    )
    conn.commit()
    return conn.execute("SELECT id FROM articles WHERE guid = ?", (guid,)).fetchone()[0]


def test_hydrate_pending_hydrates_eligible_sources_only(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    eligible = seed_source(conn, "eligible")
    ineligible = seed_source(conn, "ineligible")
    a1 = seed_pending_article(conn, eligible, "g1")
    a2 = seed_pending_article(conn, ineligible, "g2")
    page_html = (FIXTURES / "article_page.html").read_text()

    hydrated = hydrate_pending(
        conn,
        {"eligible": True, "ineligible": False},
        fetcher=lambda url, timeout: page_html,
    )

    assert hydrated == 1
    row1 = conn.execute(
        "SELECT content_html, excerpt, hydrated_at FROM articles WHERE id = ?", (a1,)
    ).fetchone()
    assert "first real paragraph" in row1[0]
    assert "first real paragraph" in row1[1]
    assert row1[2] is not None
    row2 = conn.execute(
        "SELECT content_html, hydrated_at, hydrate_failed_at FROM articles WHERE id = ?", (a2,)
    ).fetchone()
    assert row2 == ("", None, None)  # untouched — source not fetch_full_text


def test_hydrate_pending_records_failures_and_is_idempotent(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    source_id = seed_source(conn, "s1")
    article_id = seed_pending_article(conn, source_id, "g1")
    calls = []

    def failing_fetcher(url, timeout):
        calls.append(url)
        raise ConnectionError("timed out")

    hydrated = hydrate_pending(conn, {"s1": True}, fetcher=failing_fetcher)
    assert hydrated == 0
    row = conn.execute("SELECT hydrate_failed_at FROM articles WHERE id = ?", (article_id,)).fetchone()
    assert row[0] is not None

    # A second call must not re-fetch already-resolved (success or failure) articles.
    hydrate_pending(conn, {"s1": True}, fetcher=failing_fetcher)
    assert len(calls) == 1


def test_hydrate_pending_skips_non_feed_origin_and_already_hydrated(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    source_id = seed_source(conn, "s1")
    seed_pending_article(conn, source_id, "email-1", origin="email")
    calls = []

    def fetcher(url, timeout):
        calls.append(url)
        return "<html></html>"

    hydrated = hydrate_pending(conn, {"s1": True}, fetcher=fetcher)

    assert hydrated == 0
    assert len(calls) == 0  # email-origin articles are never hydrated


def test_hydrate_pending_no_eligible_sources_is_a_cheap_noop(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    source_id = seed_source(conn, "s1")
    seed_pending_article(conn, source_id, "g1")

    hydrated = hydrate_pending(conn, {"s1": False}, fetcher=lambda url, timeout: "<html></html>")

    assert hydrated == 0


def _seed_feed_articles(conn, n):
    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES ('s1', 'rss', 'S', 'F', 'https://x')"
    )
    for i in range(n):
        conn.execute(
            """INSERT INTO articles (source_id, guid, url, title, origin)
               VALUES (1, ?, ?, 'T', 'feed')""",
            (f"g{i}", f"https://example.com/{i}"),
        )
    conn.commit()


def _wait_for_background_hydration(timeout=5.0):
    import time

    import app.ingest.hydrate as hydrate_module

    deadline = time.monotonic() + timeout
    while hydrate_module._background_running:
        assert time.monotonic() < deadline, "background hydration never finished"
        time.sleep(0.01)


def test_hydrate_in_background_hydrates_on_its_own_connection(tmp_path, monkeypatch):
    import app.ingest.hydrate as hydrate_module

    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)
    _seed_feed_articles(conn, 3)
    monkeypatch.setattr(
        hydrate_module, "fetch_and_extract", lambda url, timeout, fetcher=None, content_selector=None: "<p>full body</p>"
    )

    hydrate_module.hydrate_in_background(db_path, {"s1": True})
    _wait_for_background_hydration()

    rows = conn.execute("SELECT hydrated_at FROM articles").fetchall()
    assert all(r[0] is not None for r in rows)


def test_hydrate_in_background_queues_a_refresh_that_arrives_mid_batch(tmp_path, monkeypatch):
    # A second refresh while a batch is running must not start a parallel
    # batch over the same articles — it queues one more pass instead.
    import threading

    import app.ingest.hydrate as hydrate_module

    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)
    _seed_feed_articles(conn, 2)

    release = threading.Event()
    batches = []
    real_hydrate_pending = hydrate_module.hydrate_pending

    def gated_hydrate_pending(conn, scope, **kw):
        batches.append(dict(scope))
        release.wait(5)
        return real_hydrate_pending(conn, scope, fetcher=lambda url, timeout: "")

    monkeypatch.setattr(hydrate_module, "hydrate_pending", gated_hydrate_pending)

    hydrate_module.hydrate_in_background(db_path, {"s1": True})
    hydrate_module.hydrate_in_background(db_path, {"s1": True})
    hydrate_module.hydrate_in_background(db_path, {"s2": True})
    release.set()
    _wait_for_background_hydration()

    assert batches == [{"s1": True}, {"s1": True, "s2": True}]


def test_hydrate_in_background_does_nothing_without_eligible_sources(tmp_path):
    import app.ingest.hydrate as hydrate_module

    hydrate_module.hydrate_in_background(tmp_path / "missing.db", {"s1": False})
    assert hydrate_module._background_running is False


# ------------------------------- teasers ------------------------------------
# A feed teaser over _SUBSTANTIAL_LEN that ends in a read-more line (The
# Verge's RSS) is not the article and still gets fetched.

_TEASER = (
    "<p>" + "A sentence from the opening of the story that the feed includes. " * 20 + "…</p>"
    "<p>Read the full story at The Verge.</p>"
)


def test_needs_full_text_tells_teasers_from_articles():
    from app.ingest.hydrate import needs_full_text

    assert len(_TEASER) > 600
    assert needs_full_text(_TEASER)
    assert needs_full_text("")
    assert needs_full_text("<p>short</p>")
    article = "<p>" + "A real paragraph of a full article in the feed. " * 60 + "</p>"
    assert not needs_full_text(article)
    # A long article that happens to end with a read-more link is the article.
    assert not needs_full_text(article + "<p>Read more</p>")


def test_hydrate_fetches_when_content_is_a_teaser(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn, content_html=_TEASER)
    page_html = (FIXTURES / "article_page.html").read_text()

    result = hydrate_article(conn, article_id, fetch_full_text=True, fetcher=lambda u, t: page_html)

    assert "first real paragraph" in result["content_html"]


def test_hydrate_pending_fetches_teasers_with_the_source_content_selector(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    source_id = seed_source(conn, "verge")
    article_id = seed_pending_article(conn, source_id, "g1")
    conn.execute("UPDATE articles SET content_html = ? WHERE id = ?", (_TEASER, article_id))
    conn.commit()
    page_html = (
        '<html><body><div class="nav-ish"><p>Menu text long enough to count as a paragraph here.</p></div>'
        '<div class="blk"><p>Body paragraph one, long enough to count as prose.</p></div>'
        '<div class="blk"><p>Body paragraph two, long enough to count as prose.</p></div></body></html>'
    )

    hydrated = hydrate_pending(
        conn,
        {"verge": True},
        fetcher=lambda url, timeout: page_html,
        content_selectors={"verge": "div.blk"},
    )

    assert hydrated == 1
    content = conn.execute("SELECT content_html FROM articles WHERE id = ?", (article_id,)).fetchone()[0]
    assert "Body paragraph one" in content and "Body paragraph two" in content
    assert "Menu text" not in content


def test_hydrate_backfills_published_at_for_undated_and_fallback_articles(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    source_id = seed_source(conn, "dapenti")
    # Article 1: fallback date (published_at == fetched_at) -> should backfill
    # Article 2: authoritative feed date (published_at != fetched_at) -> keep
    a1 = seed_pending_article(conn, source_id, "g1", url="https://www.dapenti.com/blog/more.asp?name=xilei&id=1")
    a2 = seed_pending_article(conn, source_id, "g2", url="https://www.dapenti.com/blog/more.asp?name=xilei&id=2")
    conn.execute(
        "UPDATE articles SET published_at = '2026-12-12T18:00:00+00:00', fetched_at = '2026-12-12T18:00:00+00:00' WHERE id = ?",
        (a1,),
    )
    conn.execute(
        "UPDATE articles SET published_at = '2026-12-01T08:00:00+00:00', fetched_at = '2026-12-12T18:00:00+00:00' WHERE id = ?",
        (a2,),
    )
    conn.commit()
    page_html = (
        '<html><head><meta property="article:published_time" content="2026-12-10"></head>'
        "<body><article><p>This is a full article paragraph with enough text for Trafilatura "
        "to treat it as the main body rather than boilerplate navigation.</p>"
        "<p>Second paragraph with additional details about the story so extraction succeeds.</p>"
        "</article></body></html>"
    )

    hydrated = hydrate_pending(conn, {"dapenti": True}, fetcher=lambda url, timeout: page_html)

    assert hydrated == 2
    pub1 = conn.execute("SELECT published_at FROM articles WHERE id = ?", (a1,)).fetchone()[0]
    pub2 = conn.execute("SELECT published_at FROM articles WHERE id = ?", (a2,)).fetchone()[0]
    assert pub1 == "2026-12-10T00:00:00+00:00"
    assert pub2 == "2026-12-01T08:00:00+00:00"


def test_client_fetcher_decodes_gb2312_html_without_charset_header():
    import httpx
    from app.ingest.hydrate import _client_fetcher

    body = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=gb2312"></head>'
        "<body><p>喷嚏图卦完整正文内容</p></body></html>"
    ).encode("gb18030")
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"Content-Type": "text/html"}, content=body)
    )
    with httpx.Client(transport=transport) as client:
        html = _client_fetcher(client)("https://www.dapenti.com/blog/more.asp?name=xilei&id=1", 5.0)
    assert "喷嚏图卦完整正文内容" in html
    assert "\ufffd" not in html


# --- Retries (2026-12-26) ---------------------------------------------------
# A failed fetch used to be final. It's now retried on a backoff, so a
# timeout or a page fetched before the site finished publishing it doesn't
# leave the article empty for good.

def _age_failure(conn, article_id, delta):
    from datetime import UTC, datetime

    conn.execute(
        "UPDATE articles SET hydrate_failed_at = ? WHERE id = ?",
        ((datetime.now(UTC) - delta).isoformat(), article_id),
    )
    conn.commit()


def test_hydrate_pending_retries_a_failure_once_its_backoff_passes(tmp_path):
    from datetime import timedelta

    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    source_id = seed_source(conn, "s1")
    article_id = seed_pending_article(conn, source_id, "g1")
    page_html = (FIXTURES / "article_page.html").read_text()

    def failing(url, timeout):
        raise ConnectionError("timed out")

    hydrate_pending(conn, {"s1": True}, fetcher=failing)
    _age_failure(conn, article_id, timedelta(minutes=16))

    assert hydrate_pending(conn, {"s1": True}, fetcher=lambda u, t: page_html) == 1
    row = conn.execute(
        "SELECT hydrated_at, hydrate_attempts, length(content_html) FROM articles WHERE id = ?", (article_id,)
    ).fetchone()
    assert row[0] is not None and row[1] == 2 and row[2] > 0


def test_hydrate_pending_gives_up_after_max_attempts(tmp_path):
    from datetime import timedelta

    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    source_id = seed_source(conn, "s1")
    article_id = seed_pending_article(conn, source_id, "g1")
    calls = []

    def failing(url, timeout):
        calls.append(url)
        raise ConnectionError("timed out")

    for _ in range(6):
        hydrate_pending(conn, {"s1": True}, fetcher=failing)
        _age_failure(conn, article_id, timedelta(days=1))

    assert len(calls) == 4
    assert conn.execute("SELECT hydrate_attempts FROM articles WHERE id = ?", (article_id,)).fetchone()[0] == 4


def test_failure_recorded_before_attempt_counting_is_retried(tmp_path):
    """Rows that failed before hydrate_attempts existed have a
    hydrate_failed_at and a count of 0; they get the remaining retries."""
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn)
    conn.execute(
        "UPDATE articles SET hydrate_failed_at = '2026-12-01T00:00:00+00:00' WHERE id = ?", (article_id,)
    )
    conn.commit()
    page_html = (FIXTURES / "article_page.html").read_text()

    result = hydrate_article(conn, article_id, fetch_full_text=True, fetcher=lambda u, t: page_html)

    assert result["content_html"]
    assert conn.execute("SELECT hydrate_attempts FROM articles WHERE id = ?", (article_id,)).fetchone()[0] == 2


def test_on_open_does_not_refetch_before_backoff(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn)
    calls = []

    def failing(url, timeout):
        calls.append(url)
        raise ConnectionError("timed out")

    hydrate_article(conn, article_id, fetch_full_text=True, fetcher=failing)
    hydrate_article(conn, article_id, fetch_full_text=True, fetcher=failing)

    assert len(calls) == 1


def test_fetch_failure_is_logged_with_its_cause(tmp_path, caplog):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn, url="https://example.com/slow")

    def failing(url, timeout):
        raise TimeoutError("read timed out")

    with caplog.at_level("WARNING", logger="reader.hydrate"):
        hydrate_article(conn, article_id, fetch_full_text=True, fetcher=failing)

    text = caplog.text
    assert "https://example.com/slow" in text and "TimeoutError" in text and "read timed out" in text
    assert "attempt 1 failed" in text


def test_empty_extraction_is_logged(tmp_path, caplog):
    conn = connect(tmp_path / "reader.db")
    init_schema(conn)
    article_id = seed_article(conn, url="https://example.com/empty")

    with caplog.at_level("WARNING", logger="reader.hydrate"):
        hydrate_article(conn, article_id, fetch_full_text=True, fetcher=lambda u, t: "<html><body></body></html>")

    assert "no content extracted from https://example.com/empty" in caplog.text
