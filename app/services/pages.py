"""Saves the web pages behind stash items in the background: link previews, readable copies and search text. It
also fetches full text for feeds that ask for it (see services/full_text).

Items queue their page when they're saved or their address changes (see the items repository); this worker
fetches what's due. Run it in one process only, like the feed refresher.
"""

import asyncio
import contextlib
import logging
import sqlite3

from app.clock import now
from app.db import Database
from app.storage import Storage
from app.db.models import FullTextJob, PageJob
from app.db.repositories import articles as articles_repo
from app.db.repositories import items as items_repo
from app.db.repositories import pages as pages_repo
from app.db.repositories import search
from app.feeds.ingest import site_of
from app.pages.fetch import NotAWebPage, Page, PageBlocked, PageError, create_client, fetch_page
from app.services import full_text

log = logging.getLogger("feedstash.pages")

BATCH_SIZE = 4
IDLE_SECONDS = 2


def store_page(conn: sqlite3.Connection, job: PageJob, page: Page, *, now: int) -> bool:
    """Saves a page (fetched here, or sent by a client that had it open), gives an untitled item the page's title,
    and reindexes the item. False when the item was deleted or its address changed meanwhile."""
    saved = pages_repo.save_ready(
        conn, job, now=now, title=page.title, description=page.description, image_url=page.image_url,
        site_name=page.site_name, text=page.text, html=page.html,
    )
    if saved:
        items_repo.set_title_if_missing(conn, job.item_id, page.title)
        search.index_item(conn, job.item_id)
    return saved


class PageWorker:
    def __init__(self, db: Database, storage: Storage | None = None):
        self._db = db
        self._storage = storage  # a server at its storage limit doesn't save new page copies
        self._task: asyncio.Task | None = None
        self._stale_checked_at = 0

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="page-capture")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def run_once(self) -> int:
        """Fetches the pages that are due. Returns how many were handled."""
        jobs, articles = await asyncio.to_thread(self._claim)
        if jobs or articles:
            # Measuring storage walks the uploads folder: once per batch, and off the event loop.
            full = bool(jobs) and await asyncio.to_thread(self._storage_full)
            async with create_client() as client:
                await asyncio.gather(
                    *(self._handle(client, job, full) for job in jobs),
                    *(self._handle_article(client, job) for job in articles),
                )
        return len(jobs) + len(articles)

    def _claim(self) -> tuple[list[PageJob], list[FullTextJob]]:
        with self._db.transaction() as conn:
            return (pages_repo.claim(conn, now=now(), limit=BATCH_SIZE),
                    articles_repo.claim_full_text(conn, now=now(), limit=BATCH_SIZE))

    def _storage_full(self) -> bool:
        return self._storage is not None and self._storage.full

    def _reset_interrupted(self, *, stale_only: bool = False) -> None:
        with self._db.transaction() as conn:
            before = now() - articles_repo.FULL_TEXT_STALE_SECONDS if stale_only else None
            articles_repo.reset_interrupted_full_text(conn, before=before)

    def _full_text_failed(self, job: FullTextJob, error: str) -> None:
        with self._db.transaction() as conn:
            articles_repo.save_full_text_failure(conn, job.article_id, error, now=now())

    async def _handle_article(self, client, job: FullTextJob) -> None:
        try:
            await full_text.fetch(self._db, client, job)
        except Exception as exc:
            # The site, not the address: an article's link can be a signed or private one.
            log.exception("Unexpected error fetching the full text of article %d (%s)", job.article_id, site_of(job.url))
            # Recorded, or the article would stay "working" and never be offered again. If even this fails, the
            # stale check in _run picks it up.
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._full_text_failed, job, f"Unexpected error ({exc.__class__.__name__})")

    async def _handle(self, client, job: PageJob, storage_full: bool = False) -> None:
        if storage_full:
            await asyncio.to_thread(self._failed, job, "Not saved: this server's storage is full", True)
            return
        try:
            page = await fetch_page(client, job.url, from_internet=job.from_internet)
        except NotAWebPage as exc:
            await asyncio.to_thread(self._skipped, job, str(exc))
        except PageBlocked as exc:
            await asyncio.to_thread(self._failed, job, str(exc), True)
        except PageError as exc:
            await asyncio.to_thread(self._failed, job, str(exc))
        except Exception as exc:
            log.exception("Unexpected error saving the page of item %d (%s)", job.item_id, site_of(job.url))
            await asyncio.to_thread(self._failed, job, f"Unexpected error ({exc.__class__.__name__})")
        else:
            await asyncio.to_thread(self._ready, job, page)

    def _ready(self, job: PageJob, page: Page) -> None:
        with self._db.transaction() as conn:
            store_page(conn, job, page, now=now())

    def _skipped(self, job: PageJob, reason: str) -> None:
        with self._db.transaction() as conn:
            pages_repo.save_skipped(conn, job, now=now(), reason=reason)

    def _failed(self, job: PageJob, error: str, final: bool = False) -> None:
        with self._db.transaction() as conn:
            pages_repo.save_failure(conn, job, now=now(), error=error, final=final)

    async def _run(self) -> None:
        await asyncio.sleep(1)
        await asyncio.to_thread(self._reset_interrupted)
        while True:
            try:
                if now() - self._stale_checked_at >= articles_repo.FULL_TEXT_STALE_SECONDS:
                    self._stale_checked_at = now()
                    await asyncio.to_thread(self._reset_interrupted, stale_only=True)
                handled = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Saving pages failed")
                handled = 0
            if not handled:
                await asyncio.sleep(IDLE_SECONDS)
