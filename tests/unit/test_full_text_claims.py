"""The page worker asks for full-text work every couple of seconds, so the claim has to stay cheap and exact."""

from app.db.models import NewArticle
from app.db.repositories import articles, feeds

NOW = 1_000_000


def add_articles(conn, feed_id: int, count: int) -> list[int]:
    items = [NewArticle(guid=f"{feed_id}-{i}", title=f"T{i}", url=f"https://example.com/{feed_id}/{i}", author=None,
                        summary="", content="", image=None, published_at=NOW - i) for i in range(count)]
    articles.insert_new(conn, feed_id, items, fetched_at=NOW)
    return [row[0] for row in conn.execute("SELECT id FROM articles WHERE feed_id = ? ORDER BY id", (feed_id,))]


def test_nothing_is_queried_when_no_feed_asks_for_full_text(conn, user_id):
    feed_id = feeds.create(conn, user_id, url="https://a.example.com/feed", title="A")
    add_articles(conn, feed_id, 3)
    statements = []
    conn.set_trace_callback(statements.append)
    assert articles.claim_full_text(conn, now=NOW, limit=4) == []
    conn.set_trace_callback(None)
    assert not any("FROM articles" in sql for sql in statements)


def test_claims_untried_unread_articles_once_and_uses_the_partial_index(conn, user_id):
    wanted = feeds.create(conn, user_id, url="https://a.example.com/feed", title="A")
    other = feeds.create(conn, user_id, url="https://b.example.com/feed", title="B")
    ids = add_articles(conn, wanted, 3)
    add_articles(conn, other, 2)
    feeds.set_full_text(conn, user_id, wanted, True)
    articles.set_read(conn, user_id, [ids[0]], read=True, now=NOW)

    claimed = articles.claim_full_text(conn, now=NOW, limit=10)
    assert sorted(job.article_id for job in claimed) == ids[1:]
    assert articles.claim_full_text(conn, now=NOW, limit=10) == []  # being worked on

    plan = " ".join(row[3] for row in conn.execute(
        "EXPLAIN QUERY PLAN SELECT id FROM articles INDEXED BY idx_articles_full_text_due "
        "WHERE feed_id IN (?) AND full_status IS NULL AND read_at IS NULL", (wanted,)))
    assert "USING INDEX idx_articles_full_text_due" in plan


def test_fetches_cut_off_by_a_restart_are_tried_again(conn, user_id):
    feed_id = feeds.create(conn, user_id, url="https://a.example.com/feed", title="A")
    ids = add_articles(conn, feed_id, 2)
    feeds.set_full_text(conn, user_id, feed_id, True)
    assert len(articles.claim_full_text(conn, now=NOW, limit=10)) == 2
    assert articles.reset_interrupted_full_text(conn) == 2
    assert sorted(job.article_id for job in articles.claim_full_text(conn, now=NOW, limit=10)) == ids


def test_a_fetch_the_running_server_lost_track_of_is_tried_again_after_ten_minutes(conn, user_id):
    feed_id = feeds.create(conn, user_id, url="https://a.example.com/feed", title="A")
    ids = add_articles(conn, feed_id, 2)
    feeds.set_full_text(conn, user_id, feed_id, True)
    assert len(articles.claim_full_text(conn, now=NOW, limit=10)) == 2

    stale = articles.FULL_TEXT_STALE_SECONDS
    assert articles.reset_interrupted_full_text(conn, before=NOW + stale - 1 - stale) == 0  # still within its time
    assert articles.claim_full_text(conn, now=NOW + stale - 1, limit=10) == []
    assert articles.reset_interrupted_full_text(conn, before=NOW + 1) == 2
    assert sorted(job.article_id for job in articles.claim_full_text(conn, now=NOW + stale + 1, limit=10)) == ids


def test_an_unexpected_error_fetching_full_text_is_recorded_and_logged_without_the_address(tmp_path, monkeypatch, caplog):
    import asyncio

    from app.db import Database
    from app.db.repositories import users
    from app.services import full_text, pages

    db = Database(tmp_path / "reader.db")
    db.initialize()
    with db.transaction() as conn:
        user = users.upsert(conn, sub="s", email="s@example.com", name=None, picture=None)
        feed_id = feeds.create(conn, user, url="https://a.example.com/feed", title="A")
        (article_id,) = add_articles(conn, feed_id, 1)
        conn.execute("UPDATE articles SET url = 'https://a.example.com/story?signature=s3cret' WHERE id = ?", (article_id,))
        feeds.set_full_text(conn, user, feed_id, True)

    async def explode(*_):
        raise RuntimeError("boom")

    monkeypatch.setattr(full_text, "fetch", explode)
    monkeypatch.setattr(pages, "now", lambda: NOW)
    with caplog.at_level("ERROR", logger="feedstash.pages"):
        assert asyncio.run(pages.PageWorker(db).run_once()) == 1
    (record,) = [r for r in caplog.records if r.name == "feedstash.pages"]
    assert "a.example.com" in record.getMessage() and "s3cret" not in record.getMessage()
    with db.transaction() as conn:
        status, _, error = articles.full_text_state(conn, user, article_id)
    assert status == "failed" and error == "Unexpected error (RuntimeError)"
