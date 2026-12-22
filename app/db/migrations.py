"""Versioned schema migrations, tracked in SQLite's `PRAGMA user_version`.

To change the schema, append a new SQL script to MIGRATIONS. Never edit one that has shipped.
"""

import sqlite3

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE users (
        id          INTEGER PRIMARY KEY,
        sub         TEXT NOT NULL UNIQUE,
        email       TEXT NOT NULL,
        name        TEXT,
        picture     TEXT,
        created_at  INTEGER NOT NULL
    );
    CREATE TABLE folders (
        id          INTEGER PRIMARY KEY,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name        TEXT NOT NULL,
        UNIQUE (user_id, name)
    );
    CREATE TABLE feeds (
        id               INTEGER PRIMARY KEY,
        user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        folder_id        INTEGER REFERENCES folders(id) ON DELETE SET NULL,
        url              TEXT NOT NULL,
        title            TEXT NOT NULL,
        site_url         TEXT,
        etag             TEXT,
        last_modified    TEXT,
        last_fetched_at  INTEGER,
        last_error       TEXT,
        created_at       INTEGER NOT NULL,
        UNIQUE (user_id, url)
    );
    CREATE INDEX idx_feeds_user ON feeds(user_id, folder_id);
    CREATE TABLE articles (
        id            INTEGER PRIMARY KEY,
        feed_id       INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
        guid          TEXT NOT NULL,
        title         TEXT NOT NULL,
        url           TEXT,
        author        TEXT,
        summary       TEXT,
        content       TEXT,
        image         TEXT,
        published_at  INTEGER NOT NULL,
        fetched_at    INTEGER NOT NULL,
        read_at       INTEGER,
        starred_at    INTEGER,
        UNIQUE (feed_id, guid)
    );
    CREATE INDEX idx_articles_feed_pub ON articles(feed_id, published_at, id);
    CREATE INDEX idx_articles_unread ON articles(feed_id) WHERE read_at IS NULL;
    CREATE INDEX idx_articles_starred ON articles(feed_id) WHERE starred_at IS NOT NULL;
    """,
    # 2: manual ordering of folders and feeds, seeded alphabetically so nothing jumps around
    """
    ALTER TABLE folders ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
    UPDATE folders SET position = (
        SELECT COUNT(*) FROM folders o
        WHERE o.user_id = folders.user_id
          AND (o.name COLLATE NOCASE < folders.name COLLATE NOCASE
               OR (o.name COLLATE NOCASE = folders.name COLLATE NOCASE AND o.id < folders.id)));
    ALTER TABLE feeds ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
    UPDATE feeds SET position = (
        SELECT COUNT(*) FROM feeds o
        WHERE o.user_id = feeds.user_id AND o.folder_id IS feeds.folder_id
          AND (o.title COLLATE NOCASE < feeds.title COLLATE NOCASE
               OR (o.title COLLATE NOCASE = feeds.title COLLATE NOCASE AND o.id < feeds.id)));
    """,
    # 3: the stash (captured links, snippets, screenshots, emails) and API tokens for its clients
    """
    CREATE TABLE items (
        id           INTEGER PRIMARY KEY,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        type         TEXT NOT NULL CHECK (type IN ('link', 'snippet', 'screenshot', 'email')),
        title        TEXT,
        content      TEXT,
        url          TEXT,
        image_name   TEXT,
        source       TEXT NOT NULL DEFAULT 'web',
        reviewed_at  INTEGER,
        archived_at  INTEGER,
        created_at   INTEGER NOT NULL,
        updated_at   INTEGER NOT NULL
    );
    CREATE INDEX idx_items_user ON items(user_id, archived_at, created_at);
    CREATE TABLE tags (
        id       INTEGER PRIMARY KEY,
        user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name     TEXT NOT NULL,
        UNIQUE (user_id, name)
    );
    CREATE TABLE item_tags (
        item_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
        PRIMARY KEY (item_id, tag_id)
    );
    CREATE INDEX idx_item_tags_tag ON item_tags(tag_id);
    CREATE TABLE api_tokens (
        id            INTEGER PRIMARY KEY,
        user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash    TEXT NOT NULL UNIQUE,
        hint          TEXT NOT NULL,
        client_name   TEXT NOT NULL,
        created_at    INTEGER NOT NULL,
        last_used_at  INTEGER
    );
    """,
    # 4: several links per stash item; items.url mirrors the first one
    """
    CREATE TABLE item_links (
        id        INTEGER PRIMARY KEY,
        item_id   INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        url       TEXT NOT NULL,
        label     TEXT,
        position  INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX idx_item_links_item ON item_links(item_id, position);
    INSERT INTO item_links (item_id, url, position) SELECT id, url, 0 FROM items WHERE url IS NOT NULL;
    """,
    # 5: password sign-in and admins; sign-in subjects say which provider they came from
    """
    ALTER TABLE users ADD COLUMN password_hash TEXT;
    ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0;
    UPDATE users SET sub = 'google:' || sub WHERE sub <> 'dev-login' AND instr(sub, ':') = 0;
    UPDATE users SET is_admin = 1 WHERE id = (SELECT MIN(id) FROM users);
    CREATE INDEX idx_users_email ON users(email);
    """,
    # 6: each account chooses how long read articles are kept; guids of deleted read articles are remembered so a
    #    refresh doesn't bring them back as unread
    """
    ALTER TABLE users ADD COLUMN read_retention_days INTEGER NOT NULL DEFAULT 30;
    CREATE TABLE purged_articles (
        feed_id       INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
        guid          TEXT NOT NULL,
        published_at  INTEGER NOT NULL,
        PRIMARY KEY (feed_id, guid)
    ) WITHOUT ROWID;
    CREATE INDEX idx_purged_articles_published ON purged_articles(published_at);
    """,
    # 7: the web page behind each saved item (link preview and readable copy), and full-text search over the
    #    stash and feed articles. Existing rows are indexed and queued at startup (see Database.initialize).
    """
    CREATE TABLE item_pages (
        item_id      INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
        url          TEXT NOT NULL,
        status       TEXT NOT NULL DEFAULT 'pending',
        attempts     INTEGER NOT NULL DEFAULT 0,
        not_before   INTEGER NOT NULL DEFAULT 0,
        error        TEXT,
        fetched_at   INTEGER,
        title        TEXT,
        description  TEXT,
        image_url    TEXT,
        site_name    TEXT,
        text         TEXT,
        html         TEXT
    );
    CREATE INDEX idx_item_pages_queue ON item_pages(status, not_before);
    CREATE VIRTUAL TABLE items_fts USING fts5(title, body, tokenize = 'porter unicode61 remove_diacritics 2');
    CREATE VIRTUAL TABLE articles_fts USING fts5(title, body, tokenize = 'porter unicode61 remove_diacritics 2');
    CREATE TRIGGER items_fts_delete AFTER DELETE ON items BEGIN
        DELETE FROM items_fts WHERE rowid = old.id;
    END;
    CREATE TRIGGER articles_fts_delete AFTER DELETE ON articles BEGIN
        DELETE FROM articles_fts WHERE rowid = old.id;
    END;
    """,
    # 8: organizing the stash: folders (an item is in at most one), smart lists (saved searches), rules applied to
    #    new items, the feed an item came from, and feeds whose new articles go straight to the stash
    """
    CREATE TABLE stash_folders (
        id        INTEGER PRIMARY KEY,
        user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name      TEXT NOT NULL,
        position  INTEGER NOT NULL DEFAULT 0,
        UNIQUE (user_id, name)
    );
    ALTER TABLE items ADD COLUMN folder_id INTEGER REFERENCES stash_folders(id) ON DELETE SET NULL;
    ALTER TABLE items ADD COLUMN feed_id INTEGER REFERENCES feeds(id) ON DELETE SET NULL;
    CREATE INDEX idx_items_folder ON items(folder_id);
    CREATE INDEX idx_items_feed ON items(feed_id);
    CREATE TABLE smart_lists (
        id         INTEGER PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name       TEXT NOT NULL,
        position   INTEGER NOT NULL DEFAULT 0,
        query      TEXT,
        type       TEXT,
        tag        TEXT,
        folder_id  INTEGER REFERENCES stash_folders(id) ON DELETE CASCADE,
        UNIQUE (user_id, name)
    );
    CREATE TABLE stash_rules (
        id             INTEGER PRIMARY KEY,
        user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        position       INTEGER NOT NULL DEFAULT 0,
        field          TEXT NOT NULL,
        value          TEXT NOT NULL,
        add_tag        TEXT,
        folder_id      INTEGER REFERENCES stash_folders(id) ON DELETE SET NULL,
        mark_reviewed  INTEGER NOT NULL DEFAULT 0,
        archive        INTEGER NOT NULL DEFAULT 0,
        created_at     INTEGER NOT NULL
    );
    ALTER TABLE feeds ADD COLUMN auto_stash INTEGER NOT NULL DEFAULT 0;
    """,
    # 9: a mailbox FeedStash checks for you, so forwarding an email saves it. The password is encrypted with the
    #    server's secret key; message ids are remembered so nothing is saved twice.
    """
    CREATE TABLE mail_accounts (
        id               INTEGER PRIMARY KEY,
        user_id          INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
        host             TEXT NOT NULL,
        port             INTEGER NOT NULL DEFAULT 993,
        username         TEXT NOT NULL,
        password         TEXT NOT NULL,
        folder           TEXT NOT NULL DEFAULT 'INBOX',
        allowed_senders  TEXT NOT NULL DEFAULT '',
        enabled          INTEGER NOT NULL DEFAULT 1,
        last_checked_at  INTEGER,
        last_error       TEXT,
        saved_count      INTEGER NOT NULL DEFAULT 0,
        created_at       INTEGER NOT NULL,
        updated_at       INTEGER NOT NULL
    );
    CREATE TABLE mail_messages (
        account_id  INTEGER NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
        message_id  TEXT NOT NULL,
        seen_at     INTEGER NOT NULL,
        PRIMARY KEY (account_id, message_id)
    );
    """,
    # 10: full text for feed articles. A feed can ask for every new article's page to be fetched; any article can
    # be fetched on request. full_status: NULL (not tried), working, ready, failed.
    """
    ALTER TABLE feeds ADD COLUMN full_text INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE articles ADD COLUMN full_content TEXT;
    ALTER TABLE articles ADD COLUMN full_status TEXT;
    ALTER TABLE articles ADD COLUMN full_error TEXT;
    ALTER TABLE articles ADD COLUMN full_attempted_at INTEGER;
    CREATE INDEX idx_articles_full_text_due ON articles(feed_id) WHERE full_status IS NULL AND read_at IS NULL;
    """,
    # 11: a number each web session carries; changing it (a password change or reset, "sign out of other browsers")
    # ends every session started before. Session cookies are signed, not stored, so this is how they're revoked.
    """
    ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0;
    """,
    # 12: the newest release whose notes this person has seen (admins are shown what changed after an update).
    # NULL until they first see some.
    """
    ALTER TABLE users ADD COLUMN seen_version TEXT;
    """,
    # 13: several pictures per item, in order. items.image_name keeps mirroring the first, for clients that only
    # know one (imagePath), the way items.url mirrors the first link.
    """
    CREATE TABLE item_images (
        item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        position   INTEGER NOT NULL,
        image_name TEXT NOT NULL,
        PRIMARY KEY (item_id, position)
    );
    INSERT INTO item_images (item_id, position, image_name)
        SELECT id, 0, image_name FROM items WHERE image_name IS NOT NULL;
    """,
    # 14: which halves of the app someone uses: both, feeds or stash. The other half is hidden, not deleted.
    """
    ALTER TABLE users ADD COLUMN sections TEXT NOT NULL DEFAULT 'both';
    """,
    # 15: server-wide settings an admin changes in the app (the log's level and size, for a start), as text.
    """
    CREATE TABLE app_settings (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # 16: indexes for the two queries that scanned whole tables: the unread list across all feeds (the default view,
    # and what syncing apps poll), newest first; and the scheduler's "which feeds are due" every minute.
    """
    CREATE INDEX idx_articles_unread_pub ON articles(published_at DESC, id DESC) WHERE read_at IS NULL;
    CREATE INDEX idx_feeds_last_fetched ON feeds(last_fetched_at);
    """,
    # 17: sign-in providers added in Settings → Sign-in (Google, or any OpenID Connect provider such as Pocket ID).
    # The client secret is encrypted with the server's SecretBox, like the mailbox password. AUTOINCREMENT, so a
    # removed provider's id (its sign-in address p<id>) never comes back for a different one.
    """
    CREATE TABLE sign_in_providers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL CHECK (kind IN ('google', 'oidc')),
        name TEXT NOT NULL,
        issuer TEXT NOT NULL,
        client_id TEXT NOT NULL,
        client_secret TEXT NOT NULL,
        scopes TEXT NOT NULL DEFAULT 'openid email profile',
        enabled INTEGER NOT NULL DEFAULT 1,
        position INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    );
    """,
    # 18: a sign-in button's look: its icon (key, shield, lock, none, or an image's address) and color (#rrggbb, or ''
    # for the theme's).
    """
    ALTER TABLE sign_in_providers ADD COLUMN icon TEXT NOT NULL DEFAULT 'key';
    ALTER TABLE sign_in_providers ADD COLUMN color TEXT NOT NULL DEFAULT '';
    """,
    # 19: when each feed last brought in a new article, to spot feeds that went quiet. Starts from the newest article
    # still stored.
    """
    ALTER TABLE feeds ADD COLUMN last_new_at INTEGER;
    UPDATE feeds SET last_new_at = (SELECT MAX(fetched_at) FROM articles WHERE articles.feed_id = feeds.id);
    """,
    # 20: a sign-in that lets in anyone it signs in, instead of only the allowed list: for a provider you run
    # yourself (Pocket ID, Authentik), where who may use FeedStash is decided there. Each account remembers which
    # sign-in it last came through, since two clients of one provider share its account identities.
    """
    ALTER TABLE sign_in_providers ADD COLUMN trust_all INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN signed_in_with TEXT;
    """,
    # 21: muted words. A new article whose title (or, with title_only off, its text too) holds one arrives already
    # read. A word applies everywhere, or only to one folder or one feed, and goes when that folder or feed does.
    """
    CREATE TABLE muted_words (
        id         INTEGER PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        phrase     TEXT NOT NULL,
        title_only INTEGER NOT NULL DEFAULT 1,
        folder_id  INTEGER REFERENCES folders(id) ON DELETE CASCADE,
        feed_id    INTEGER REFERENCES feeds(id) ON DELETE CASCADE,
        created_at INTEGER NOT NULL
    );
    CREATE INDEX idx_muted_words_user ON muted_words(user_id);
    """,
    # 22: a change log for the stash, so apps can ask what changed since they last looked instead of reloading lists.
    # One row per item, moved to the end (a new seq) whenever the item or its tags, links, pictures or saved page
    # change, and kept as a tombstone when it's deleted. Triggers keep it, so no write path can forget to. (Delete then
    # insert rather than INSERT OR REPLACE: a trigger fired by a foreign key action ignores the OR REPLACE.) A deleted
    # account's items leave no tombstones.
    """
    CREATE TABLE stash_changes (
        seq        INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        item_id    INTEGER NOT NULL UNIQUE,
        deleted    INTEGER NOT NULL DEFAULT 0,
        changed_at INTEGER NOT NULL
    );
    CREATE INDEX idx_stash_changes_user ON stash_changes(user_id, seq);
    INSERT INTO stash_changes (user_id, item_id, changed_at)
        SELECT user_id, id, updated_at FROM items ORDER BY updated_at, id;

    CREATE TRIGGER stash_changes_item_insert AFTER INSERT ON items BEGIN
        DELETE FROM stash_changes WHERE item_id = new.id;
        INSERT INTO stash_changes (user_id, item_id, deleted, changed_at) VALUES (new.user_id, new.id, 0, CAST(strftime('%s', 'now') AS INTEGER));
    END;
    CREATE TRIGGER stash_changes_item_update AFTER UPDATE ON items BEGIN
        DELETE FROM stash_changes WHERE item_id = new.id;
        INSERT INTO stash_changes (user_id, item_id, deleted, changed_at) VALUES (new.user_id, new.id, 0, CAST(strftime('%s', 'now') AS INTEGER));
    END;
    CREATE TRIGGER stash_changes_item_delete AFTER DELETE ON items
    WHEN EXISTS (SELECT 1 FROM users WHERE id = old.user_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = old.id;
        INSERT INTO stash_changes (user_id, item_id, deleted, changed_at) VALUES (old.user_id, old.id, 1, CAST(strftime('%s', 'now') AS INTEGER));
    END;
    CREATE TRIGGER stash_changes_item_tags_insert AFTER INSERT ON item_tags
    WHEN EXISTS (SELECT 1 FROM items WHERE id = new.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = new.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = new.item_id;
    END;
    CREATE TRIGGER stash_changes_item_tags_update AFTER UPDATE ON item_tags
    WHEN EXISTS (SELECT 1 FROM items WHERE id = new.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = new.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = new.item_id;
    END;
    CREATE TRIGGER stash_changes_item_tags_delete AFTER DELETE ON item_tags
    WHEN EXISTS (SELECT 1 FROM items WHERE id = old.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = old.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = old.item_id;
    END;
    CREATE TRIGGER stash_changes_item_links_insert AFTER INSERT ON item_links
    WHEN EXISTS (SELECT 1 FROM items WHERE id = new.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = new.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = new.item_id;
    END;
    CREATE TRIGGER stash_changes_item_links_update AFTER UPDATE ON item_links
    WHEN EXISTS (SELECT 1 FROM items WHERE id = new.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = new.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = new.item_id;
    END;
    CREATE TRIGGER stash_changes_item_links_delete AFTER DELETE ON item_links
    WHEN EXISTS (SELECT 1 FROM items WHERE id = old.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = old.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = old.item_id;
    END;
    CREATE TRIGGER stash_changes_item_images_insert AFTER INSERT ON item_images
    WHEN EXISTS (SELECT 1 FROM items WHERE id = new.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = new.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = new.item_id;
    END;
    CREATE TRIGGER stash_changes_item_images_update AFTER UPDATE ON item_images
    WHEN EXISTS (SELECT 1 FROM items WHERE id = new.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = new.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = new.item_id;
    END;
    CREATE TRIGGER stash_changes_item_images_delete AFTER DELETE ON item_images
    WHEN EXISTS (SELECT 1 FROM items WHERE id = old.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = old.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = old.item_id;
    END;
    CREATE TRIGGER stash_changes_item_pages_insert AFTER INSERT ON item_pages
    WHEN EXISTS (SELECT 1 FROM items WHERE id = new.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = new.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = new.item_id;
    END;
    CREATE TRIGGER stash_changes_item_pages_update AFTER UPDATE ON item_pages
    WHEN EXISTS (SELECT 1 FROM items WHERE id = new.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = new.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = new.item_id;
    END;
    CREATE TRIGGER stash_changes_item_pages_delete AFTER DELETE ON item_pages
    WHEN EXISTS (SELECT 1 FROM items WHERE id = old.item_id) BEGIN
        DELETE FROM stash_changes WHERE item_id = old.item_id;
        INSERT INTO stash_changes (user_id, item_id, changed_at) SELECT user_id, id, CAST(strftime('%s', 'now') AS INTEGER) FROM items WHERE id = old.item_id;
    END;
    """,
    # 23: a feed whose articles open on the website instead of in the reader (sites whose feed text is a teaser).
    """
    ALTER TABLE feeds ADD COLUMN open_website INTEGER NOT NULL DEFAULT 0;
    """,
    # 24: invite links. An admin makes a one-use link (only its hash is kept, like API tokens) that lets one person
    # create an ordinary password account, optionally only for one email address, until it expires.
    """
    CREATE TABLE invites (
        id         INTEGER PRIMARY KEY,
        token_hash TEXT NOT NULL UNIQUE,
        email      TEXT,
        created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        used_at    INTEGER,
        used_by    INTEGER REFERENCES users(id) ON DELETE SET NULL
    );
    """,
    # 25: password-reset links sent by email ("Forgot password?"). Only a hash of each link's token is kept; a link
    # works once, for an hour, and asking again replaces the account's earlier link.
    """
    CREATE TABLE password_resets (
        id         INTEGER PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash TEXT NOT NULL UNIQUE,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        used_at    INTEGER
    );
    CREATE INDEX idx_password_resets_user ON password_resets(user_id);
    """,
    # 26: two-step sign-in. The authenticator app's secret is encrypted with the server's SecretBox; enabled_at stays
    # NULL until a first code confirms the app was set up. last_step is the newest code's time step used, so a code
    # works once. Recovery codes are stored as SHA-256 hashes, like API tokens, and each works once.
    """
    CREATE TABLE two_step (
        user_id    INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        secret     TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        enabled_at INTEGER,
        last_step  INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE recovery_codes (
        id        INTEGER PRIMARY KEY,
        user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        code_hash TEXT NOT NULL,
        used_at   INTEGER
    );
    CREATE INDEX idx_recovery_codes_user ON recovery_codes(user_id);
    """,
    # 27: passkeys. Each is tied to the server's https address it was made on (its rp_id). user_handle is a random
    # id the passkey carries for the account, the same for all of one account's passkeys.
    """
    CREATE TABLE passkeys (
        id            INTEGER PRIMARY KEY,
        user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        credential_id TEXT NOT NULL UNIQUE,
        public_key    BLOB NOT NULL,
        sign_count    INTEGER NOT NULL DEFAULT 0,
        transports    TEXT NOT NULL DEFAULT '[]',
        user_handle   TEXT NOT NULL,
        rp_id         TEXT NOT NULL,
        name          TEXT NOT NULL,
        created_at    INTEGER NOT NULL,
        last_used_at  INTEGER
    );
    CREATE INDEX idx_passkeys_user ON passkeys(user_id);
    """,
    # 28: a server with more than one account now fetches only public addresses unless an admin allows private
    # ones. Servers that already had several accounts keep fetching what they did (a feed on the home network
    # mustn't stop with an update); their admins can turn it off in Settings → Admin.
    """
    INSERT OR IGNORE INTO app_settings (key, value)
    SELECT 'fetch.allow_private', '1' WHERE (SELECT COUNT(*) FROM users) > 1;
    """,
    # 29: whether an article's or a stash item's link came from the internet (a public feed, an email), in which case
    # FeedStash fetches it only if it's public too. Kept with each one, so it stays true when an article's feed moves
    # or an item's other links change.
    # NULL, for what was saved before this: not known, and fetched as it always was.
    """
    ALTER TABLE articles ADD COLUMN from_internet INTEGER;
    ALTER TABLE item_links ADD COLUMN from_internet INTEGER;
    """,
]


def latest_version() -> int:
    return len(MIGRATIONS)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def current_version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0 and _columns(conn, "users"):
        # Databases from before versioning existed: work out how far they already got.
        version = 2 if "position" in _columns(conn, "folders") else 1
    return version


def apply(conn: sqlite3.Connection) -> int:
    """Runs pending migrations, each in its own transaction. Returns the resulting version."""
    version = current_version(conn)
    latest = latest_version()
    if version > latest:
        raise RuntimeError(f"Database schema version {version} is newer than this app supports ({latest})")
    for number in range(version + 1, latest + 1):
        try:
            conn.executescript(f"BEGIN;\n{MIGRATIONS[number - 1]}\nPRAGMA user_version = {number};\nCOMMIT;")
        except sqlite3.Error:
            if conn.in_transaction:
                conn.rollback()
            raise
    if conn.execute("PRAGMA user_version").fetchone()[0] != latest:
        conn.execute(f"PRAGMA user_version = {latest}")  # stamp databases whose version was inferred
    return latest
