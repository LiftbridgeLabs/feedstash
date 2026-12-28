"""Following feeds and importing OPML."""

import asyncio
from dataclasses import dataclass
from urllib.parse import urlparse

from app import opml
from app.clock import now as current_time
from app.db import Database
from app.db.models import Feed, FeedFetchState
from app.db.repositories import feeds as feeds_repo
from app.db.repositories import folders as folders_repo
from app.errors import Conflict, InvalidInput
from app.feeds import ingest, reddit
from app.feeds.fetcher import Fetcher, FetchError, FetchResult, RateLimited, create_client, normalize_url
from app.settings import Settings
from app.text import collapse_whitespace


@dataclass(frozen=True, slots=True)
class ImportResult:
    added: int
    skipped: int
    folders_created: int
    pending: list[FeedFetchState]  # imported feeds that still need their first fetch


async def follow(
    db: Database,
    settings: Settings,
    user_id: int,
    *,
    url: str,
    folder_id: int | None = None,
    folder_name: str | None = None,
    title: str | None = None,
) -> Feed:
    """Finds the feed behind `url` (or a subreddit's, for "r/name"), subscribes to it (optionally in a new folder) and
    stores its articles."""
    subreddit = reddit.name(url)
    if subreddit is None and reddit.looks_like_one(url):
        raise InvalidInput("That isn't a subreddit's name: they're 2 to 21 letters, numbers or underscores.")
    url = reddit.feed_url(url) or url
    try:
        async with create_client() as client:
            result = await Fetcher(client).discover(url)
    except RateLimited as exc:
        # Nothing is followed: without an answer there's no telling a real feed (or subreddit) from a typo.
        address = normalize_url(url)  # as fetched: "example.com/feed" has no host until it gets its https://
        ingest.rest_site(address, exc.retry_after)
        what = f"r/{subreddit}" if subreddit else "this feed"
        site = "Reddit" if subreddit else urlparse(address).netloc
        raise InvalidInput(f"{site} asked FeedStash to slow down, so it couldn't check {what}. "
                           "Try again in a few minutes.") from exc
    except FetchError as exc:
        if subreddit and exc.status == 404:  # Reddit's answer for a name that's free, banned or misspelled
            raise InvalidInput(f"Reddit has no subreddit called r/{subreddit}. Check the spelling.") from exc
        raise InvalidInput(str(exc)) from exc
    return await asyncio.to_thread(
        _save_followed, db, settings, user_id, result, folder_id=folder_id, folder_name=folder_name, title=title
    )


def _save_followed(
    db: Database, settings: Settings, user_id: int, result: FetchResult, *,
    folder_id: int | None, folder_name: str | None, title: str | None,
) -> Feed:
    now = current_time()
    with db.transaction() as conn:
        if feeds_repo.is_followed(conn, user_id, result.url):
            raise Conflict("You already follow this feed")
        if collapse_whitespace(folder_name):
            folder_id = folders_repo.get_or_create(conn, user_id, folder_name).id
        feed_id = feeds_repo.create(
            conn, user_id,
            url=result.url,
            title=title if collapse_whitespace(title) else result.feed.title,
            folder_id=folder_id,
            site_url=result.feed.site_url,
            etag=result.etag,
            last_modified=result.last_modified,
            fetched_at=now,
        )
        ingest.save_entries(conn, feed_id, result.feed, first_fetch=True, retention_days=settings.retention_days,
                            now=now, from_internet=result.from_internet)
        return feeds_repo.get(conn, user_id, feed_id)


@dataclass(frozen=True, slots=True)
class FeedChanges:
    """What an edit of a followed feed asks for. None leaves a field as it is; the folder has its own flag, since
    None there means Uncategorized."""

    url: str | None = None
    title: str | None = None
    move: bool = False
    folder_id: int | None = None
    auto_stash: bool | None = None
    full_text: bool | None = None
    open_website: bool | None = None


async def update(db: Database, settings: Settings, user_id: int, feed_id: int, changes: FeedChanges) -> Feed:
    """Applies an edit of a followed feed: all of it, or none of it when any part is refused.

    A new address (e.g. after a site moved) keeps the feed's name, folder and articles. It is fetched first, so a
    wrong one is rejected instead of breaking the feed, and only then is everything saved in one transaction."""
    result: FetchResult | None = None
    if changes.url is not None:
        try:
            async with create_client() as client:
                result = await Fetcher(client).discover(changes.url)
        except FetchError as exc:
            raise InvalidInput(str(exc)) from exc

    def save() -> Feed:
        now = current_time()
        with db.transaction() as conn:
            if result is not None:
                feeds_repo.change_source(
                    conn, user_id, feed_id, url=result.url, site_url=result.feed.site_url, etag=result.etag,
                    last_modified=result.last_modified, fetched_at=now,
                )
                # Like a first fetch, the new address's backlog isn't auto-saved to the stash; unlike one, entries
                # older than retention aren't taken, or articles the cleanup already removed would come back unread.
                ingest.save_entries(
                    conn, feed_id, result.feed, first_fetch=True, keep_old=False,
                    retention_days=settings.retention_days, now=now, from_internet=result.from_internet,
                )
            if changes.title is not None:
                feeds_repo.rename(conn, user_id, feed_id, changes.title)
            if changes.move:
                feeds_repo.move(conn, user_id, feed_id, changes.folder_id)
            if changes.auto_stash is not None:
                feeds_repo.set_auto_stash(conn, user_id, feed_id, changes.auto_stash)
            if changes.full_text is not None:
                feeds_repo.set_full_text(conn, user_id, feed_id, changes.full_text)
            if changes.open_website is not None:
                feeds_repo.set_open_website(conn, user_id, feed_id, changes.open_website)
            return feeds_repo.get(conn, user_id, feed_id)

    return await asyncio.to_thread(save)


def import_opml(db: Database, user_id: int, data: bytes) -> ImportResult:
    """Adds the OPML file's feeds (skipping ones already followed). Articles are fetched later."""
    try:
        outlines = opml.parse_opml(data)
    except ValueError as exc:
        raise InvalidInput(str(exc)) from exc

    added = skipped = 0
    with db.transaction() as conn:
        folders_before = folders_repo.names(conn, user_id)
        for folder_name, url, title in outlines:
            if not url.lower().startswith(("http://", "https://")) or feeds_repo.is_followed(conn, user_id, url):
                skipped += 1
                continue
            folder_id = folders_repo.get_or_create(conn, user_id, folder_name).id if folder_name else None
            feeds_repo.create(conn, user_id, url=url, title=collapse_whitespace(title) or url, folder_id=folder_id)
            added += 1
        folders_created = len(folders_repo.names(conn, user_id) - folders_before)
        pending = feeds_repo.never_fetched(conn, user_id)
    return ImportResult(added=added, skipped=skipped, folders_created=folders_created, pending=pending)
