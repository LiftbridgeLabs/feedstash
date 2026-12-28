"""Capturing into the stash: validating input, storing images, and saving feed articles."""

import json
import logging
from dataclasses import dataclass, field

from app.clock import now
from app.db import Database
from app.db.models import ItemLink, PageJob, StashItem
from app.db.repositories import articles as articles_repo
from app.db.repositories import items as items_repo
from app.db.repositories import pages as pages_repo
from app.db.repositories import stash_folders, stash_rules
from app.errors import InvalidInput
from app.feeds import to_stash
from app.feeds.ingest import site_of
from app.images import ImageStore
from app.markers import split_markers
from app.pages.fetch import Page, extract
from app.services.pages import store_page

log = logging.getLogger("feedstash.stash")

MAX_FOLDER_NAME = 200
MAX_TITLE = 1000
MAX_URL = 4000
MAX_SOURCE = 50
MAX_CONTENT = 1_000_000
MAX_LINKS = 100
MAX_PAGE_HTML = 5 * 1024 * 1024


def parse_tags(value) -> list[str]:
    """Tags arrive as a list, a JSON array string (phone apps, email worker) or comma-separated text."""
    if value is None:
        return []
    if isinstance(value, list | tuple):
        return [str(tag) for tag in value]
    text = str(value).strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return [str(tag) for tag in parsed]
    return text.split(",")


def parse_links(value) -> list[ItemLink] | None:
    """Links arrive as a list of URLs or {url, label} objects, a JSON string of either (multipart forms can't send
    lists), or one URL per line. None means the field wasn't sent, which differs from an empty list."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except ValueError:
            value = text.splitlines()
    if not isinstance(value, list | tuple):
        value = [value]
    links = []
    for entry in value:
        url, label = (entry.get("url"), entry.get("label")) if isinstance(entry, dict) else (entry, None)
        if url := _link(url, MAX_URL):
            links.append(ItemLink(url=url, label=_line(label, MAX_TITLE)))
    if len(links) > MAX_LINKS:
        raise InvalidInput(f"An item can have at most {MAX_LINKS} links")
    return links


def parse_folder_id(value) -> int | None:
    """A stash folder's id, from JSON (a number, or null for none) or a form field (text; empty for none)."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise InvalidInput("folderId must be a folder's id")
    try:
        folder_id = int(value)
    except (TypeError, ValueError):
        raise InvalidInput("folderId must be a folder's id") from None
    if folder_id <= 0:
        raise InvalidInput("folderId must be a folder's id")
    return folder_id


# Link schemes that run code or pass off inline content as a page. Anything else is kept: people save app links
# (mailto:, obsidian:, things:) as well as web pages.
UNSAFE_SCHEMES = ("javascript:", "vbscript:", "data:", "file:")


def _link(value, limit: int) -> str | None:
    """A link: trimmed and clipped like any line, and refused if its scheme could run code where it's shown."""
    url = _line(value, limit)
    # Browsers ignore whitespace and control characters inside a scheme ("java\tscript:"), so compare without them.
    if url and "".join(ch for ch in url if ch > " ").lower().startswith(UNSAFE_SCHEMES):
        raise InvalidInput("Links must be web addresses (or app links), not javascript:, data: or file: addresses")
    return url


def _line(value, limit: int) -> str | None:
    """A single-line field: trimmed, clipped, empty becomes None."""
    if value is None:
        return None
    return str(value).strip()[:limit] or None


def _body(value) -> str | None:
    """Free text keeps its whitespace (snippets can be code), but blank becomes None."""
    if value is None or not str(value).strip():
        return None
    return str(value)[:MAX_CONTENT]


@dataclass(frozen=True, slots=True)
class Capture:
    type: str
    title: str | None = None
    content: str | None = None
    url: str | None = None
    source: str | None = None
    tags: list[str] = field(default_factory=list)
    images: list[bytes] = field(default_factory=list)
    links: list[ItemLink] = field(default_factory=list)
    folder_id: int | None = None
    folder_name: str | None = None  # a folder by name, made if it doesn't exist yet
    # The page as the client saw it (the browser extension sends the open tab), for sites that block servers.
    page_html: str | None = None

    @classmethod
    def from_fields(cls, fields: dict, *, images: list[bytes] | None = None) -> "Capture":
        page_html = fields.get("pageHtml")
        return cls(
            folder_name=_line(fields.get("folder"), MAX_FOLDER_NAME),
            type=str(fields.get("type") or "").strip(),
            title=_line(fields.get("title"), MAX_TITLE),
            content=_body(fields.get("content")),
            url=_link(fields.get("url"), MAX_URL),
            links=parse_links(fields.get("links")) or [],
            source=_line(fields.get("source"), MAX_SOURCE),
            tags=parse_tags(fields.get("tags")),
            images=[image for image in images or [] if image],
            folder_id=parse_folder_id(fields.get("folderId")),
            page_html=page_html[:MAX_PAGE_HTML] if isinstance(page_html, str) and page_html.strip() else None,
        )


def _check(capture: Capture) -> None:
    if capture.type not in items_repo.ITEM_TYPES:
        raise InvalidInput(f"type must be one of: {', '.join(items_repo.ITEM_TYPES)}")
    if capture.type == "link" and not (capture.url or capture.links):
        raise InvalidInput("A link needs a url")
    if capture.type == "snippet" and not (capture.content or capture.links):
        raise InvalidInput("A note needs some text or a link")
    if capture.type == "screenshot" and not capture.images:
        raise InvalidInput("A screenshot needs an image")
    if len(capture.images) > items_repo.MAX_IMAGES:
        raise InvalidInput(f"An item can have at most {items_repo.MAX_IMAGES} pictures")
    if capture.type == "email" and not (capture.title or capture.content):
        raise InvalidInput("An email needs a subject or a body")


def _sent_page(capture: Capture) -> Page | None:
    """Extracts the page a client sent along. A page that can't be read is ignored: the server fetches it instead."""
    url = capture.url or (capture.links[0].url if capture.links else None)
    if not capture.page_html or not pages_repo.is_web_url(url):
        return None
    try:
        return extract(capture.page_html, url)
    except Exception:
        log.warning("Couldn't read the page sent from %s", site_of(url), exc_info=True)
        return None


def capture(db: Database, images: ImageStore, user_id: int, item: Capture, *, default_source: str) -> StashItem:
    _check(item)
    source = item.source or default_source
    title, content, tags, folder_name = item.title, item.content, item.tags, item.folder_name
    if source == "email":
        # Mail has no interface to click, so the subject (and marker-only body lines) can say where it goes.
        marked = split_markers(item.title or "", item.content or "")
        title = marked.title or item.title
        content = marked.body or None
        tags = [*item.tags, *(tag for tag in marked.tags if tag not in item.tags)]
        folder_name = folder_name or marked.folder
    page = _sent_page(item)  # before the transaction: extracting can take a moment
    image_names = save_images(images, item.images)
    try:
        with db.transaction() as conn:
            timestamp = now()
            folder_id = item.folder_id
            if folder_id is None and folder_name:
                folder_id = stash_folders.get_or_create(conn, user_id, folder_name).id
            created = items_repo.create(
                conn, user_id, type=item.type, title=title, content=content, url=item.url,
                links=item.links, image_names=image_names, source=source, tags=tags,
                now=timestamp, folder_id=folder_id, from_internet=source == "email",
            )
            stash_rules.apply(conn, user_id, created.id, now=timestamp)
            if page is not None and pages_repo.is_web_url(created.url):
                store_page(conn, PageJob(item_id=created.id, url=created.url, attempts=1), page, now=timestamp)
            return items_repo.get(conn, user_id, created.id)
    except BaseException:
        delete_images(images, image_names)  # don't leave orphaned files behind
        raise


def save_images(images: ImageStore, data: list[bytes]) -> list[str]:
    """Stores the pictures; if one is refused, the ones already stored are removed again."""
    names: list[str] = []
    try:
        for picture in data:
            names.append(images.save(picture))
    except BaseException:
        delete_images(images, names)
        raise
    return names


def delete_images(images: ImageStore, names: list[str]) -> None:
    for name in names:
        images.delete(name)


def add_images(db: Database, images: ImageStore, user_id: int, item_id: int, data: list[bytes]) -> StashItem:
    if not data:
        raise InvalidInput("Choose a picture to add")
    names = save_images(images, data)
    try:
        with db.transaction() as conn:
            return items_repo.add_images(conn, user_id, item_id, names, now=now())
    except BaseException:
        delete_images(images, names)
        raise


def update(db: Database, images: ImageStore, user_id: int, item_id: int, fields: dict) -> StashItem:
    """Applies the fields present in a PATCH body: title, content, url, links, reviewed, archived, tags, folderId,
    images (the pictures to keep, in order, as their /uploads/ paths)."""
    changes: dict = {}
    if "title" in fields:
        changes["title"] = _line(fields["title"], MAX_TITLE)
    if "url" in fields:
        changes["url"] = _link(fields["url"], MAX_URL)
    if "content" in fields:
        changes["content"] = _body(fields["content"])
    for flag in ("reviewed", "archived"):
        if fields.get(flag) is not None:
            changes[flag] = bool(fields[flag])
    if fields.get("tags") is not None:
        changes["tags"] = parse_tags(fields["tags"])
    if (links := parse_links(fields.get("links"))) is not None:
        changes["links"] = links
    if "folderId" in fields:
        changes["folder_id"] = parse_folder_id(fields["folderId"])
    if fields.get("images") is not None:
        changes["image_names"] = parse_image_paths(fields["images"])
    with db.transaction() as conn:
        before = items_repo.get(conn, user_id, item_id).image_names
        updated = items_repo.update(conn, user_id, item_id, now=now(), **changes)
    delete_images(images, [name for name in before if name not in updated.image_names])
    return updated


def parse_image_paths(value) -> list[str]:
    """["/uploads/abc.png", ...] (or bare names) -> ["abc.png", ...]."""
    if not isinstance(value, list) or not all(isinstance(path, str) for path in value):
        raise InvalidInput("images must be a list of picture paths")
    return [path.removeprefix("/uploads/") for path in value]


def remove(db: Database, images: ImageStore, user_id: int, item_id: int) -> None:
    with db.transaction() as conn:
        image_names = items_repo.delete(conn, user_id, item_id)
    delete_images(images, image_names)


def stash_article(db: Database, user_id: int, article_id: int) -> tuple[StashItem, bool]:
    """Saves a feed article as a link. Returns the item and whether it was newly created."""
    with db.transaction() as conn:
        article = articles_repo.get(conn, user_id, article_id)
        return to_stash.stash_article(conn, user_id, article, now=now())


RULES_BATCH = 200


def apply_rules_to_everything(db: Database, user_id: int) -> int:
    """Runs the stash rules over every unarchived item, a batch per transaction: one transaction over a whole stash
    would hold SQLite's only write lock long enough to stall feed refreshes and page saving. Returns how many
    items changed."""
    with db.transaction() as conn:
        ids = stash_rules.unarchived_item_ids(conn, user_id)
    changed = 0
    for start in range(0, len(ids), RULES_BATCH):
        with db.transaction() as conn:
            changed += stash_rules.apply_to_items(conn, user_id, ids[start:start + RULES_BATCH], now=now())
    return changed
