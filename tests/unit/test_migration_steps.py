import sqlite3

import pytest

from app.db import migrations
from support.legacy import LEGACY_SCHEMA


def memory_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def version(conn) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def columns(conn, table) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_a_fresh_database_gets_the_latest_schema():
    conn = memory_db()
    assert migrations.apply(conn) == migrations.latest_version() == version(conn)
    assert "position" in columns(conn, "folders")
    assert "position" in columns(conn, "feeds")


def test_applying_twice_changes_nothing():
    conn = memory_db()
    migrations.apply(conn)
    migrations.apply(conn)
    assert version(conn) == migrations.latest_version()


def test_a_first_release_database_is_upgraded_with_alphabetical_positions():
    conn = memory_db()
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO users (id, sub, email, created_at) VALUES (1, 's', 'e@example.com', 0)")
    conn.executemany("INSERT INTO folders (user_id, name) VALUES (1, ?)", [("beta",), ("Alpha",)])
    conn.commit()

    migrations.apply(conn)
    assert [row["name"] for row in conn.execute("SELECT name FROM folders ORDER BY position")] == ["Alpha", "beta"]
    assert version(conn) == migrations.latest_version()


def test_an_unversioned_database_that_already_has_ordering_is_only_stamped():
    conn = memory_db()
    conn.executescript(
        LEGACY_SCHEMA
        + "ALTER TABLE folders ADD COLUMN position INTEGER NOT NULL DEFAULT 0;"
        + "ALTER TABLE feeds ADD COLUMN position INTEGER NOT NULL DEFAULT 0;"
    )
    migrations.apply(conn)  # re-running migration 2 would fail with "duplicate column"
    assert version(conn) == migrations.latest_version()


def test_existing_stash_urls_become_first_links():
    conn = memory_db()
    for number, script in enumerate(migrations.MIGRATIONS[:3], start=1):  # a database from before links existed
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    conn.execute("INSERT INTO users (id, sub, email, created_at) VALUES (1, 's', 'e@example.com', 0)")
    conn.executemany(
        "INSERT INTO items (user_id, type, url, content, created_at, updated_at) VALUES (1, ?, ?, ?, 0, 0)",
        [("link", "https://example.com", None), ("snippet", None, "text")],
    )
    conn.commit()

    migrations.apply(conn)
    assert [tuple(row) for row in conn.execute("SELECT item_id, url, label, position FROM item_links")] == [
        (1, "https://example.com", None, 0),
    ]


def test_existing_users_get_a_provider_prefix_and_the_first_becomes_admin():
    conn = memory_db()
    for number, script in enumerate(migrations.MIGRATIONS[:4], start=1):  # a database from before passwords
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    conn.executemany(
        "INSERT INTO users (sub, email, created_at) VALUES (?, ?, 0)",
        [("dev-login", "dev@localhost"), ("1234567890", "ann@example.com")],
    )
    conn.commit()

    migrations.apply(conn)
    rows = [tuple(row) for row in conn.execute("SELECT sub, is_admin, password_hash FROM users ORDER BY id")]
    assert rows == [("dev-login", 1, None), ("google:1234567890", 0, None)]


def test_a_database_from_a_newer_app_is_refused():
    conn = memory_db()
    conn.execute(f"PRAGMA user_version = {migrations.latest_version() + 1}")
    with pytest.raises(RuntimeError, match="newer"):
        migrations.apply(conn)


def test_a_failing_migration_rolls_back_completely(monkeypatch):
    monkeypatch.setattr(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, "CREATE TABLE extra (id INTEGER); NOT VALID SQL;"])
    conn = memory_db()
    with pytest.raises(sqlite3.Error):
        migrations.apply(conn)
    assert version(conn) == len(migrations.MIGRATIONS) - 1
    assert not columns(conn, "extra")


def test_existing_pictures_become_each_items_first_picture():
    conn = memory_db()
    for number, script in enumerate(migrations.MIGRATIONS[:12], start=1):  # a database from before several pictures
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    conn.execute("INSERT INTO users (id, sub, email, created_at) VALUES (1, 's', 'e@example.com', 0)")
    conn.executemany(
        "INSERT INTO items (user_id, type, image_name, content, created_at, updated_at) VALUES (1, ?, ?, 'x', 0, 0)",
        [("screenshot", "a.png"), ("snippet", None)],
    )
    conn.commit()

    migrations.apply(conn)
    assert [tuple(row) for row in conn.execute("SELECT item_id, position, image_name FROM item_images")] == [(1, 0, "a.png")]


def test_feeds_get_when_they_last_brought_something_new_from_the_articles_they_have():
    conn = memory_db()
    for number in range(1, 19):  # up to and including 18
        conn.executescript(f"BEGIN;\n{migrations.MIGRATIONS[number - 1]}\nPRAGMA user_version = {number};\nCOMMIT;")
    conn.execute("INSERT INTO users (id, sub, email, created_at) VALUES (1, 's', 'e@example.com', 0)")
    conn.execute("INSERT INTO feeds (id, user_id, url, title, created_at) VALUES (1, 1, 'https://a.example.com/f', 'A', 0)")
    conn.execute("INSERT INTO feeds (id, user_id, url, title, created_at) VALUES (2, 1, 'https://b.example.com/f', 'B', 0)")
    for guid, fetched in (("x", 100), ("y", 250)):
        conn.execute(
            "INSERT INTO articles (feed_id, guid, title, published_at, fetched_at) VALUES (1, ?, 't', 1, ?)", (guid, fetched)
        )
    conn.commit()
    migrations.apply(conn)
    assert dict(conn.execute("SELECT id, last_new_at FROM feeds").fetchall()) == {1: 250, 2: None}


def test_items_saved_before_the_change_log_are_in_it_least_recently_changed_first():
    conn = memory_db()
    for number in range(1, 22):  # up to and including 21
        conn.executescript(f"BEGIN;\n{migrations.MIGRATIONS[number - 1]}\nPRAGMA user_version = {number};\nCOMMIT;")
    conn.execute("INSERT INTO users (id, sub, email, created_at) VALUES (1, 's', 'e@example.com', 0)")
    conn.executemany(
        "INSERT INTO items (id, user_id, type, content, created_at, updated_at) VALUES (?, 1, 'snippet', 'x', 0, ?)",
        [(1, 300), (2, 100)],
    )
    conn.commit()
    migrations.apply(conn)
    assert [row[0] for row in conn.execute("SELECT item_id FROM stash_changes ORDER BY seq")] == [2, 1]


@pytest.mark.parametrize("accounts, kept", [(1, False), (2, True)])
def test_a_server_that_already_had_several_accounts_keeps_fetching_private_addresses(accounts, kept):
    conn = memory_db()
    for number, script in enumerate(migrations.MIGRATIONS[:27], start=1):
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    for n in range(accounts):
        conn.execute("INSERT INTO users (sub, email, created_at) VALUES (?, ?, 0)", (f"s{n}", f"{n}@example.com"))
    conn.commit()

    migrations.apply(conn)
    saved = conn.execute("SELECT value FROM app_settings WHERE key = 'fetch.allow_private'").fetchone()
    assert (saved is not None and saved["value"] == "1") is kept
