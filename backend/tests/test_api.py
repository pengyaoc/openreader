"""API-level tests using Starlette's TestClient against an in-memory-backed
app instance (temp DB + temp config per test).

Every create_app() call passes require_auth=False — these tests exercise
route/business logic, not the login flow itself (see test_auth.py for
that), and would otherwise all need a session cookie fixture just to
reach any endpoint.
"""
import msgspec
import pytest
from starlette.testclient import TestClient

from app.config import Config, Source
from app.db import connect, init_schema
from app.main import create_app


@pytest.fixture()
def client_multi(tmp_path):
    """Like `client`, but source s1 has two unread articles instead of
    one — needed for bulk mark-all-read tests, where a single-article
    fixture can't distinguish "marked everything" from "marked one thing
    that happened to be everything"."""
    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)

    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES (?, ?, ?, ?, ?)",
        ("s1", "rss", "Source One", "Test", "https://x/feed"),
    )
    source_id = conn.execute("SELECT id FROM sources WHERE key='s1'").fetchone()[0]
    for guid, title in (("g1", "Hello World"), ("g2", "Second Article")):
        conn.execute(
            """INSERT INTO articles
               (source_id, guid, url, title, excerpt, content_html, published_at, origin)
               VALUES (?, ?, ?, ?, 'An excerpt', '<p>Body</p>',
                       '2026-08-01T00:00:00Z', 'feed')""",
            (source_id, guid, f"https://x/{guid}", title),
        )
    conn.commit()
    conn.close()

    from app.config import to_yaml

    config = Config(sources=[Source(key="s1", type="rss", title="Source One", folder="Test", url="https://x/feed")])
    config_path = tmp_path / "feeds.yaml"
    config_path.write_text(to_yaml(config))
    app = create_app(db_path=db_path, config=config, config_path=config_path, require_auth=False)
    return TestClient(app)


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)

    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES (?, ?, ?, ?, ?)",
        ("s1", "rss", "Source One", "Test", "https://x/feed"),
    )
    source_id = conn.execute("SELECT id FROM sources WHERE key='s1'").fetchone()[0]
    conn.execute(
        """INSERT INTO articles
           (source_id, guid, url, title, excerpt, content_html, published_at, origin)
           VALUES (?, 'g1', 'https://x/1', 'Hello World', 'An excerpt', '<p>Body</p>',
                   '2026-08-01T00:00:00Z', 'feed')""",
        (source_id,),
    )
    conn.commit()
    conn.close()

    config = Config(sources=[Source(key="s1", type="rss", title="Source One", folder="Test", url="https://x/feed")])
    # config_path MUST be a tmp path — any endpoint that writes config
    # (PUT /api/config, POST /api/sources) writes here, and without an
    # explicit override it defaults to the real project config/feeds.yaml.
    config_path = tmp_path / "feeds.yaml"
    from app.config import to_yaml

    config_path.write_text(to_yaml(config))
    app = create_app(db_path=db_path, config=config, config_path=config_path, require_auth=False)
    return TestClient(app)


def test_list_sources_includes_unread_count(client):
    resp = client.get("/api/sources")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["key"] == "s1"
    assert data[0]["unread_count"] == 1


def test_list_articles_returns_the_seeded_article(client):
    resp = client.get("/api/articles")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["title"] == "Hello World"
    assert data[0]["is_read"] is False


def test_list_articles_omits_body_fields_but_flags_has_summary(client):
    # The list view only ever renders title/excerpt/meta (see
    # ArticleList.tsx) — content_html and llm_summary_html are dropped from
    # this response (app/store.py's _LIST_COLUMNS) so a page of articles
    # doesn't ship tens of KB of unused HTML per row. has_summary stands in
    # for llm_summary_html so the UI can still show a summary indicator.
    resp = client.get("/api/articles")
    row = resp.json()[0]
    assert "content_html" not in row
    assert "llm_summary_html" not in row
    assert row["has_summary"] is False

    article_id = row["id"]
    detail = client.get(f"/api/articles/{article_id}").json()
    assert detail["content_html"] == "<p>Body</p>"  # detail endpoint keeps the full body


def test_list_articles_limit_and_offset_are_defensively_parsed(client):
    # A bare int() cast on these query params previously 500'd on
    # non-numeric input and honored any limit, however large.
    resp = client.get("/api/articles?limit=not-a-number&offset=-5")
    assert resp.status_code == 200
    resp = client.get("/api/articles?limit=999999")
    assert resp.status_code == 200


def test_get_article_detail(client):
    resp = client.get("/api/articles")
    article_id = resp.json()[0]["id"]

    resp = client.get(f"/api/articles/{article_id}")
    assert resp.status_code == 200
    assert resp.json()["content_html"] == "<p>Body</p>"


def test_get_article_detail_includes_source_title(client):
    # Regression test: get_article() used to skip the sources JOIN that
    # list_articles() already had, so the reader had no source name to fall
    # back on for author-less articles and the byline area just went blank.
    article_id = client.get("/api/articles").json()[0]["id"]
    resp = client.get(f"/api/articles/{article_id}")
    assert resp.json()["source_title"] == "Source One"


def test_get_article_404_for_missing_id(client):
    resp = client.get("/api/articles/9999")
    assert resp.status_code == 404


def test_marking_article_read_updates_state_and_unread_count(client):
    article_id = client.get("/api/articles").json()[0]["id"]

    resp = client.post(f"/api/articles/{article_id}/read")
    assert resp.status_code == 200

    detail = client.get(f"/api/articles/{article_id}").json()
    assert detail["is_read"] is True

    sources = client.get("/api/sources").json()
    assert sources[0]["unread_count"] == 0


def test_unread_view_excludes_read_articles(client):
    article_id = client.get("/api/articles").json()[0]["id"]
    client.post(f"/api/articles/{article_id}/read")

    resp = client.get("/api/articles?view=unread")
    assert resp.json() == []


def test_toggle_star(client):
    article_id = client.get("/api/articles").json()[0]["id"]

    resp = client.post(f"/api/articles/{article_id}/star")
    assert resp.json()["is_starred"] is True

    resp = client.post(f"/api/articles/{article_id}/star")
    assert resp.json()["is_starred"] is False


def test_toggle_read_flips_state(client):
    article_id = client.get("/api/articles").json()[0]["id"]

    resp = client.post(f"/api/articles/{article_id}/toggle-read")
    assert resp.json()["is_read"] is True

    resp = client.post(f"/api/articles/{article_id}/toggle-read")
    assert resp.json()["is_read"] is False


def test_summarize_returns_404_when_llm_disabled(client):
    # The default `client` fixture's Config has llm.enabled=False (the
    # default) — summarization must be unreachable while the kill switch
    # is off, same posture as topic generation.
    article_id = client.get("/api/articles").json()[0]["id"]
    resp = client.post(f"/api/articles/{article_id}/summarize")
    assert resp.status_code == 404


def _client_with_llm_enabled(tmp_path):
    from app.config import Config, LLMSettings, Source, to_yaml
    from app.db import connect, init_schema
    from app.main import create_app

    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES (?, ?, ?, ?, ?)",
        ("s1", "rss", "Source One", "Test", "https://x/feed"),
    )
    source_id = conn.execute("SELECT id FROM sources WHERE key='s1'").fetchone()[0]
    conn.execute(
        """INSERT INTO articles
           (source_id, guid, url, title, excerpt, content_html, published_at, origin)
           VALUES (?, 'g1', 'https://x/1', 'Hello World', 'An excerpt',
                   '<p>Some real article body text here.</p>',
                   '2026-08-01T00:00:00Z', 'feed')""",
        (source_id,),
    )
    conn.commit()
    conn.close()

    config = Config(
        llm=LLMSettings(enabled=True),
        sources=[Source(key="s1", type="rss", title="Source One", folder="Test", url="https://x/feed")],
    )
    config_path = tmp_path / "feeds.yaml"
    config_path.write_text(to_yaml(config))
    app = create_app(db_path=db_path, config=config, config_path=config_path, require_auth=False)
    return TestClient(app)


def test_summarize_404_for_unknown_article(monkeypatch, tmp_path):
    from app.api import articles

    monkeypatch.setattr(articles, "summarize_text", lambda *a, **k: "<p>should not be called</p>")
    test_client = _client_with_llm_enabled(tmp_path)

    resp = test_client.post("/api/articles/9999/summarize")
    assert resp.status_code == 404


def test_summarize_generates_and_persists_summary(monkeypatch, tmp_path):
    from app.api import articles

    calls = []

    def fake_summarize_text(text, word_count, **kwargs):
        calls.append((text, word_count))
        return "<ul><li>Key point</li></ul>"

    monkeypatch.setattr(articles, "summarize_text", fake_summarize_text)
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]

    resp = test_client.post(f"/api/articles/{article_id}/summarize")
    assert resp.status_code == 200
    data = resp.json()
    assert data["summary_html"] == "<ul><li>Key point</li></ul>"
    assert data["llm_summary_at"]
    assert len(calls) == 1
    assert calls[0][0] == "Some real article body text here."

    detail = test_client.get(f"/api/articles/{article_id}").json()
    assert detail["llm_summary_html"] == "<ul><li>Key point</li></ul>"
    assert detail["llm_summary_at"] == data["llm_summary_at"]


def test_summarize_returns_cached_summary_without_calling_runner_again(monkeypatch, tmp_path):
    from app.api import articles

    calls = []
    monkeypatch.setattr(
        articles, "summarize_text", lambda text, word_count, **k: calls.append(1) or "<p>fresh</p>"
    )
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]

    first = test_client.post(f"/api/articles/{article_id}/summarize")
    assert first.json()["summary_html"] == "<p>fresh</p>"
    assert len(calls) == 1

    second = test_client.post(f"/api/articles/{article_id}/summarize")
    assert second.json()["summary_html"] == "<p>fresh</p>"
    assert len(calls) == 1  # not invoked again — cached path


def test_summarize_returns_503_on_claude_error_and_persists_nothing(monkeypatch, tmp_path):
    from app.api import articles
    from app.summarize import ClaudeError

    def failing_summarize_text(text, word_count, **kwargs):
        raise ClaudeError("claude exited 1: boom")

    monkeypatch.setattr(articles, "summarize_text", failing_summarize_text)
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]

    resp = test_client.post(f"/api/articles/{article_id}/summarize")
    assert resp.status_code == 503

    detail = test_client.get(f"/api/articles/{article_id}").json()
    assert detail["llm_summary_html"] is None


def test_image_proxy_rejects_missing_url(client):
    resp = client.get("/api/img")
    assert resp.status_code == 400


def test_image_proxy_rejects_non_http_scheme(client):
    resp = client.get("/api/img?url=file:///etc/passwd")
    assert resp.status_code == 400


def test_image_proxy_rejects_malformed_url(client):
    resp = client.get("/api/img?url=not-a-url")
    assert resp.status_code == 400


def test_add_source_via_structured_api(client):
    resp = client.post(
        "/api/sources",
        json={
            "key": "new-blog",
            "type": "rss",
            "title": "New Blog",
            "folder": "Test",
            "url": "https://newblog.example.com/feed.xml",
            "rules": [{"action": "include", "field": "title", "pattern": "(?i)ai"}],
        },
    )
    assert resp.status_code == 201

    sources = client.get("/api/sources").json()
    keys = {s["key"] for s in sources}
    assert "new-blog" in keys


def test_add_source_rejects_duplicate_key(client):
    resp = client.post(
        "/api/sources",
        json={"key": "s1", "type": "rss", "title": "Dup", "folder": "Test", "url": "https://x/feed"},
    )
    assert resp.status_code == 400


def test_add_source_rejects_invalid_regex(client):
    resp = client.post(
        "/api/sources",
        json={
            "key": "bad-regex-src",
            "type": "rss",
            "title": "Bad",
            "folder": "Test",
            "url": "https://x/feed",
            "rules": [{"action": "include", "field": "title", "pattern": "(unclosed"}],
        },
    )
    assert resp.status_code == 400


def test_add_source_rejects_missing_required_field(client):
    resp = client.post("/api/sources", json={"key": "incomplete"})
    assert resp.status_code == 400


def test_llm_status_reports_disabled_by_default(client, monkeypatch):
    from app import settings

    monkeypatch.setattr(settings, "TAVILY_API_KEY", None)
    resp = client.get("/api/llm-status")
    assert resp.status_code == 200
    assert resp.json() == {"enabled": False, "web_search": False}


def test_llm_status_reports_enabled_when_configured(tmp_path, monkeypatch):
    from app import settings
    from app.config import Config, LLMSettings, to_yaml
    from app.db import connect, init_schema
    from app.main import create_app
    from starlette.testclient import TestClient

    monkeypatch.setattr(settings, "TAVILY_API_KEY", "tvly-test-key")
    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.close()
    config = Config(llm=LLMSettings(enabled=True))
    config_path = tmp_path / "feeds.yaml"
    config_path.write_text(to_yaml(config))
    app = create_app(db_path=db_path, config=config, config_path=config_path, require_auth=False)
    test_client = TestClient(app)

    resp = test_client.get("/api/llm-status")
    assert resp.json() == {"enabled": True, "web_search": True}


def test_put_config_updates_the_config_file(client, tmp_path):
    new_yaml = "sources:\n  - key: s1\n    type: rss\n    title: Renamed\n    folder: Test\n    url: https://x/feed\n"
    resp = client.put("/api/config", json={"yaml": new_yaml})
    assert resp.status_code == 200

    resp = client.get("/api/config")
    assert "Renamed" in resp.json()["yaml"]


def test_put_config_makes_new_sources_appear_before_any_refresh(client):
    yaml_text = (
        "sources:\n"
        "- {key: s1, type: rss, title: Source One, folder: Test, url: 'https://x/feed'}\n"
        "- {key: fresh, type: web, title: Fresh, folder: Investing, url: 'https://x.example/news', item_selector: 'li a'}\n"
    )
    assert client.put("/api/config", json={"yaml": yaml_text}).status_code == 200
    titles = {s["key"]: s["title"] for s in client.get("/api/sources").json()}
    assert titles["fresh"] == "Fresh"


def test_put_config_is_blocked_when_readonly(client, monkeypatch):
    # READER_READONLY_CONFIG is set on the VM deployment specifically
    # because this endpoint is otherwise unauthenticated — an internet-
    # reachable arbitrary write to feeds.yaml (and, via app.state.config,
    # a live flip of llm.enabled back on, defeating its kill switch).
    from app import settings

    monkeypatch.setattr(settings, "READONLY_CONFIG", True)

    original = client.get("/api/config").json()["yaml"]
    resp = client.put("/api/config", json={"yaml": "sources: []\n"})

    assert resp.status_code == 403
    assert client.get("/api/config").json()["yaml"] == original  # untouched


def test_mark_all_read_marks_every_unread_article_on_the_source(client_multi):
    source_id = client_multi.get("/api/sources").json()[0]["id"]

    resp = client_multi.post(f"/api/sources/{source_id}/mark-all-read")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "marked": 2}

    articles = client_multi.get("/api/articles").json()
    assert all(a["is_read"] for a in articles)

    sources = client_multi.get("/api/sources").json()
    assert sources[0]["unread_count"] == 0


def test_mark_all_read_leaves_already_read_articles_alone_and_is_idempotent(client_multi):
    source_id = client_multi.get("/api/sources").json()[0]["id"]
    article_id = client_multi.get("/api/articles").json()[0]["id"]
    client_multi.post(f"/api/articles/{article_id}/read")  # pre-mark one

    resp = client_multi.post(f"/api/sources/{source_id}/mark-all-read")
    assert resp.json() == {"ok": True, "marked": 1}  # only the other one

    resp2 = client_multi.post(f"/api/sources/{source_id}/mark-all-read")
    assert resp2.json() == {"ok": True, "marked": 0}  # nothing left to mark


def test_mark_all_read_404_for_missing_source(client):
    resp = client.post("/api/sources/9999/mark-all-read")
    assert resp.status_code == 404


def test_get_article_hydrates_full_text_via_the_threaded_fetch_path(tmp_path, monkeypatch):
    # Regression test for the asyncio.to_thread wrapper in articles.py:
    # hydrate_article's fetch is synchronous (httpx.get, up to a 5s
    # timeout) and used to run directly on the event loop from this async
    # handler, blocking every other in-flight request for its duration.
    # This exercises the real HTTP -> threaded-hydrate -> its-own-SQLite-
    # connection path end to end (not just hydrate_article() in isolation,
    # which test_hydrate.py already covers) to catch exactly the kind of
    # cross-thread SQLite misuse that fix was at risk of introducing.
    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES (?, ?, ?, ?, ?)",
        ("s1", "rss", "Source One", "Test", "https://x/feed"),
    )
    source_id = conn.execute("SELECT id FROM sources WHERE key='s1'").fetchone()[0]
    conn.execute(
        """INSERT INTO articles
           (source_id, guid, url, title, excerpt, content_html, published_at, origin)
           VALUES (?, 'g1', 'https://x/full-article', 'Short One', 'short excerpt', '<p>short</p>',
                   '2026-08-01T00:00:00Z', 'feed')""",
        (source_id,),
    )
    conn.commit()
    conn.close()

    config = Config(
        sources=[
            Source(
                key="s1", type="rss", title="Source One", folder="Test",
                url="https://x/feed", fetch_full_text=True,
            )
        ]
    )
    config_path = tmp_path / "feeds.yaml"
    from app.config import to_yaml

    config_path.write_text(to_yaml(config))
    app = create_app(db_path=db_path, config=config, config_path=config_path, require_auth=False)
    client = TestClient(app)

    from pathlib import Path as _Path

    fixture_html = (_Path(__file__).parent / "fixtures" / "article_page.html").read_text()

    class FakeResponse:
        text = fixture_html

        def raise_for_status(self):
            pass

    class FakeClient:
        def get(self, *a, **kw):
            return FakeResponse()

    monkeypatch.setattr("app.ingest.hydrate._shared_client", FakeClient())

    article_id = client.get("/api/articles").json()[0]["id"]
    resp = client.get(f"/api/articles/{article_id}")

    assert resp.status_code == 200
    assert "first real paragraph" in resp.json()["content_html"]
    assert "first real paragraph" in resp.json()["excerpt"]
    assert resp.json()["hydrated_at"] is not None


def test_mark_all_read_articles_marks_unread_across_every_source(tmp_path):
    # Distinct from test_mark_all_read_marks_every_unread_article_on_the_source
    # above (sources.mark_all_read, scoped to one source) — this is the
    # Unread-saved-view-level bulk action, articles.mark_all_read, spanning
    # every source at once. Two sources needed to actually prove "every",
    # not just "the one source client_multi happens to seed".
    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES ('s1', 'rss', 'Source One', 'Test', 'https://x/feed')"
    )
    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES ('s2', 'rss', 'Source Two', 'Test', 'https://x/feed2')"
    )
    s1 = conn.execute("SELECT id FROM sources WHERE key='s1'").fetchone()[0]
    s2 = conn.execute("SELECT id FROM sources WHERE key='s2'").fetchone()[0]
    conn.execute(
        "INSERT INTO articles (source_id, guid, url, title, excerpt, content_html, published_at, origin) "
        "VALUES (?, 'g1', 'https://x/1', 'A1', 'e', '<p>b</p>', '2026-08-01T00:00:00Z', 'feed')",
        (s1,),
    )
    conn.execute(
        "INSERT INTO articles (source_id, guid, url, title, excerpt, content_html, published_at, origin) "
        "VALUES (?, 'g2', 'https://x/2', 'A2', 'e', '<p>b</p>', '2026-08-01T00:00:00Z', 'feed')",
        (s2,),
    )
    conn.commit()
    conn.close()

    config = Config(
        sources=[
            Source(key="s1", type="rss", title="Source One", folder="Test", url="https://x/feed"),
            Source(key="s2", type="rss", title="Source Two", folder="Test", url="https://x/feed2"),
        ]
    )
    config_path = tmp_path / "feeds.yaml"
    from app.config import to_yaml

    config_path.write_text(to_yaml(config))
    client = TestClient(create_app(db_path=db_path, config=config, config_path=config_path, require_auth=False))

    resp = client.post("/api/articles/mark-all-read")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "marked": 2}

    articles = client.get("/api/articles").json()
    assert all(a["is_read"] for a in articles)

    sources = client.get("/api/sources").json()
    assert all(s["unread_count"] == 0 for s in sources)

    # Idempotent — nothing left to mark on a second call.
    resp2 = client.post("/api/articles/mark-all-read")
    assert resp2.json() == {"ok": True, "marked": 0}


def test_mark_all_read_route_does_not_collide_with_article_id_route(client):
    # /api/articles/mark-all-read must be matched by its own literal route,
    # not fall through to /api/articles/{article_id} and try int("mark-all-read").
    resp = client.post("/api/articles/mark-all-read")
    assert resp.status_code == 200


def test_removing_a_source_from_config_hides_it_from_sidebar_but_keeps_its_articles(client):
    # End-to-end version of the reported bug: removing a source from
    # feeds.yaml (via PUT /api/config) must make it disappear from
    # GET /api/sources (the sidebar) immediately, without deleting its
    # already-fetched articles — they stay reachable by id and get marked
    # read by reconcile_read_state (covered separately in test_refresh.py).
    sources_before = client.get("/api/sources").json()
    assert any(s["key"] == "s1" for s in sources_before)
    article_id = client.get("/api/articles").json()[0]["id"]

    resp = client.put("/api/config", json={"yaml": "sources: []\n"})
    assert resp.status_code == 200
    assert resp.json()["reconciled"] == 1  # the one seeded article, now read

    sources_after = client.get("/api/sources").json()
    assert sources_after == []  # gone from the sidebar

    detail = client.get(f"/api/articles/{article_id}")
    assert detail.status_code == 200  # still in the DB, still directly reachable
    assert detail.json()["is_read"] is True


def test_update_source_edits_title_folder_and_url(client):
    source_id = client.get("/api/sources").json()[0]["id"]

    resp = client.put(
        f"/api/sources/{source_id}",
        json={
            "title": "Renamed Source",
            "folder": "New Folder",
            "url": "https://x/new-feed",
            "fetch_full_text": True,
            "rules": [],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    sources = client.get("/api/sources").json()
    assert sources[0]["title"] == "Renamed Source"
    assert sources[0]["folder"] == "New Folder"

    config_yaml = client.get("/api/config").json()["yaml"]
    assert "https://x/new-feed" in config_yaml
    assert "fetch_full_text: true" in config_yaml


def test_update_source_keeps_yaml_only_content_selector(client):
    # The source form has no content_selector field, so saving it must not
    # drop one set in YAML.
    yaml = client.get("/api/config").json()["yaml"]
    yaml = yaml.replace("  url: https://x/feed\n", "  url: https://x/feed\n  content_selector: div.body-block\n", 1)
    assert client.put("/api/config", json={"yaml": yaml}).status_code == 200
    source_id = client.get("/api/sources").json()[0]["id"]
    assert client.get(f"/api/sources/{source_id}").json()["content_selector"] == "div.body-block"

    resp = client.put(
        f"/api/sources/{source_id}",
        json={"title": "Renamed", "folder": "Test", "url": "https://x/feed", "fetch_full_text": True, "rules": []},
    )
    assert resp.status_code == 200
    assert "content_selector: div.body-block" in client.get("/api/config").json()["yaml"]


def test_update_source_ignores_key_and_type_in_request_body(client):
    # key/type are identity, locked to the existing entry regardless of
    # what the request sends — changing either would orphan dedup/history.
    source_id = client.get("/api/sources").json()[0]["id"]

    resp = client.put(
        f"/api/sources/{source_id}",
        json={
            "key": "attempted-rename",
            "type": "imap",
            "title": "Still RSS",
            "folder": "Test",
            "url": "https://x/feed",
        },
    )
    assert resp.status_code == 200

    sources = client.get("/api/sources").json()
    assert sources[0]["key"] == "s1"  # unchanged
    assert sources[0]["type"] == "rss"  # unchanged


def test_update_source_404_for_missing_id(client):
    resp = client.put("/api/sources/9999", json={"title": "X", "folder": "F", "url": "https://x"})
    assert resp.status_code == 404


def test_update_source_rejects_invalid_regex(client):
    source_id = client.get("/api/sources").json()[0]["id"]
    resp = client.put(
        f"/api/sources/{source_id}",
        json={
            "title": "S",
            "folder": "F",
            "url": "https://x/feed",
            "rules": [{"action": "include", "field": "title", "pattern": "(unclosed"}],
        },
    )
    assert resp.status_code == 400


def test_update_source_reconciles_read_state_when_rules_tighten(client):
    source_id = client.get("/api/sources").json()[0]["id"]
    # Seeded article's title is "Hello World" — a rule requiring "xyz" in
    # the title makes it fail immediately.
    resp = client.put(
        f"/api/sources/{source_id}",
        json={
            "title": "Source One",
            "folder": "Test",
            "url": "https://x/feed",
            "rules": [{"action": "include", "field": "title", "pattern": "xyz"}],
        },
    )
    assert resp.json()["reconciled"] == 1

    article = client.get("/api/articles").json()[0]
    assert article["is_read"] is True


def test_remove_source_hides_it_but_keeps_its_articles(client):
    source_id = client.get("/api/sources").json()[0]["id"]
    article_id = client.get("/api/articles").json()[0]["id"]

    resp = client.delete(f"/api/sources/{source_id}")
    assert resp.status_code == 200
    assert resp.json()["reconciled"] == 1

    assert client.get("/api/sources").json() == []  # gone from sidebar

    detail = client.get(f"/api/articles/{article_id}")
    assert detail.status_code == 200  # still reachable directly
    assert detail.json()["is_read"] is True

    config_yaml = client.get("/api/config").json()["yaml"]
    assert "s1" not in config_yaml


def test_remove_source_404_for_missing_id(client):
    resp = client.delete("/api/sources/9999")
    assert resp.status_code == 404


def test_add_source_accepts_imap_type(client):
    resp = client.post(
        "/api/sources",
        json={
            "key": "a-newsletter",
            "type": "imap",
            "title": "A Newsletter",
            "folder": "Newsletters",
            "query": "from:sender@example.com newer_than:30d",
        },
    )
    assert resp.status_code == 201

    sources = client.get("/api/sources").json()
    keys = {s["key"]: s["type"] for s in sources}
    assert keys["a-newsletter"] == "imap"


def test_write_endpoints_respect_readonly_config(client, monkeypatch):
    from app import settings

    monkeypatch.setattr(settings, "READONLY_CONFIG", True)
    source_id = client.get("/api/sources").json()[0]["id"]

    assert client.post("/api/sources", json={"key": "x", "type": "rss", "title": "X", "folder": "F", "url": "https://x"}).status_code == 403
    assert client.put(f"/api/sources/{source_id}", json={"title": "X", "folder": "F", "url": "https://x"}).status_code == 403
    assert client.delete(f"/api/sources/{source_id}").status_code == 403


def test_get_source_returns_full_config_detail(client):
    source_id = client.get("/api/sources").json()[0]["id"]
    resp = client.get(f"/api/sources/{source_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["key"] == "s1"
    assert body["url"] == "https://x/feed"
    assert body["rules"] == []
    assert "unread_count" in body


def test_get_source_404_for_missing_id(client):
    resp = client.get("/api/sources/9999")
    assert resp.status_code == 404


# --- Multi-account (2026-08-31) -------------------------------------------
# Everything above runs with require_auth=False, i.e. as one implicit
# account. These run trusted_header with two real accounts against one
# app and one DB, which is the only place the end-to-end isolation story
# — middleware -> current_user_id -> store -> JSON — is actually
# exercised. (Consolidated login, 2026-09-05: identity now comes from an
# X-Remote-Email header, not a session cookie — see docs/WORKLOG.md.)


@pytest.fixture()
def two_account_clients(tmp_path, monkeypatch):
    from tests.conftest import seed_user

    monkeypatch.setenv("READER_AUTH_MODE", "required")
    monkeypatch.setenv("READER_ALLOWED_EMAILS", "alice@example.com,bob@example.com")

    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.execute("UPDATE users SET username = 'alice', email = 'alice@example.com' WHERE id = 1")
    conn.execute(
        "INSERT INTO sources (key, type, title, folder, url) VALUES (?, ?, ?, ?, ?)",
        ("s1", "rss", "Source One", "Test", "https://x/feed"),
    )
    source_id = conn.execute("SELECT id FROM sources WHERE key='s1'").fetchone()[0]
    for n in (1, 2):
        conn.execute(
            """INSERT INTO articles
               (source_id, guid, url, title, excerpt, content_html, published_at, origin)
               VALUES (?, ?, ?, ?, '', '<p>Body</p>', ?, 'feed')""",
            (source_id, f"g{n}", f"https://x/{n}", f"Post {n}", f"2026-08-0{n}T00:00:00Z"),
        )
    conn.commit()
    bob_id = seed_user(conn, "bob")
    conn.execute("UPDATE users SET email = 'bob@example.com' WHERE id = ?", (bob_id,))
    conn.commit()
    conn.close()

    from app.config import to_yaml

    config = Config(
        sources=[Source(key="s1", type="rss", title="Source One", folder="Test", url="https://x/feed")]
    )
    config_path = tmp_path / "feeds.yaml"
    config_path.write_text(to_yaml(config))
    app = create_app(db_path=db_path, config=config, config_path=config_path, require_auth=True)

    def signed_in(email):
        return TestClient(app, headers={"X-Remote-Email": email})

    return signed_in("alice@example.com"), signed_in("bob@example.com")


def test_two_accounts_track_read_and_starred_state_independently(two_account_clients):
    alice, bob = two_account_clients

    article_id = alice.get("/api/articles").json()[0]["id"]
    assert alice.post(f"/api/articles/{article_id}/read").status_code == 200
    assert alice.post(f"/api/articles/{article_id}/star").json() == {"is_starred": True}

    def unread(client):
        return {a["title"] for a in client.get("/api/articles?view=unread").json()}

    assert unread(alice) == {"Post 1"}
    assert unread(bob) == {"Post 1", "Post 2"}
    assert [a["title"] for a in alice.get("/api/articles?view=starred").json()] == ["Post 2"]
    assert bob.get("/api/articles?view=starred").json() == []
    assert bob.get(f"/api/articles/{article_id}").json()["is_read"] is False

    assert alice.get("/api/sources").json()[0]["unread_count"] == 1
    assert bob.get("/api/sources").json()[0]["unread_count"] == 2


def test_mark_all_read_only_empties_the_requesting_accounts_inbox(two_account_clients):
    alice, bob = two_account_clients

    assert alice.post("/api/articles/mark-all-read").json()["marked"] == 2

    assert alice.get("/api/sources").json()[0]["unread_count"] == 0
    assert bob.get("/api/sources").json()[0]["unread_count"] == 2
    # And bob's own sweep still has everything to do.
    source_id = bob.get("/api/sources").json()[0]["id"]
    assert bob.post(f"/api/sources/{source_id}/mark-all-read").json()["marked"] == 2


def test_toggle_read_is_per_account(two_account_clients):
    alice, bob = two_account_clients
    article_id = alice.get("/api/articles").json()[0]["id"]

    assert alice.post(f"/api/articles/{article_id}/toggle-read").json() == {"is_read": True}
    assert bob.post(f"/api/articles/{article_id}/toggle-read").json() == {"is_read": True}
    assert alice.post(f"/api/articles/{article_id}/toggle-read").json() == {"is_read": False}

    assert alice.get(f"/api/articles/{article_id}").json()["is_read"] is False
    assert bob.get(f"/api/articles/{article_id}").json()["is_read"] is True


# Consolidated login, 2026-09-05: in `optional` mode an anonymous request
# must be able to read, but every write must 401 cleanly rather than 500
# on a NULL user_id — see docs/WORKLOG.md and require_user_id in
# app/api/_common.py.


@pytest.fixture()
def anon_client(tmp_path):
    """require_auth=True, mode=optional, no X-Remote-Email header sent —
    the anonymous-write path each test below exercises."""
    import os

    os.environ["READER_AUTH_MODE"] = "optional"
    os.environ["READER_ALLOWED_EMAILS"] = "alice@example.com"
    try:
        db_path = tmp_path / "reader.db"
        conn = connect(db_path)
        init_schema(conn)
        conn.execute(
            "INSERT INTO sources (key, type, title, folder, url) VALUES (?, ?, ?, ?, ?)",
            ("s1", "rss", "Source One", "Test", "https://x/feed"),
        )
        source_id = conn.execute("SELECT id FROM sources WHERE key='s1'").fetchone()[0]
        conn.execute(
            """INSERT INTO articles
               (source_id, guid, url, title, excerpt, content_html, published_at, origin)
               VALUES (?, 'g1', 'https://x/1', 'Hello World', 'An excerpt', '<p>Body</p>',
                       '2026-08-01T00:00:00Z', 'feed')""",
            (source_id,),
        )
        conn.commit()
        conn.close()

        from app.config import to_yaml

        config = Config(sources=[Source(key="s1", type="rss", title="Source One", folder="Test", url="https://x/feed")])
        config_path = tmp_path / "feeds.yaml"
        config_path.write_text(to_yaml(config))
        app = create_app(db_path=db_path, config=config, config_path=config_path, require_auth=True)
        yield TestClient(app), source_id
    finally:
        os.environ.pop("READER_AUTH_MODE", None)
        os.environ.pop("READER_ALLOWED_EMAILS", None)


def test_anonymous_reads_succeed_in_optional_mode(anon_client):
    client, _source_id = anon_client
    sources = client.get("/api/sources")
    assert sources.status_code == 200
    # Anonymous mode intentionally omits the article-count aggregate; zero
    # keeps the shared response shape while hiding every unread badge.
    assert sources.json()[0]["unread_count"] == 0
    assert client.get("/api/articles").status_code == 200
    article_id = client.get("/api/articles").json()[0]["id"]
    assert client.get(f"/api/articles/{article_id}").status_code == 200


def test_anonymous_article_open_does_not_hydrate(anon_client, monkeypatch):
    client, _source_id = anon_client
    config = client.app.state.config
    source = msgspec.structs.replace(config.sources[0], fetch_full_text=True)
    client.app.state.config = msgspec.structs.replace(config, sources=[source])
    calls = []

    def should_not_hydrate(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("anonymous reads must not hydrate")

    monkeypatch.setattr("app.api.articles.hydrate_article", should_not_hydrate)
    article_id = client.get("/api/articles").json()[0]["id"]

    assert client.get(f"/api/articles/{article_id}").status_code == 200
    assert calls == []


def test_anonymous_writes_401_in_optional_mode(anon_client):
    client, source_id = anon_client
    article_id = client.get("/api/articles").json()[0]["id"]

    assert client.post("/api/sources", json={}).status_code == 401
    assert client.put(f"/api/sources/{source_id}", json={}).status_code == 401
    assert client.delete(f"/api/sources/{source_id}").status_code == 401
    assert client.post(f"/api/sources/{source_id}/mark-all-read").status_code == 401
    assert client.post("/api/articles/mark-all-read").status_code == 401
    assert client.post(f"/api/articles/{article_id}/read").status_code == 401
    assert client.post(f"/api/articles/{article_id}/star").status_code == 401
    assert client.post(f"/api/articles/{article_id}/toggle-read").status_code == 401
    assert client.post(f"/api/articles/{article_id}/summarize").status_code == 401
    assert client.put("/api/config", json={"yaml": "sources: []"}).status_code == 401
    assert client.post("/api/refresh").status_code == 401


# --- web feed builder (POST /api/webfeed/preview) ---------------------------

from pathlib import Path as _Path

from app.api import webfeed as _webfeed
from app.netsafety import SafeFetch as _SafeFetch
from app.netsafety import SsrfBlocked as _SsrfBlocked

_FIXTURES = _Path(__file__).parent / "fixtures"


def _fake_fetch(body: bytes, content_type="text/html; charset=utf-8", status=200, final_url=None):
    def fetch(url, **_kwargs):
        return _SafeFetch(url=final_url or url, status=status, content_type=content_type, body=body)

    return fetch


def test_webfeed_preview_returns_ranked_candidates(client, monkeypatch):
    monkeypatch.setattr(_webfeed, "safe_get", _fake_fetch((_FIXTURES / "webpage_blog_list.html").read_bytes()))

    resp = client.post("/api/webfeed/preview", json={"url": "https://acme.example/blog"})

    assert resp.status_code == 200
    data = resp.json()
    assert data["page_title"] == "Acme Engineering Blog"
    top = data["candidates"][0]
    assert top["count"] == 4
    assert top["items"][0]["title"] == "Scaling Postgres to a billion rows"
    assert top["items"][0]["url"] == "https://acme.example/blog/scaling-postgres-to-a-billion-rows"


def test_webfeed_preview_adds_https_when_scheme_missing(client, monkeypatch):
    seen = []

    def fetch(url, **_kwargs):
        seen.append(url)
        return _SafeFetch(url=url, status=200, content_type="text/html", body=b"<html></html>")

    monkeypatch.setattr(_webfeed, "safe_get", fetch)
    client.post("/api/webfeed/preview", json={"url": "acme.example/blog"})
    assert seen == ["https://acme.example/blog"]


def test_webfeed_preview_with_custom_selector_puts_it_first(client, monkeypatch):
    monkeypatch.setattr(_webfeed, "safe_get", _fake_fetch((_FIXTURES / "webpage_blog_list.html").read_bytes()))

    resp = client.post(
        "/api/webfeed/preview",
        json={"url": "https://acme.example/blog", "selector": "aside a"},
    )

    first = resp.json()["candidates"][0]
    assert first["selector"] == "aside a"
    assert first["custom"] is True
    assert first["count"] == 2


def test_webfeed_preview_resolves_links_against_the_final_redirected_url(client, monkeypatch):
    monkeypatch.setattr(
        _webfeed,
        "safe_get",
        _fake_fetch((_FIXTURES / "webpage_blog_list.html").read_bytes(), final_url="https://www.acme.example/blog/"),
    )
    resp = client.post("/api/webfeed/preview", json={"url": "https://acme.example/blog"})
    data = resp.json()
    assert data["final_url"] == "https://www.acme.example/blog/"
    assert data["candidates"][0]["items"][0]["url"].startswith("https://www.acme.example/")


def test_webfeed_preview_reports_advertised_feeds(client, monkeypatch):
    monkeypatch.setattr(_webfeed, "safe_get", _fake_fetch((_FIXTURES / "webpage_with_feed_link.html").read_bytes()))
    resp = client.post("/api/webfeed/preview", json={"url": "https://hasafeed.example/"})
    assert resp.json()["feed_links"][0] == "https://hasafeed.example/feed.xml"


def test_webfeed_preview_recognizes_a_url_that_is_itself_a_feed(client, monkeypatch):
    monkeypatch.setattr(
        _webfeed, "safe_get", _fake_fetch((_FIXTURES / "rss2.xml").read_bytes(), content_type="application/rss+xml")
    )
    resp = client.post("/api/webfeed/preview", json={"url": "https://x.example/feed"})
    assert resp.status_code == 200
    assert resp.json()["feed_links"] == ["https://x.example/feed"]
    assert resp.json()["candidates"] == []


def test_webfeed_preview_blocks_private_addresses(client, monkeypatch):
    def blocked(url, **_kwargs):
        raise _SsrfBlocked("host resolves to a non-public address")

    monkeypatch.setattr(_webfeed, "safe_get", blocked)
    resp = client.post("/api/webfeed/preview", json={"url": "http://127.0.0.1:8000/"})
    assert resp.status_code == 400


def test_webfeed_preview_real_guard_rejects_loopback(client):
    # No monkeypatch: the real safe_get must refuse before any connection.
    resp = client.post("/api/webfeed/preview", json={"url": "http://127.0.0.1:9/"})
    assert resp.status_code == 400


def test_webfeed_preview_rejects_non_html(client, monkeypatch):
    monkeypatch.setattr(_webfeed, "safe_get", _fake_fetch(b"%PDF-1.4", content_type="application/pdf"))
    resp = client.post("/api/webfeed/preview", json={"url": "https://x.example/a.pdf"})
    assert resp.status_code == 400


def test_webfeed_preview_reports_upstream_http_errors(client, monkeypatch):
    monkeypatch.setattr(_webfeed, "safe_get", _fake_fetch(b"denied", status=403))
    resp = client.post("/api/webfeed/preview", json={"url": "https://x.example/"})
    assert resp.status_code == 400
    assert "403" in resp.json()["error"]


def test_webfeed_preview_requires_url(client):
    assert client.post("/api/webfeed/preview", json={}).status_code == 400


def test_webfeed_preview_is_401_for_anonymous(anon_client):
    client, _ = anon_client
    resp = client.post("/api/webfeed/preview", json={"url": "https://acme.example/"})
    assert resp.status_code == 401


def test_webfeed_preview_falls_back_from_article_url_to_parent_section(client, monkeypatch):
    article_url = "https://www.dapenti.com/blog/more.asp?name=xilei&id=197288"
    index_url = "https://www.dapenti.com/blog/index.asp"
    article_html = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=gb2312">'
        '<link rel="alternate" type="application/rss+xml" href="http://www.dapenti.com/blog/rss2.asp?name=xilei">'
        "<title>【喷嚏图卦20261212】单篇文章</title></head>"
        "<body><p>Single article body with no repeating list.</p></body></html>"
    ).encode("gb18030")
    index_html = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=gb2312">'
        "<title>喷嚏网</title></head><body>"
        '<div id="right" class="box3">'
        '<div class="title"><p>推荐热读</p></div>'
        '<div class="title_down"><ul>'
        '<li><a href="more.asp?name=xilei&amp;id=101">热读推荐文章标题一</a></li>'
        '<li><a href="more.asp?name=xilei&amp;id=102">热读推荐文章标题二</a></li>'
        '<li><a href="more.asp?name=xilei&amp;id=103">热读推荐文章标题三</a></li>'
        "</ul></div>"
        '<div class="title"><p><a href="http://www.dapenti.com/blog/blog.asp?subjectid=70&amp;name=xilei">喷嚏图卦</a></p></div>'
        '<div class="title_down"><ul>'
        '<li><a href="more.asp?name=xilei&amp;id=197288">【喷嚏图卦20261212】单篇文章</a></li>'
        '<li><a href="more.asp?name=xilei&amp;id=197262">【喷嚏图卦20261211】昨日图卦</a></li>'
        '<li><a href="more.asp?name=xilei&amp;id=197251">【喷嚏图卦20261210】前日图卦</a></li>'
        "</ul></div></div></body></html>"
    ).encode("gb18030")

    def fake_fetch(url, **_kwargs):
        if url == article_url:
            return _SafeFetch(url=article_url, status=200, content_type="text/html", body=article_html)
        if url == "https://www.dapenti.com/blog/":
            return _SafeFetch(url=index_url, status=200, content_type="text/html", body=index_html)
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(_webfeed, "safe_get", fake_fetch)

    resp = client.post("/api/webfeed/preview", json={"url": article_url})

    assert resp.status_code == 200
    data = resp.json()
    assert data["final_url"] == index_url
    top = data["candidates"][0]
    assert top["label"] == "喷嚏图卦"
    assert top["count"] == 3
    assert top["items"][0]["url"] == article_url
    assert top["items"][0]["title"] == "【喷嚏图卦20261212】单篇文章"


def test_add_web_source_via_structured_api(client):
    resp = client.post(
        "/api/sources",
        json={
            "key": "howard-marks-memos",
            "type": "web",
            "title": "Memos from Howard Marks",
            "folder": "Investing",
            "url": "https://www.oaktreecapital.com/insights/memos",
            "item_selector": 'a.oc-title-link[href*="/insights/memo/"]',
            "fetch_full_text": True,
        },
    )
    assert resp.status_code == 201
    source = client.app.state.config.source("howard-marks-memos")
    assert source.type == "web"
    assert source.item_selector == 'a.oc-title-link[href*="/insights/memo/"]'


def test_editing_a_web_source_selector_clears_cached_validators(client):
    client.post(
        "/api/sources",
        json={"key": "w", "type": "web", "title": "W", "folder": "F",
              "url": "https://x.example/news", "item_selector": "li a"},
    )
    conn = client.app.state.get_conn()
    conn.execute("UPDATE sources SET etag = 'e1', last_modified = 'lm1' WHERE key = 'w'")
    conn.commit()
    source_id = conn.execute("SELECT id FROM sources WHERE key = 'w'").fetchone()[0]

    detail = client.get(f"/api/sources/{source_id}").json()
    assert detail["item_selector"] == "li a"

    resp = client.put(
        f"/api/sources/{source_id}",
        json={"title": "W", "folder": "F", "url": "https://x.example/news", "item_selector": "li.item a"},
    )
    assert resp.status_code == 200
    row = conn.execute("SELECT etag, last_modified FROM sources WHERE id = ?", (source_id,)).fetchone()
    assert tuple(row) == (None, None)


def test_api_json_is_gzipped_when_the_client_accepts_it(client):
    # Apache compresses the static frontend but not application/json, so
    # this has to happen in the app (2026-10-17).
    conn = connect(client.app.state.db_path)
    for i in range(30):
        conn.execute(
            """INSERT INTO articles (source_id, guid, url, title, excerpt, origin)
               VALUES (1, ?, ?, ?, ?, 'feed')""",
            (f"gz{i}", f"https://x/gz{i}", f"Title {i}", "words " * 100),
        )
    conn.commit()
    conn.close()

    resp = client.get("/api/articles", headers={"Accept-Encoding": "gzip"})

    assert resp.headers["content-encoding"] == "gzip"
    assert len(resp.json()) == 31


def test_hashed_frontend_assets_are_cached_forever_but_index_is_revalidated(tmp_path):
    from app.main import FrontendStaticFiles

    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index-abc123.js").write_text("console.log(1)")
    (tmp_path / "index.html").write_text("<html></html>")
    app = create_app(db_path=tmp_path / "r.db", config=Config(), config_path=tmp_path / "f.yaml", require_auth=False)
    app.mount("/", FrontendStaticFiles(directory=tmp_path, html=True))
    c = TestClient(app)

    assert "immutable" in c.get("/assets/index-abc123.js").headers["cache-control"]
    assert c.get("/").headers["cache-control"] == "no-cache"


def test_refresh_responds_without_waiting_for_hydration(client, monkeypatch):
    # Hydration is handed to hydrate_in_background with this refresh's
    # scope instead of running inside refresh_all.
    import app.api.refresh_api as refresh_api

    calls = []
    monkeypatch.setattr(refresh_api, "refresh_all", lambda conn, sources, **kw: calls.append(kw) or {"sources": []})
    monkeypatch.setattr(refresh_api, "hydrate_in_background", lambda db, scope, selectors=None: calls.append(scope))

    assert client.post("/api/refresh").status_code == 200
    assert calls[0]["hydrate"] is False
    assert calls[1] == {"s1": False}


def test_summarize_goes_through_the_claude_slot(monkeypatch, tmp_path):
    # Summarize must share the one-at-a-time slot with chat: with the slot
    # held and no room to wait, it answers 503 busy and never runs claude.
    from app.api import articles
    from app.claude_cli import ClaudeSlot

    busy = ClaudeSlot(max_waiting=0)
    busy._lock.acquire()
    monkeypatch.setattr(articles, "CLAUDE_SLOT", busy)
    monkeypatch.setattr(articles, "summarize_text", lambda *a, **k: pytest.fail("claude ran"))
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]

    resp = test_client.post(f"/api/articles/{article_id}/summarize")
    assert resp.status_code == 503
    assert "busy" in resp.json()["error"]


# --- article chat -----------------------------------------------------------


def _fake_chat_turn(calls=None, answer="<p>Because.</p>"):
    """Stands in for app.chat.chat_turn: records kwargs, saves through the
    real store so GET reads real rows."""
    from app import store

    def fake(conn, user_id, article_id, content_html, question, cwd, timeout, **kwargs):
        if calls is not None:
            calls.append({"user_id": user_id, "question": question, "cwd": cwd, "timeout": timeout})
        return store.save_chat_turn(conn, user_id, article_id, "sid", question, answer)

    return fake


def test_chat_is_read_only_when_llm_disabled(client):
    from app import store

    article_id = client.get("/api/articles").json()[0]["id"]
    conn = client.app.state.get_conn()
    try:
        saved = store.save_chat_turn(conn, 1, article_id, "s1", "Original question", "<p>Original answer</p>")
    finally:
        conn.close()
    path = f"/api/articles/{article_id}/chat"
    assert client.get(path).json()["messages"] == saved
    assert client.post(path, json={"question": "Q"}).status_code == 404


def test_chat_401_when_anonymous(anon_client):
    client, _ = anon_client
    article_id = client.get("/api/articles").json()[0]["id"]
    assert client.get(f"/api/articles/{article_id}/chat").status_code == 401
    assert client.post(f"/api/articles/{article_id}/chat", json={"question": "Q"}).status_code == 401
    assert client.post("/api/questions", json={}).status_code == 401
    assert client.get(f"/api/questions/{article_id}").status_code == 401


def test_chat_404_for_unknown_article(monkeypatch, tmp_path):
    from app.api import articles

    monkeypatch.setattr(articles, "chat_turn", lambda *a, **k: pytest.fail("claude ran"))
    test_client = _client_with_llm_enabled(tmp_path)
    assert test_client.get("/api/articles/9999/chat").status_code == 404
    assert test_client.post("/api/articles/9999/chat", json={"question": "Q"}).status_code == 404


@pytest.mark.parametrize("body", [{"question": ""}, {"question": "   "}, {"question": "x" * 2001}, {}, {"question": 5}])
def test_chat_post_validates_question(monkeypatch, tmp_path, body):
    from app.api import articles

    monkeypatch.setattr(articles, "chat_turn", lambda *a, **k: pytest.fail("claude ran"))
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]
    assert test_client.post(f"/api/articles/{article_id}/chat", json=body).status_code == 400


def test_chat_post_then_get_roundtrip(monkeypatch, tmp_path):
    from app.api import articles

    monkeypatch.setattr(articles, "chat_turn", _fake_chat_turn())
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]

    resp = test_client.post(f"/api/articles/{article_id}/chat", json={"question": "  Why?  "})
    assert resp.status_code == 200
    posted = resp.json()["messages"]
    assert [(m["role"], m["body"]) for m in posted] == [("user", "Why?"), ("assistant", "<p>Because.</p>")]

    got = test_client.get(f"/api/articles/{article_id}/chat").json()["messages"]
    assert got == posted


def test_chat_post_503_on_claude_error(monkeypatch, tmp_path):
    from app.api import articles
    from app.claude_cli import ClaudeError

    def boom(*a, **k):
        raise ClaudeError("claude exited 2: boom")

    monkeypatch.setattr(articles, "chat_turn", boom)
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]

    resp = test_client.post(f"/api/articles/{article_id}/chat", json={"question": "Q"})
    assert resp.status_code == 503
    assert "boom" in resp.json()["error"]
    assert test_client.get(f"/api/articles/{article_id}/chat").json()["messages"] == []


def test_chat_post_usage_limit_message(monkeypatch, tmp_path):
    from app.api import articles
    from app.claude_cli import ClaudeError

    def limited(*a, **k):
        raise ClaudeError("claude reported an error: Claude AI usage limit reached|1794200000")

    monkeypatch.setattr(articles, "chat_turn", limited)
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]

    resp = test_client.post(f"/api/articles/{article_id}/chat", json={"question": "Q"})
    assert resp.status_code == 503
    assert resp.json()["error"] == "Claude usage limit reached — try later"


def test_article_keeps_one_chat_and_shows_both_questions_in_history(monkeypatch, tmp_path):
    from app.api import articles

    monkeypatch.setattr(articles, "chat_turn", _fake_chat_turn())
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]
    path = f"/api/articles/{article_id}/chat"
    first = test_client.post(path, json={"question": "Original question"}).json()["messages"]
    second = test_client.post(path, json={"question": "Follow-up"}).json()["messages"]

    assert test_client.delete(path).status_code == 405
    transcript = test_client.get(path)
    assert transcript.headers["Cache-Control"] == "private, no-store"
    assert transcript.json()["messages"] == first + second
    listing = test_client.post("/api/questions", json={"q": "original", "limit": 1})
    assert not listing.request.url.query
    assert listing.headers["Cache-Control"] == "private, no-store"
    row, = listing.json()
    assert (row["article_id"], row["question_count"], row["preview"]) == (article_id, 2, "Original question")
    questions = test_client.get(f"/api/questions/{article_id}").json()
    assert [q["id"] for q in questions] == [first[0]["id"], second[0]["id"]]
    assert [q["answer_html"] for q in questions] == ["<p>Because.</p>"] * 2


def test_chat_is_per_user(monkeypatch, two_account_clients):
    from app.api import articles
    from app.config import Config, LLMSettings

    alice, bob = two_account_clients
    alice.app.state.config = Config(llm=LLMSettings(enabled=True), sources=alice.app.state.config.sources)
    monkeypatch.setattr(articles, "chat_turn", _fake_chat_turn())
    article_id = alice.get("/api/articles").json()[0]["id"]

    alice.post(f"/api/articles/{article_id}/chat", json={"question": "Alice asks"})
    assert bob.get(f"/api/articles/{article_id}/chat").json()["messages"] == []
    assert len(alice.get(f"/api/articles/{article_id}/chat").json()["messages"]) == 2
    assert len(alice.get(f"/api/questions/{article_id}").json()) == 1
    assert bob.post("/api/questions", json={}).json() == []
    assert bob.get(f"/api/questions/{article_id}").json() == []


def test_chat_post_passes_cwd_and_deadline(monkeypatch, tmp_path):
    from app.api import articles

    calls = []
    monkeypatch.setattr(articles, "chat_turn", _fake_chat_turn(calls))
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]
    test_client.post(f"/api/articles/{article_id}/chat", json={"question": "Q"})

    assert calls[0]["cwd"] == str(tmp_path / "claude-chat")
    assert (tmp_path / "claude-chat").is_dir()
    assert 0 < calls[0]["timeout"] <= 300


def _in_flight_client(monkeypatch, tmp_path):
    from app.api import articles

    monkeypatch.setattr(articles, "chat_turn", lambda *a, **k: pytest.fail("claude ran"))
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]
    return test_client.app.state.chat_in_flight, test_client, article_id


def test_chat_post_409_while_same_thread_in_flight(monkeypatch, tmp_path):
    in_flight, test_client, article_id = _in_flight_client(monkeypatch, tmp_path)
    in_flight.start(1, article_id, "First?")
    try:
        resp = test_client.post(f"/api/articles/{article_id}/chat", json={"question": "Again?"})
        assert resp.status_code == 409
    finally:
        in_flight.finish(1, article_id)


def test_chat_get_reports_pending_question(monkeypatch, tmp_path):
    in_flight, test_client, article_id = _in_flight_client(monkeypatch, tmp_path)
    assert test_client.get(f"/api/articles/{article_id}/chat").json()["pending"] is None
    in_flight.start(1, article_id, "First?")
    try:
        assert test_client.get(f"/api/articles/{article_id}/chat").json()["pending"] == "First?"
    finally:
        in_flight.finish(1, article_id)


def test_chat_in_flight_cleared_after_success_and_failure(monkeypatch, tmp_path):
    from app.api import articles
    from app.claude_cli import ClaudeError

    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]
    monkeypatch.setattr(articles, "chat_turn", _fake_chat_turn())
    test_client.post(f"/api/articles/{article_id}/chat", json={"question": "Q"})
    assert test_client.get(f"/api/articles/{article_id}/chat").json()["pending"] is None

    def boom(*a, **k):
        raise ClaudeError("x")

    monkeypatch.setattr(articles, "chat_turn", boom)
    test_client.post(f"/api/articles/{article_id}/chat", json={"question": "Q"})
    assert test_client.get(f"/api/articles/{article_id}/chat").json()["pending"] is None


def test_summarize_waiting_click_reuses_the_summary_just_made(monkeypatch, tmp_path):
    # Two clicks on one article: both pass the "already summarized?" check
    # before either finishes, then queue on the Claude slot. The second
    # must return the first one's summary, not run claude again.
    from app.api import articles
    from app.db import connect

    calls = []

    def fake_summarize_text(text, word_count, **kwargs):
        calls.append(text)
        return "<p>Only once</p>"

    monkeypatch.setattr(articles, "summarize_text", fake_summarize_text)
    test_client = _client_with_llm_enabled(tmp_path)
    article_id = test_client.get("/api/articles").json()[0]["id"]

    conn = connect(tmp_path / "reader.db")
    first = articles._run_summarize(conn, article_id, "<p>Body text</p>")
    second = articles._run_summarize(conn, article_id, "<p>Body text</p>")

    assert len(calls) == 1
    assert second == first


# SSE summary generation shares the same auth, persistence and Claude slot as
# the JSON endpoint; transport disconnects must not cause duplicate work.
def _summary_events(response):
    import json
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def test_chat_stream_returns_partial_and_persists_final_turn(monkeypatch, tmp_path):
    from app import store
    from app.api import articles

    def stream(conn, user_id, article_id, text, question, *, publish, **kwargs):
        publish("<p>First point</p>")
        return store.save_chat_turn(conn, user_id, article_id, "s1", question, "<p>Complete answer</p>")

    monkeypatch.setattr(articles, "chat_turn", stream)
    client = _client_with_llm_enabled(tmp_path)
    article_id = client.get("/api/articles").json()[0]["id"]
    path = f"/api/articles/{article_id}/chat"
    response = client.post(path, json={"question": "Q"}, headers={"Accept": "text/event-stream"})
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "private, no-store, no-transform"
    events = _summary_events(response)
    assert {"type": "progress", "answer_html": "<p>First point</p>"} in events
    assert events[-1]["type"] == "done"
    thread = client.get(path).json()
    assert thread["pending"] is None
    assert thread["pending_status"] is None
    assert thread["messages"] == events[-1]["messages"]


def test_chat_stream_emits_searching_status_and_forwards_tavily_key(monkeypatch, tmp_path):
    import threading
    import time
    from app import settings, store
    from app.api import articles

    seen = {}
    searching = threading.Event()
    release = threading.Event()

    def stream(conn, user_id, article_id, text, question, *, publish, on_status=None, tavily_api_key=None, **kwargs):
        seen["tavily_api_key"] = tavily_api_key
        if on_status:
            on_status("searching")
        searching.set()
        assert release.wait(5)
        if on_status:
            on_status(None)
        publish("<p>From the web.</p>")
        time.sleep(0.15)
        return store.save_chat_turn(conn, user_id, article_id, "s1", question, "<p>From the web.</p>")

    monkeypatch.setattr(settings, "TAVILY_API_KEY", "tvly-live-key")
    monkeypatch.setattr(articles, "chat_turn", stream)
    client = _client_with_llm_enabled(tmp_path)
    article_id = client.get("/api/articles").json()[0]["id"]
    path = f"/api/articles/{article_id}/chat"

    poll_result = {}

    def poll_while_searching():
        assert searching.wait(5)
        time.sleep(0.15)
        poll_result["thread"] = client.get(path).json()
        release.set()

    poller = threading.Thread(target=poll_while_searching)
    poller.start()
    response = client.post(path, json={"question": "Latest update?"}, headers={"Accept": "text/event-stream"})
    poller.join(5)

    assert seen["tavily_api_key"] == "tvly-live-key"
    assert poll_result["thread"]["pending"] == "Latest update?"
    assert poll_result["thread"]["pending_status"] == "searching"
    events = _summary_events(response)
    assert {"type": "progress", "answer_html": "", "status": "searching"} in events
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_chat_stream_keeps_answering_after_disconnect(monkeypatch, tmp_path, fails):
    import asyncio
    import threading
    from types import SimpleNamespace
    from app import store
    from app.api import articles

    release = threading.Event()
    snapshot = "<p>First point</p>"

    def stream(conn, user_id, article_id, text, question, *, publish, **kwargs):
        publish(snapshot)
        assert release.wait(5)
        if fails:
            raise articles.ClaudeError("Turn failed.")
        return store.save_chat_turn(conn, user_id, article_id, "s1", question, "<p>Complete answer</p>")

    monkeypatch.setattr(articles, "chat_turn", stream)
    client = _client_with_llm_enabled(tmp_path)
    article_id = client.get("/api/articles").json()[0]["id"]
    article = client.get(f"/api/articles/{article_id}").json()
    job = articles.GenerationJob()
    in_flight = client.app.state.chat_in_flight
    assert in_flight.start(1, article_id, "Q", job)
    articles._start_chat_task(SimpleNamespace(app=client.app), job, 1, article, "Q", streaming=True)
    response = articles._generation_response(job, "answer_html")
    try:
        while snapshot not in await asyncio.wait_for(response.body_iterator.__anext__(), 5):
            pass
        await response.body_iterator.aclose()
        assert in_flight.snapshot(1, article_id) == ("Q", snapshot, None)
        assert in_flight.snapshot(2, article_id) == (None, "", None)
        assert not in_flight.start(1, article_id, "Q")
    finally:
        release.set()
        await asyncio.wait_for(job.task, 5)
    thread = client.get(f"/api/articles/{article_id}/chat").json()
    if fails:
        assert thread["messages"] == []
        assert thread["failed"] == {"question": "Q", "answer_html": snapshot, "error": "Turn failed."}
        assert in_flight.snapshot(2, article_id) == (None, "", None)
        assert in_flight.start(1, article_id, "Q")
        assert in_flight.snapshot(1, article_id) == ("Q", "", None)
        in_flight.finish(1, article_id)
    else:
        assert thread["failed"] is None
        assert [m["body"] for m in thread["messages"]] == ["Q", "<p>Complete answer</p>"]


@pytest.mark.parametrize("endpoint", ["chat", "summarize"])
def test_generation_uses_the_hydrated_body_on_cold_open(monkeypatch, tmp_path, endpoint):
    from app import store
    from app.api import articles
    client = _client_with_llm_enabled(tmp_path)
    article_id = client.get("/api/articles").json()[0]["id"]
    full_html = "<h2>Full heading</h2><p>Full body.</p>"

    def hydrate(conn, article_id, fetch_full_text, **kwargs):
        conn.execute("UPDATE articles SET content_html = ? WHERE id = ?", (full_html, article_id))
        conn.commit()
        return {"content_html": full_html}

    def chat(conn, user_id, article_id, content_html, question, **kwargs):
        assert content_html == full_html
        return store.save_chat_turn(conn, user_id, article_id, "s1", question, "<p>Answer</p>")

    def summarize(text, word_count, **kwargs):
        assert text == "Full heading\nFull body."
        return "<p>Summary.</p>"

    monkeypatch.setattr(articles, "hydrate_article", hydrate)
    monkeypatch.setattr(articles, "chat_turn", chat)
    monkeypatch.setattr(articles, "summarize_text", summarize)
    assert client.post(f"/api/articles/{article_id}/{endpoint}", json={"question": "Q"}).status_code == 200


def test_summary_stream_generates_persists_and_reuses_cache(monkeypatch, tmp_path):
    from app.api import articles
    calls = []

    def stream(text, count, publish, **kwargs):
        calls.append(text)
        publish("<p>First point</p>")
        return "<p>First point</p><p>Second point</p>"

    monkeypatch.setattr(articles, "summarize_stream", stream)
    client = _client_with_llm_enabled(tmp_path)
    article_id = client.get("/api/articles").json()[0]["id"]
    response = client.post(f"/api/articles/{article_id}/summarize", headers={"Accept": "text/event-stream"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache, no-transform"
    events = _summary_events(response)
    assert any(e.get("summary_html") == "<p>First point</p>" for e in events)
    assert events[-1]["type"] == "done"
    assert events[-1]["llm_summary_at"]
    detail = client.get(f"/api/articles/{article_id}").json()
    assert detail["llm_summary_html"] == events[-1]["summary_html"]
    cached = client.post(f"/api/articles/{article_id}/summarize", headers={"Accept": "text/event-stream"})
    assert cached.json()["summary_html"] == detail["llm_summary_html"]
    assert len(calls) == 1


def test_summary_stream_error_preserves_partial_without_caching(monkeypatch, tmp_path):
    from app.api import articles
    from app.claude_cli import ClaudeError

    def fail(text, count, publish, **kwargs):
        publish("<p>Readable part</p>")
        raise ClaudeError("usage limit reached")

    monkeypatch.setattr(articles, "summarize_stream", fail)
    client = _client_with_llm_enabled(tmp_path)
    article_id = client.get("/api/articles").json()[0]["id"]
    response = client.post(f"/api/articles/{article_id}/summarize", headers={"Accept": "text/event-stream"})
    events = _summary_events(response)
    assert events[-1] == {"type": "error", "error": "Claude usage limit reached — try later"}
    assert any(e.get("summary_html") == "<p>Readable part</p>" for e in events)
    assert client.get(f"/api/articles/{article_id}").json()["llm_summary_html"] is None
    assert client.app.state.summary_jobs == {}


def test_summary_stream_concurrent_readers_share_generation(monkeypatch, tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from app.api import articles
    started = threading.Event()
    release = threading.Event()
    calls = []

    def stream(text, count, publish, **kwargs):
        calls.append(1)
        publish("<p>First point</p>")
        started.set()
        assert release.wait(5)
        return "<p>First point</p><p>Done</p>"

    monkeypatch.setattr(articles, "summarize_stream", stream)
    with _client_with_llm_enabled(tmp_path) as client, ThreadPoolExecutor() as pool:
        article_id = client.get("/api/articles").json()[0]["id"]
        def request():
            return client.post(f"/api/articles/{article_id}/summarize", headers={"Accept": "text/event-stream"})
        first = pool.submit(request)
        assert started.wait(5)
        second = pool.submit(request)
        release.set()
        assert _summary_events(first.result(5))[-1]["type"] == "done"
        reply = second.result(5)
        assert (reply.json()["summary_html"] if "application/json" in reply.headers["content-type"]
                else _summary_events(reply)[-1]["summary_html"]) == "<p>First point</p><p>Done</p>"
    assert calls == [1]


def test_summary_stream_respects_disabled_llm(client):
    article_id = client.get("/api/articles").json()[0]["id"]
    assert client.post(f"/api/articles/{article_id}/summarize", headers={"Accept": "text/event-stream"}).status_code == 404


@pytest.mark.asyncio
async def test_summary_disconnect_keeps_worker_and_reconnects(monkeypatch, tmp_path):
    import asyncio
    import threading
    from types import SimpleNamespace
    from app.api import articles
    started = threading.Event()
    release = threading.Event()
    calls = []

    def stream(text, count, publish, **kwargs):
        calls.append(1)
        publish("<p>Readable partial</p>")
        started.set()
        assert release.wait(5)
        return "<p>Complete</p>"

    monkeypatch.setattr(articles, "summarize_stream", stream)
    client = _client_with_llm_enabled(tmp_path)
    article = client.get("/api/articles/1").json()
    request = SimpleNamespace(app=client.app)
    first = await articles._summary_response(request, article)
    await first.body_iterator.__anext__()
    assert await asyncio.to_thread(started.wait, 5)
    await first.body_iterator.aclose()  # browser disconnected
    job = client.app.state.summary_jobs[article["id"]]
    second = await articles._summary_response(request, article)
    assert client.app.state.summary_jobs[article["id"]] is job
    release.set()
    await asyncio.wait_for(job.task, 5)
    data = "".join([event async for event in second.body_iterator])
    assert '"type": "done"' in data
    assert '"summary_html": "<p>Complete</p>"' in data
    assert calls == [1]
    assert client.get("/api/articles/1").json()["llm_summary_html"] == "<p>Complete</p>"
