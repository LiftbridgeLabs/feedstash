"""Stash items (links, notes, screenshots, emails), their tags, links and pictures."""

import re
import sqlite3
from collections.abc import Iterable, Sequence

from app.db.models import ItemFilter, ItemLink, StashChanges, StashItem, StashSummary, TagCount
from app.db.repositories import pages as pages_repo
from app.db.repositories import search as search_index
from app.errors import InvalidInput, NotFound

ITEM_TYPES = ("link", "snippet", "screenshot", "email")
MAX_PAGE_SIZE = 200
MAX_CHANGES = 500
MAX_TAG_LENGTH = 50
MAX_IMAGES = 20

_SELECT = """SELECT i.id, i.type, i.title, i.content, i.url, i.image_name, i.source, i.reviewed_at, i.archived_at,
    i.created_at, i.updated_at, i.folder_id, i.feed_id FROM items i"""
_UNSET = object()
_HASH_SPLIT = re.compile(r"\s+(?=#)")


def normalize_tags(raw: Iterable[str]) -> list[str]:
    """Lowercase, whitespace-squeezed, without a leading '#', de-duplicated, in the order given. "#a #b" is two tags,
    the way people type them on a phone; "two words" stays one."""
    seen: set[str] = set()
    tags = []
    for value in raw:
        for part in _HASH_SPLIT.split(str(value)):
            name = " ".join(part.split()).lower().lstrip("#").strip()[:MAX_TAG_LENGTH]
            if name and name not in seen:
                seen.add(name)
                tags.append(name)
    return tags


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _tags_by_item(conn: sqlite3.Connection, item_ids: Sequence[int]) -> dict[int, list[str]]:
    tags: dict[int, list[str]] = {item_id: [] for item_id in item_ids}
    if not item_ids:
        return tags
    rows = conn.execute(
        f"""SELECT it.item_id, t.name FROM item_tags it JOIN tags t ON t.id = it.tag_id
            WHERE it.item_id IN ({','.join('?' * len(item_ids))}) ORDER BY t.name""",
        list(item_ids),
    )
    for row in rows:
        tags[row["item_id"]].append(row["name"])
    return tags


def _links_by_item(conn: sqlite3.Connection, item_ids: Sequence[int]) -> dict[int, list[ItemLink]]:
    links: dict[int, list[ItemLink]] = {item_id: [] for item_id in item_ids}
    if not item_ids:
        return links
    rows = conn.execute(
        f"""SELECT id, item_id, url, label FROM item_links
            WHERE item_id IN ({','.join('?' * len(item_ids))}) ORDER BY position, id""",
        list(item_ids),
    )
    for row in rows:
        links[row["item_id"]].append(ItemLink(url=row["url"], label=row["label"], id=row["id"]))
    return links


def _images_by_item(conn: sqlite3.Connection, item_ids: Sequence[int]) -> dict[int, list[str]]:
    images: dict[int, list[str]] = {item_id: [] for item_id in item_ids}
    if not item_ids:
        return images
    rows = conn.execute(
        f"""SELECT item_id, image_name FROM item_images
            WHERE item_id IN ({','.join('?' * len(item_ids))}) ORDER BY position""",
        list(item_ids),
    )
    for row in rows:
        images[row["item_id"]].append(row["image_name"])
    return images


def _items(conn: sqlite3.Connection, rows: Sequence[sqlite3.Row]) -> list[StashItem]:
    ids = [row["id"] for row in rows]
    tags, links, pages = _tags_by_item(conn, ids), _links_by_item(conn, ids), pages_repo.previews(conn, ids)
    images = _images_by_item(conn, ids)
    return [
        StashItem(
            id=row["id"], type=row["type"], title=row["title"], content=row["content"], url=row["url"],
            image_name=row["image_name"], source=row["source"], reviewed=row["reviewed_at"] is not None,
            archived=row["archived_at"] is not None, created_at=row["created_at"], updated_at=row["updated_at"],
            tags=tags[row["id"]], links=links[row["id"]], page=pages.get(row["id"]), folder_id=row["folder_id"],
            feed_id=row["feed_id"], image_names=images[row["id"]],
        )
        for row in rows
    ]


def with_primary(url: str | None, links: Iterable[ItemLink]) -> list[ItemLink]:
    """The complete link list: `links`, with `url` (what single-URL clients send) first unless it's already there."""
    result = [link for link in links if link.url]
    if url and all(link.url != url for link in result):
        result.insert(0, ItemLink(url=url))
    return result


# The item_links, item_images and item_tags writes below name the owner too (_OWNED_ITEM), as a second guard behind
# the get() that every caller does first.
_OWNED_ITEM = "item_id IN (SELECT id FROM items WHERE id = ? AND user_id = ?)"


def _set_links(
    conn: sqlite3.Connection, user_id: int, item_id: int, links: Sequence[ItemLink], *, from_internet: bool | None,
) -> None:
    """`from_internet` is where the new links came from; those the item already had keep what they had."""
    known = dict(conn.execute(f"SELECT url, from_internet FROM item_links WHERE {_OWNED_ITEM}", (item_id, user_id)))
    conn.execute(f"DELETE FROM item_links WHERE {_OWNED_ITEM}", (item_id, user_id))
    conn.executemany(
        "INSERT INTO item_links (item_id, url, label, position, from_internet) VALUES (?, ?, ?, ?, ?)",
        [(item_id, link.url, link.label, position, known.get(link.url, from_internet))
         for position, link in enumerate(links)],
    )


def _set_images(conn: sqlite3.Connection, user_id: int, item_id: int, names: Sequence[str]) -> None:
    """Replaces the item's pictures, in this order, and mirrors the first in items.image_name."""
    if len(names) > MAX_IMAGES:
        raise InvalidInput(f"An item can have at most {MAX_IMAGES} pictures")
    conn.execute(f"DELETE FROM item_images WHERE {_OWNED_ITEM}", (item_id, user_id))
    conn.executemany(
        "INSERT INTO item_images (item_id, position, image_name) VALUES (?, ?, ?)",
        [(item_id, position, name) for position, name in enumerate(names)],
    )
    conn.execute(
        "UPDATE items SET image_name = ? WHERE id = ? AND user_id = ?", (names[0] if names else None, item_id, user_id)
    )


def _set_tags(conn: sqlite3.Connection, user_id: int, item_id: int, tags: Iterable[str]) -> None:
    conn.execute(f"DELETE FROM item_tags WHERE {_OWNED_ITEM}", (item_id, user_id))
    for name in normalize_tags(tags):
        conn.execute("INSERT OR IGNORE INTO tags (user_id, name) VALUES (?, ?)", (user_id, name))
        tag_id = conn.execute("SELECT id FROM tags WHERE user_id = ? AND name = ?", (user_id, name)).fetchone()[0]
        conn.execute("INSERT OR IGNORE INTO item_tags (item_id, tag_id) VALUES (?, ?)", (item_id, tag_id))
    _drop_unused_tags(conn, user_id)


def _check_folder(conn: sqlite3.Connection, user_id: int, folder_id: int | None) -> None:
    if folder_id is not None and not conn.execute(
        "SELECT 1 FROM stash_folders WHERE id = ? AND user_id = ?", (folder_id, user_id)
    ).fetchone():
        raise NotFound("Folder not found")


def _drop_unused_tags(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute(
        "DELETE FROM tags WHERE user_id = ? AND NOT EXISTS (SELECT 1 FROM item_tags it WHERE it.tag_id = tags.id)",
        (user_id,),
    )


# ------------------------------------------------------------------ reading


def get(conn: sqlite3.Connection, user_id: int, item_id: int) -> StashItem:
    rows = conn.execute(f"{_SELECT} WHERE i.id = ? AND i.user_id = ?", (item_id, user_id)).fetchall()
    if not rows:
        raise NotFound("Not found")
    return _items(conn, rows)[0]


def changes(conn: sqlite3.Connection, user_id: int, *, since: int, limit: int = MAX_CHANGES) -> StashChanges:
    """Items changed or deleted after the `since` cursor (0 for everything), oldest change first. The change log is
    kept by triggers (migration 22), so every way of writing an item shows up here."""
    limit = max(1, min(limit, MAX_CHANGES))
    # Every cursor handed out is one of this account's own log entries, and an entry only ever moves to a higher seq,
    # so a valid cursor is never past the account's newest. One that is came from before a backup was restored.
    newest = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM stash_changes WHERE user_id = ?", (user_id,)
    ).fetchone()[0]
    if since > newest:
        return StashChanges(items=[], deleted=[], cursor=0, more=False, reset=True)
    rows = conn.execute(
        "SELECT seq, item_id, deleted FROM stash_changes WHERE user_id = ? AND seq > ? ORDER BY seq LIMIT ?",
        (user_id, since, limit + 1),
    ).fetchall()
    more, rows = len(rows) > limit, rows[:limit]
    changed = [row["item_id"] for row in rows if not row["deleted"]]
    found = {}
    if changed:
        found = {item.id: item for item in _items(conn, conn.execute(
            f"{_SELECT} WHERE i.user_id = ? AND i.id IN ({','.join('?' * len(changed))})", (user_id, *changed)
        ).fetchall())}
    return StashChanges(
        items=[found[item_id] for item_id in changed if item_id in found],
        deleted=[row["item_id"] for row in rows if row["deleted"]],
        cursor=rows[-1]["seq"] if rows else since, more=more, reset=False,
    )


def search(conn: sqlite3.Connection, user_id: int, criteria: ItemFilter) -> list[StashItem]:
    """Newest first. Archived items are only returned when asked for."""
    where, params = ["i.user_id = ?"], [user_id]
    if criteria.type:
        where.append("i.type = ?")
        params.append(criteria.type)
    if criteria.tag:
        where.append(
            "EXISTS (SELECT 1 FROM item_tags it JOIN tags t ON t.id = it.tag_id WHERE it.item_id = i.id AND t.name = ?)"
        )
        params.append(criteria.tag.strip().lower())
    if criteria.folder_id is not None:
        where.append("i.folder_id = ?")
        params.append(criteria.folder_id)
    if criteria.reviewed is not None:
        where.append("i.reviewed_at IS NOT NULL" if criteria.reviewed else "i.reviewed_at IS NULL")
    where.append("i.archived_at IS NOT NULL" if criteria.archived else "i.archived_at IS NULL")
    if criteria.query:
        # Words match anywhere, including tags and the saved page's text; the substring match still finds
        # punctuation-only searches like "%" or "_" in titles, notes and addresses.
        pattern = f"%{_escape_like(criteria.query)}%"
        substring = (
            "i.title LIKE ? ESCAPE '\\' OR i.content LIKE ? ESCAPE '\\' OR i.url LIKE ? ESCAPE '\\' OR EXISTS ("
            "SELECT 1 FROM item_links l WHERE l.item_id = i.id AND (l.url LIKE ? ESCAPE '\\' OR l.label LIKE ? ESCAPE '\\'))"
        )
        params += [pattern] * 5
        if match := search_index.match_query(criteria.query):
            where.append(f"({substring} OR {search_index.ITEM_MATCH})")
            params.append(match)
        else:
            where.append(f"({substring})")
    limit = max(1, min(criteria.limit, MAX_PAGE_SIZE))
    rows = conn.execute(
        f"{_SELECT} WHERE {' AND '.join(where)} ORDER BY i.created_at DESC, i.id DESC LIMIT ? OFFSET ?",
        [*params, limit, max(0, criteria.offset)],
    ).fetchall()
    return _items(conn, rows)


def find_link(conn: sqlite3.Connection, user_id: int, url: str) -> StashItem | None:
    rows = conn.execute(
        f"{_SELECT} WHERE i.user_id = ? AND i.type = 'link' AND i.url = ? AND i.archived_at IS NULL "
        "ORDER BY i.id DESC LIMIT 1",
        (user_id, url),
    ).fetchall()
    return _items(conn, rows)[0] if rows else None


def rename_tag(conn: sqlite3.Connection, user_id: int, name: str, new_name: str, *, now: int) -> tuple[str, int, bool]:
    """Renames a tag on every item; when the new name is already a tag, merges the two. Smart lists and rules that
    name the old tag follow it. Returns (the tag's name, how many items were changed, whether it was a merge)."""
    olds, news = normalize_tags([name]), normalize_tags([new_name])
    if len(olds) != 1 or len(news) != 1:  # "#a #b" is two tags: say so rather than quietly use the first
        raise InvalidInput("Give one tag and one new name")
    old, new = olds[0], news[0]
    if old == new:
        raise InvalidInput(f"#{old} already has that name")
    old_row = conn.execute("SELECT id FROM tags WHERE user_id = ? AND name = ?", (user_id, old)).fetchone()
    if old_row is None:
        raise NotFound(f"There's no #{old} tag")
    old_id = old_row["id"]
    item_ids = [row["item_id"] for row in conn.execute("SELECT item_id FROM item_tags WHERE tag_id = ?", (old_id,))]
    new_row = conn.execute("SELECT id FROM tags WHERE user_id = ? AND name = ?", (user_id, new)).fetchone()
    if new_row is None:
        conn.execute("UPDATE tags SET name = ? WHERE id = ? AND user_id = ?", (new, old_id, user_id))
    else:
        conn.execute(
            "INSERT OR IGNORE INTO item_tags (item_id, tag_id) SELECT item_id, ? FROM item_tags WHERE tag_id = ?",
            (new_row["id"], old_id),
        )
        conn.execute("DELETE FROM tags WHERE id = ? AND user_id = ?", (old_id, user_id))  # its item_tags rows go too
    conn.execute("UPDATE smart_lists SET tag = ? WHERE user_id = ? AND tag = ?", (new, user_id, old))
    conn.execute("UPDATE stash_rules SET add_tag = ? WHERE user_id = ? AND add_tag = ?", (new, user_id, old))
    for item_id in item_ids:
        # So clients pick it up.
        conn.execute("UPDATE items SET updated_at = ? WHERE id = ? AND user_id = ?", (now, item_id, user_id))
        search_index.index_item(conn, item_id)
    return new, len(item_ids), new_row is not None


def merge_tags(conn: sqlite3.Connection, user_id: int, names: Sequence[str], into: str, *, now: int) -> tuple[str, int, int]:
    """Replaces several tags with one on every item, in one go: `into` can be one of them or a new name. Smart lists and
    rules follow (see rename_tag). Returns (the tag's name, how many items carry it afterwards,
    how many tags were folded in)."""
    targets = normalize_tags([into])
    if len(targets) != 1:
        raise InvalidInput("Give one name to merge the tags into")
    target = targets[0]
    sources = [name for name in dict.fromkeys(tag for raw in names for tag in normalize_tags([raw])) if name != target]
    if not sources:
        raise InvalidInput("Choose at least one other tag to merge")
    rows = conn.execute(
        f"""SELECT DISTINCT it.item_id FROM item_tags it JOIN tags t ON t.id = it.tag_id
            WHERE t.user_id = ? AND t.name IN ({",".join("?" * (len(sources) + 1))})""",
        (user_id, *sources, target),
    ).fetchall()
    for name in sources:
        rename_tag(conn, user_id, name, target, now=now)
    return target, len(rows), len(sources)


def delete_tags(conn: sqlite3.Connection, user_id: int, names: Sequence[str], *, now: int) -> tuple[int, int, int, int]:
    """Takes tags off every item, archived ones too, and forgets them. A smart list left with nothing to filter on
    would show everything, and a rule left doing nothing would bring nothing, so those go too; lists and rules that do
    more just stop using the tag. Returns (items changed, tags deleted, smart lists deleted, rules deleted)."""
    wanted = list(dict.fromkeys(tag for raw in names for tag in normalize_tags([raw])))
    if not wanted:
        raise InvalidInput("Choose a tag to delete")
    found = conn.execute(
        f"SELECT id, name FROM tags WHERE user_id = ? AND name IN ({','.join('?' * len(wanted))})", (user_id, *wanted)
    ).fetchall()
    if not found:
        raise NotFound(f"There's no #{wanted[0]} tag" if len(wanted) == 1 else "None of those tags exist")
    # Only the tags that existed: a list or rule naming one that doesn't is left alone.
    tag_ids, wanted = [row["id"] for row in found], [row["name"] for row in found]
    marks = ",".join("?" * len(wanted))
    id_marks = ",".join("?" * len(tag_ids))
    item_ids = [row["item_id"] for row in conn.execute(
        f"SELECT DISTINCT item_id FROM item_tags WHERE tag_id IN ({id_marks})", tag_ids)]
    # Their item_tags rows go with them.
    conn.execute(f"DELETE FROM tags WHERE id IN ({id_marks}) AND user_id = ?", (*tag_ids, user_id))
    lists = conn.execute(
        f"""DELETE FROM smart_lists WHERE user_id = ? AND tag IN ({marks})
            AND COALESCE(query, '') = '' AND type IS NULL AND folder_id IS NULL""", (user_id, *wanted)).rowcount
    conn.execute(f"UPDATE smart_lists SET tag = NULL WHERE user_id = ? AND tag IN ({marks})", (user_id, *wanted))
    rules = conn.execute(
        f"""DELETE FROM stash_rules WHERE user_id = ? AND add_tag IN ({marks})
            AND folder_id IS NULL AND NOT mark_reviewed AND NOT archive""", (user_id, *wanted)).rowcount
    conn.execute(f"UPDATE stash_rules SET add_tag = NULL WHERE user_id = ? AND add_tag IN ({marks})", (user_id, *wanted))
    for item_id in item_ids:
        # So clients pick it up.
        conn.execute("UPDATE items SET updated_at = ? WHERE id = ? AND user_id = ?", (now, item_id, user_id))
        search_index.index_item(conn, item_id)
    return len(item_ids), len(tag_ids), lists, rules


def tag_counts(conn: sqlite3.Connection, user_id: int) -> list[TagCount]:
    """Tags on at least one active (non-archived) item, with how many."""
    rows = conn.execute(
        """SELECT t.name, COUNT(*) AS count FROM tags t
               JOIN item_tags it ON it.tag_id = t.id
               JOIN items i ON i.id = it.item_id AND i.archived_at IS NULL
           WHERE t.user_id = ? GROUP BY t.id ORDER BY count DESC, t.name""",
        (user_id,),
    )
    return [TagCount(name=row["name"], count=row["count"]) for row in rows]


def summary(conn: sqlite3.Connection, user_id: int) -> StashSummary:
    by_type = dict.fromkeys(ITEM_TYPES, 0)
    inbox = total = 0
    rows = conn.execute(
        """SELECT type, COUNT(*) AS items, SUM(reviewed_at IS NULL) AS unreviewed FROM items
           WHERE user_id = ? AND archived_at IS NULL GROUP BY type""",
        (user_id,),
    )
    for row in rows:
        by_type[row["type"]] = row["items"]
        total += row["items"]
        inbox += row["unreviewed"]
    archived = conn.execute(
        "SELECT COUNT(*) FROM items WHERE user_id = ? AND archived_at IS NOT NULL", (user_id,)
    ).fetchone()[0]
    changes_cursor = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM stash_changes WHERE user_id = ?", (user_id,)
    ).fetchone()[0]
    return StashSummary(inbox=inbox, total=total, archived=archived, by_type=by_type, changes_cursor=changes_cursor)


# ------------------------------------------------------------------ writing


def create(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    type: str,
    title: str | None,
    content: str | None,
    url: str | None,
    source: str,
    tags: Iterable[str],
    now: int,
    image_names: Sequence[str] = (),
    links: Iterable[ItemLink] = (),
    reviewed: bool = False,
    archived: bool = False,
    folder_id: int | None = None,
    feed_id: int | None = None,
    from_internet: bool | None = False,
) -> StashItem:
    """`from_internet`: the address came from a public feed or an email, not from the person; None when not known.
    `url` is folded in as the first link when it isn't among `links`; items.url always mirrors the first link."""
    if type not in ITEM_TYPES:
        raise InvalidInput(f"type must be one of: {', '.join(ITEM_TYPES)}")
    _check_folder(conn, user_id, folder_id)
    links = with_primary(url, links)
    item_id = conn.execute(
        """INSERT INTO items (user_id, type, title, content, url, image_name, source, reviewed_at, archived_at,
               created_at, updated_at, folder_id, feed_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (user_id, type, title, content, links[0].url if links else None, image_names[0] if image_names else None, source,
         now if reviewed else None, now if archived else None, now, now, folder_id, feed_id),
    ).lastrowid
    _set_tags(conn, user_id, item_id, tags)
    _set_links(conn, user_id, item_id, links, from_internet=from_internet)
    if image_names:
        _set_images(conn, user_id, item_id, image_names)
    pages_repo.queue(conn, item_id, links[0].url if links else None, now=now)
    search_index.index_item(conn, item_id)
    return get(conn, user_id, item_id)


def update(
    conn: sqlite3.Connection,
    user_id: int,
    item_id: int,
    *,
    now: int,
    title=_UNSET,
    content=_UNSET,
    url=_UNSET,
    reviewed: bool | None = None,
    archived: bool | None = None,
    tags: Iterable[str] | None = None,
    links: Iterable[ItemLink] | None = None,
    folder_id=_UNSET,
    image_names: Sequence[str] | None = None,
) -> StashItem:
    """Changes only what is passed. Re-marking an item reviewed or archived keeps the original time.

    `links` replaces the whole list. `url` on its own swaps the primary (first) link and keeps the rest.
    `folder_id=None` takes the item out of its folder. `image_names` keeps those of the item's pictures, in that
    order: it can remove and reorder them, never add (adding is `add_images`).
    """
    current = get(conn, user_id, item_id)
    if image_names is not None:
        image_names = list(dict.fromkeys(image_names))
        if any(name not in current.image_names for name in image_names):
            raise InvalidInput("That picture isn't part of this item")
    if folder_id is not _UNSET:
        _check_folder(conn, user_id, folder_id)
    new_links = None
    if links is not None:
        new_links = [link for link in links if link.url]
    elif url is not _UNSET:
        rest = current.links[1:]
        if not url:
            new_links = rest
        elif current.links and current.links[0].url == url:
            new_links = current.links
        else:
            new_links = [ItemLink(url=url), *rest]
    if new_links is not None:
        url = new_links[0].url if new_links else None
    sets, params = [], []
    for column, value in (("title", title), ("content", content), ("url", url), ("folder_id", folder_id)):
        if value is not _UNSET:
            sets.append(f"{column} = ?")
            params.append(value)
    for column, flag in (("reviewed_at", reviewed), ("archived_at", archived)):
        if flag is not None:
            sets.append(f"{column} = CASE WHEN ? THEN COALESCE({column}, ?) ELSE NULL END")
            params += [int(flag), now]
    if sets or tags is not None or image_names is not None:
        sets.append("updated_at = ?")
        params.append(now)
        conn.execute(f"UPDATE items SET {', '.join(sets)} WHERE id = ? AND user_id = ?", [*params, item_id, user_id])
    if tags is not None:
        _set_tags(conn, user_id, item_id, tags)
    if new_links is not None:
        _set_links(conn, user_id, item_id, new_links, from_internet=False)  # an address added here was typed in
        pages_repo.queue(conn, item_id, url, now=now)
    if image_names is not None:
        _set_images(conn, user_id, item_id, image_names)
    search_index.index_item(conn, item_id)
    return get(conn, user_id, item_id)


def add_images(conn: sqlite3.Connection, user_id: int, item_id: int, names: Sequence[str], *, now: int) -> StashItem:
    """Adds pictures after the item's others."""
    current = get(conn, user_id, item_id)
    _set_images(conn, user_id, item_id, [*current.image_names, *names])
    conn.execute("UPDATE items SET updated_at = ? WHERE id = ? AND user_id = ?", (now, item_id, user_id))
    return get(conn, user_id, item_id)


def set_title_if_missing(conn: sqlite3.Connection, item_id: int, title: str | None) -> None:
    """Gives an untitled item a title (e.g. from its web page), never overwriting one the user wrote."""
    if title:
        conn.execute("UPDATE items SET title = ? WHERE id = ? AND title IS NULL", (title[:1000], item_id))


def existing_link_urls(conn: sqlite3.Connection, user_id: int, urls: Iterable[str]) -> set[str]:
    """Which of these URLs the user already has, as an item's url or as one of an item's links."""
    wanted = list(dict.fromkeys(urls))
    found: set[str] = set()
    for start in range(0, len(wanted), 500):
        chunk = wanted[start:start + 500]
        marks = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"""SELECT url FROM items WHERE user_id = ? AND url IN ({marks})
                UNION SELECT l.url FROM item_links l JOIN items i ON i.id = l.item_id
                WHERE i.user_id = ? AND l.url IN ({marks})""",
            [user_id, *chunk, user_id, *chunk],
        )
        found.update(row[0] for row in rows)
    return found


def image_names_for_user(conn: sqlite3.Connection, user_id: int) -> list[str]:
    rows = conn.execute(
        """SELECT image_name FROM items WHERE user_id = ? AND image_name IS NOT NULL
           UNION SELECT ii.image_name FROM item_images ii JOIN items i ON i.id = ii.item_id WHERE i.user_id = ?""",
        (user_id, user_id),
    )
    return [row[0] for row in rows]


def delete(conn: sqlite3.Connection, user_id: int, item_id: int) -> list[str]:
    """Deletes an item. Returns its pictures' names so the caller can remove the files."""
    item = get(conn, user_id, item_id)
    conn.execute("DELETE FROM items WHERE id = ? AND user_id = ?", (item_id, user_id))
    _drop_unused_tags(conn, user_id)
    return item.image_names
