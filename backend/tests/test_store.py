"""Per-user read/starred isolation, tested at the store layer where it's
cheapest. This is the whole point of the multi-user change: two accounts
reading the same shared feed must not see each other's state.

Naming: alice is user 1 (the account pre-multi-user state migrated onto),
bob is user 2.
"""
import pytest

from app import store


@pytest.fixture
def db(two_users):
    """two_users plus one source and three articles, shared by both."""
    conn, alice, bob = two_users
    conn.execute(
        "INSERT INTO sources (key, type, title, folder) VALUES ('s1', 'rss', 'S', 'F')"
    )
    source_id = conn.execute("SELECT id FROM sources WHERE key='s1'").fetchone()[0]
    for n in (1, 2, 3):
        conn.execute(
            """INSERT INTO articles (source_id, guid, url, title, published_at, origin)
               VALUES (?, ?, ?, ?, ?, 'feed')""",
            (source_id, f"g{n}", f"https://x/{n}", f"Post {n}", f"2026-08-0{n}T00:00:00Z"),
        )
    conn.commit()
    ids = [r[0] for r in conn.execute("SELECT id FROM articles ORDER BY id")]
    return conn, alice, bob, source_id, ids


def unread_guids(conn, user_id):
    return {a["guid"] for a in store.list_articles(conn, user_id, view="unread")}


def starred_guids(conn, user_id):
    return {a["guid"] for a in store.list_articles(conn, user_id, view="starred")}


def unread_count(conn, user_id, source_id):
    return store.get_source(conn, user_id, source_id)["unread_count"]


def test_an_account_with_no_state_rows_sees_everything_unread(db):
    conn, alice, bob, source_id, _ = db
    assert unread_guids(conn, bob) == {"g1", "g2", "g3"}
    assert starred_guids(conn, bob) == set()
    assert unread_count(conn, bob, source_id) == 3
    assert store.list_sources(conn, bob)[0]["unread_count"] == 3


def test_reading_an_article_does_not_mark_it_read_for_the_other_account(db):
    conn, alice, bob, source_id, ids = db

    assert store.mark_read(conn, alice, ids[0]) is True

    assert unread_guids(conn, alice) == {"g2", "g3"}
    assert unread_guids(conn, bob) == {"g1", "g2", "g3"}
    assert unread_count(conn, alice, source_id) == 2
    assert unread_count(conn, bob, source_id) == 3
    assert store.get_article(conn, alice, ids[0])["is_read"] is True
    assert store.get_article(conn, bob, ids[0])["is_read"] is False


def test_starring_an_article_does_not_star_it_for_the_other_account(db):
    conn, alice, bob, _, ids = db

    assert store.toggle_star(conn, alice, ids[1]) == {"is_starred": True}

    assert starred_guids(conn, alice) == {"g2"}
    assert starred_guids(conn, bob) == set()
    assert store.get_article(conn, bob, ids[1])["is_starred"] is False

    assert store.toggle_star(conn, alice, ids[1]) == {"is_starred": False}
    assert starred_guids(conn, alice) == set()


def test_starring_and_reading_do_not_clobber_each_other(db):
    # Both live in one article_states row, so each write has to touch only
    # its own columns — an upsert that rewrote the whole row would reset
    # the other flag.
    conn, alice, _, _, ids = db

    store.mark_read(conn, alice, ids[0])
    store.toggle_star(conn, alice, ids[0])
    article = store.get_article(conn, alice, ids[0])
    assert (article["is_read"], article["is_starred"]) == (True, True)

    store.toggle_read(conn, alice, ids[0])  # back to unread
    article = store.get_article(conn, alice, ids[0])
    assert (article["is_read"], article["is_starred"]) == (False, True)

    store.toggle_star(conn, alice, ids[0])  # unstar
    store.mark_read(conn, alice, ids[0])
    article = store.get_article(conn, alice, ids[0])
    assert (article["is_read"], article["is_starred"]) == (True, False)


def test_mark_read_is_idempotent_and_does_not_restamp_read_at(db):
    conn, alice, _, _, ids = db

    store.mark_read(conn, alice, ids[0])
    first = store.get_article(conn, alice, ids[0])["read_at"]
    store.mark_read(conn, alice, ids[0])

    assert store.get_article(conn, alice, ids[0])["read_at"] == first


def test_mark_all_read_is_scoped_to_one_account_and_idempotent(db):
    conn, alice, bob, source_id, _ = db

    assert store.mark_all_read(conn, alice, source_id) == 3
    assert store.mark_all_read(conn, alice, source_id) == 0  # nothing left to flip

    assert unread_guids(conn, alice) == set()
    assert unread_guids(conn, bob) == {"g1", "g2", "g3"}
    assert store.mark_all_read(conn, bob, source_id) == 3  # bob's turn, full count


def test_mark_all_read_global_is_scoped_to_one_account(db):
    conn, alice, bob, source_id, ids = db
    store.mark_read(conn, alice, ids[0])

    assert store.mark_all_read_global(conn, alice) == 2  # only the still-unread two
    assert unread_count(conn, alice, source_id) == 0
    assert unread_count(conn, bob, source_id) == 3


def test_mark_all_read_returns_none_for_an_unknown_source(db):
    conn, alice, _, _, _ = db
    assert store.mark_all_read(conn, alice, 9999) is None


def test_writes_to_an_unknown_article_report_not_found(db):
    conn, alice, _, _, _ = db
    assert store.mark_read(conn, alice, 9999) is False
    assert store.toggle_read(conn, alice, 9999) is None
    assert store.toggle_star(conn, alice, 9999) is None
    assert store.get_article(conn, alice, 9999) is None


def test_summaries_are_shared_across_accounts(db):
    # Deliberate: a summary is a property of the article, generated once
    # and read by everyone. Only read/starred state is per-account.
    conn, alice, bob, _, ids = db
    store.save_summary(conn, ids[0], "<p>summary</p>")

    assert store.get_article(conn, bob, ids[0])["llm_summary_html"] == "<p>summary</p>"
    listed = {a["guid"]: a["has_summary"] for a in store.list_articles(conn, bob)}
    assert listed == {"g1": True, "g2": False, "g3": False}


def test_list_articles_filters_and_ordering_survive_the_state_join(db):
    # The join added a bound parameter ahead of every filter's placeholder,
    # so bind order is the thing most likely to have silently broken.
    conn, alice, _, source_id, ids = db
    store.mark_read(conn, alice, ids[2])

    by_source = store.list_articles(conn, alice, view="unread", source_id=source_id)
    assert [a["guid"] for a in by_source] == ["g2", "g1"]  # published_at DESC

    assert store.list_articles(conn, alice, folder="F") != []
    assert store.list_articles(conn, alice, folder="nope") == []
    assert [a["guid"] for a in store.list_articles(conn, alice, limit=1)] == ["g3"]
    assert [a["guid"] for a in store.list_articles(conn, alice, limit=1, offset=1)] == ["g2"]


def test_list_sources_valid_keys_filter_still_binds_correctly(db):
    conn, alice, _, _, ids = db
    store.mark_read(conn, alice, ids[0])

    assert [s["key"] for s in store.list_sources(conn, alice, valid_keys={"s1"})] == ["s1"]
    assert store.list_sources(conn, alice, valid_keys={"s1"})[0]["unread_count"] == 2
    assert store.list_sources(conn, alice, valid_keys=set()) == []


# --- article chat -----------------------------------------------------------


def test_save_chat_turn_roundtrip(db):
    conn, alice, _bob, _sid, ids = db
    first = store.save_chat_turn(conn, alice, ids[0], "s1", "Why?", "<p>Because.</p>")
    assert [m["role"] for m in first] == ["user", "assistant"]
    store.save_chat_turn(conn, alice, ids[0], "s2", "And then?", "<p>Then.</p>")

    messages = store.get_chat_messages(conn, alice, ids[0])
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert [m["body"] for m in messages] == ["Why?", "<p>Because.</p>", "And then?", "<p>Then.</p>"]
    assert all(m["id"] and m["created_at"] for m in messages)
    assert store.get_chat_session(conn, alice, ids[0]) == {"session_id": "s2", "needs_reseed": False}


def test_mark_needs_reseed_then_save_clears_it(db):
    conn, alice, _bob, _sid, ids = db
    store.mark_chat_needs_reseed(conn, alice, ids[0])  # no row yet: no-op
    assert store.get_chat_session(conn, alice, ids[0]) is None

    store.save_chat_turn(conn, alice, ids[0], "s1", "Q", "<p>A</p>")
    store.mark_chat_needs_reseed(conn, alice, ids[0])
    assert store.get_chat_session(conn, alice, ids[0])["needs_reseed"] is True

    store.save_chat_turn(conn, alice, ids[0], "s2", "Q2", "<p>A2</p>")
    assert store.get_chat_session(conn, alice, ids[0]) == {"session_id": "s2", "needs_reseed": False}


def test_question_articles_search_groups_and_pages_only_the_owners_questions(db):
    conn, alice, bob, _sid, (first, second, third) = db
    store.save_chat_turn(conn, alice, first, "s1", "About Straße?", "<p>Answer</p>")
    store.save_chat_turn(conn, alice, second, "s2", "Second question", "<p>Straße</p>")
    store.save_chat_turn(conn, alice, first, "s1", "Most recent question", "<p>Answer</p>")
    store.save_chat_turn(conn, bob, third, "s4", "Private question", "<p>Answer</p>")

    page = store.list_question_articles(conn, alice, "", None, 1)
    assert [(row["article_id"], row["question_count"], row["preview"]) for row in page] == [
        (first, 2, "Most recent question"),
    ]
    next_page = store.list_question_articles(conn, alice, "", page[0]["latest_question_id"], 1)
    assert [row["article_id"] for row in next_page] == [second]
    matches = store.list_question_articles(conn, alice, "STRASSE", None, 10)
    assert [(row["article_id"], row["preview"]) for row in matches] == [(first, "About Straße?")]
    title_matches = store.list_question_articles(conn, alice, "post 2", None, 10)
    assert [row["article_id"] for row in title_matches] == [second]
    assert store.get_article_questions(conn, alice, third) == []


def test_chat_rows_cascade_on_article_delete(db):
    conn, alice, _bob, _sid, ids = db
    store.save_chat_turn(conn, alice, ids[0], "s1", "Q", "<p>A</p>")
    conn.execute("DELETE FROM articles WHERE id = ?", (ids[0],))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 0


def test_chat_scoped_per_user(db):
    conn, alice, bob, _sid, ids = db
    store.save_chat_turn(conn, alice, ids[0], "s1", "Q", "<p>A</p>")
    assert store.get_chat_messages(conn, bob, ids[0]) == []
    assert store.get_chat_session(conn, bob, ids[0]) is None
