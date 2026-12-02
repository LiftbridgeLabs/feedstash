"""Application factory. Run with:  python -m app   (or  uvicorn --factory app.main:create_app)"""

import asyncio
import logging
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.middleware.sessions import SessionMiddleware

from app import netguard, tempdir
from app.crypto import SecretBox
from app.services import account_transfer, fetch_policy
from app.services.passkeys import CEREMONY_SECONDS as PASSKEY_SECONDS
from app.storage import Storage
from app.db import Database
from app.db.repositories import app_settings as app_settings_repo
from app.feeds import ingest
from app.feeds.scheduler import RefreshScheduler
from app.images import ImageStore
from app.logs import LogFiles, LogSettings
from app.services.mail import MailWorker
from app.services.pages import PageWorker
from app.services.updates import create_checker
from app.settings import Settings, resolve_secret_key
from app.web import auth, errors, pages, security
from app.web.sso import SignIn
from app.web.api import accounts as accounts_api
from app.web.api import articles as articles_api
from app.web.api import email_settings as email_settings_api
from app.web.api import feeds as feeds_api
from app.web.api import folders as folders_api
from app.web.api import greader as greader_api
from app.web.api import imports as imports_api
from app.web.api import fetching as fetching_api
from app.web.api import logs as logs_api
from app.web.api import sign_in as sign_in_api
from app.web.api import mail as mail_api
from app.web.api import opml as opml_api
from app.web.api import stash as stash_api
from app.web.api import stash_organize as stash_organize_api
from app.web.api import tokens as tokens_api
from app.web.api import tree as tree_api
from app.web.api import two_step as two_step_api
from app.web.api import passkeys as passkeys_api
from app.web.api import updates as updates_api
from app.web.challenges import Challenges
from app.web.ratelimit import LoginLimiter

log = logging.getLogger("feedstash")
# Browsers share cookies across ports on one host, so this must differ from other apps on localhost.
SESSION_COOKIE = "feedstash_session"


MAX_REQUEST_BYTES = 32 * 1024 * 1024


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    _configure_logging()
    log_files = LogFiles(settings.database_path.parent / "logs")
    log_default = LogSettings(requests=settings.log_requests)
    log_files.apply(log_default)
    tempdir.ensure(settings.database_path.parent / "tmp")
    db = Database(settings.database_path)
    if settings.fetch_public_only is None:
        # The server decides for itself, and the answer changes with its accounts. Until it's first asked (the
        # database may not exist yet), only public addresses.
        netguard.configure(public_only=True, refuse=settings.fetch_refuse,
                           decide=lambda: fetch_policy.current(db, settings).public_only)
    else:
        netguard.configure(public_only=settings.fetch_public_only, refuse=settings.fetch_refuse)
    secret_key = resolve_secret_key(settings)
    secrets = SecretBox(secret_key)
    sign_in = SignIn(settings, secrets)
    images = ImageStore(settings.uploads_dir)
    scheduler = RefreshScheduler(db, settings)
    storage = Storage(settings.database_path, settings.uploads_dir, settings.storage_limit_gb)
    page_worker = PageWorker(db, storage)
    mail_worker = MailWorker(db, images, secrets, settings.mail_poll_minutes, storage)
    ingest.set_stash_room(lambda: not storage.full)
    # A managed server is updated by whoever hosts it, so it doesn't tell its admins about new releases.
    update_checker = create_checker(enabled=settings.update_check and not settings.managed, version=settings.feedstash_version)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.initialize()
        with db.transaction() as conn:
            log_files.apply(LogSettings.from_strings(app_settings_repo.get_all(conn, "logs."), log_default))
            sign_in.load(conn)
        _warn_about_sign_in(settings, sign_in)
        if settings.scheduler_enabled:
            scheduler.start()
            if mail_worker.has_mailboxes():  # nothing to check until someone connects one
                mail_worker.start()
            if settings.page_capture:
                page_worker.start()
        yield
        await scheduler.stop()
        await mail_worker.stop()
        await page_worker.stop()
        await update_checker.close()
        leftovers = list(app.state.background_tasks)
        for task in leftovers:
            task.cancel()
        await asyncio.gather(*leftovers, return_exceptions=True)  # let them unwind before the database closes

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.db = db
    app.state.images = images
    app.state.storage = storage
    app.state.secrets = secrets
    app.state.mail_worker = mail_worker
    app.state.update_checker = update_checker
    app.state.log_files = log_files
    app.state.log_default = log_default
    app.state.sign_in = sign_in
    app.state.login_limiter = LoginLimiter()
    app.state.passkey_challenges = Challenges(PASSKEY_SECONDS)
    # "Forgot password?": a few reset emails an hour per address asked about, and per sender, found or not.
    app.state.reset_limiter = LoginLimiter(per_account=3, per_address=10, window_seconds=60 * 60)
    app.state.background_tasks = set()

    # The largest real upload is a 20 MB image with a few fields; nothing bigger is read into memory. Added first,
    # so it sits innermost: its 413 is raised where the endpoint reads the body, inside the app's error handling.
    app.add_middleware(security.BodySizeLimit, max_bytes=MAX_REQUEST_BYTES,
                       larger={"/api/account/import": account_transfer.MAX_UPLOAD_BYTES})
    security.install(app)
    errors.install(app)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key,
        session_cookie=SESSION_COOKIE,
        max_age=settings.session_days * 86400,
        same_site="lax",
        https_only=settings.secure_cookies is True,
    )
    if settings.secure_cookies is None:  # both http and https addresses: Secure only on https responses
        app.add_middleware(security.SecureCookieOverHttps, cookie_name=SESSION_COOKIE)
    for router in (
        pages.router, auth.router, tree_api.router, articles_api.router, folders_api.router, feeds_api.router,
        opml_api.router, imports_api.router, stash_api.router, stash_api.uploads_router, stash_organize_api.router,
        mail_api.router, tokens_api.router, accounts_api.router, updates_api.router, logs_api.router, fetching_api.router, sign_in_api.router, email_settings_api.router,
        two_step_api.router, passkeys_api.router,
    ):
        app.include_router(router)
    # The Google Reader API, for other reader apps. Clients disagree about the address: some take the server's
    # own and add /reader/api/0 themselves (as with Miniflux), others take FreshRSS's /api/greader.php. Both work.
    for prefix in ("", "/api/greader.php"):
        app.include_router(greader_api.router, prefix=prefix)
    app.mount("/static", RevalidatedStaticFiles(directory=pages.STATIC_DIR), name="static")
    return app


class RevalidatedStaticFiles(StaticFiles):
    """Static files the browser must re-check on every load (cheap: ETag), so an update shows up right away
    instead of after the browser's guess at a cache lifetime."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        raise SystemExit(f"Invalid configuration:\n{exc}") from None


class RedactCredentials(logging.Filter):
    """Hides credentials that clients put in a URL's query (`?token=` reads, the Reader API's
    `ClientLogin?Passwd=`) from the access log, which `docker logs` shows to anyone with access to the host."""

    _SECRET = re.compile(r"((?:^|[?&])(?:token|passwd|password|auth)=)[^&\s]*", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3 and isinstance(record.args[2], str):
            args = list(record.args)
            args[2] = self._SECRET.sub(r"\1[hidden]", args[2])  # uvicorn's access line: client, method, path, ...
            record.args = tuple(args)
        return True


def _configure_logging() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)  # otherwise every feed fetch is logged
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactCredentials) for f in access.filters):
        access.addFilter(RedactCredentials())




def _warn_about_sign_in(settings: Settings, sign_in: SignIn) -> None:
    if "*" in [part.strip() for part in settings.forwarded_allow_ips.split(",")]:
        log.warning(
            "FORWARDED_ALLOW_IPS is *: anyone can claim any address with X-Forwarded-For and get past the sign-in "
            "rate limit. Remove it to use the default (private networks) or set it to your reverse proxy's address"
        )
    external = bool(sign_in.providers())
    if settings.dev_login:
        log.warning("DEV_LOGIN is enabled: anyone who can reach this server can sign in")
    elif not (settings.password_login or external):
        log.warning("PASSWORD_LOGIN is off and neither Google nor OIDC is configured; nobody can sign in")
    elif external and not sign_in.has_allowed_list:
        log.warning(
            "The allowed list is empty (ALLOWED_EMAILS, ALLOWED_DOMAINS and Settings → Sign-in); Google/OIDC sign-ins "
            "only work for emails that already have a password account"
        )
