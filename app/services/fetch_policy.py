"""Whether feeds, saved pages and mailboxes may be fetched at private addresses (the server's own network).

FETCH_PUBLIC_ONLY settles it when it's set. Otherwise the server decides for itself: one person's server reaches
its own network, since people follow feeds there. Once there's a second account, or an invite waiting for one,
any of those people could aim a feed or a saved link at the owner's network and read what answers, so private
addresses are refused unless an admin allows them.
"""

from dataclasses import dataclass

from app.clock import now
from app.db import Database
from app.db.repositories import app_settings as app_settings_repo
from app.db.repositories import invites as invites_repo
from app.db.repositories import users as users_repo
from app.settings import Settings

ALLOW_PRIVATE = "fetch.allow_private"


@dataclass(frozen=True)
class FetchPolicy:
    public_only: bool  # what's in force
    fixed: bool  # FETCH_PUBLIC_ONLY is set, so nothing in the app changes it
    shared: bool  # more than one account, or an invite waiting
    allow_private: bool  # the admin's choice, which counts only on a shared server that isn't fixed


def current(db: Database, settings: Settings) -> FetchPolicy:
    with db.transaction() as conn:
        shared = users_repo.count(conn) > 1 or invites_repo.any_pending(conn, now=now())
        allow = app_settings_repo.get_all(conn, ALLOW_PRIVATE).get(ALLOW_PRIVATE) == "1"
    if settings.fetch_public_only is not None:
        return FetchPolicy(settings.fetch_public_only, True, shared, allow)
    return FetchPolicy(shared and not allow, False, shared, allow)


def set_allow_private(db: Database, allow: bool) -> None:
    with db.transaction() as conn:
        app_settings_repo.set_many(conn, {ALLOW_PRIVATE: "1" if allow else "0"})
