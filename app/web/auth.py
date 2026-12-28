"""Signing in: passwords, Google and any OpenID Connect provider for the web app; API tokens for the clients.

Who may use the app: accounts with a FeedStash password (created on purpose), and anyone whose Google or OIDC
email is on the allowed list (ALLOWED_EMAILS / ALLOWED_DOMAINS, plus Settings → Sign-in). The providers themselves
are in app/web/sso.py.
"""

import asyncio
import html
import ipaddress
import logging
import secrets

import httpx
from authlib.integrations.starlette_client import OAuthError
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from app.clock import now
from app.db import Database
from app.db.models import User
from app.db.repositories import invites as invites_repo
from app.db.repositories import password_resets as password_resets_repo
from app.db.repositories import tokens as tokens_repo
from app.db.repositories import two_step as two_step_repo
from app.db.repositories import users as users_repo
from app.errors import Conflict, InvalidInput, NotFound
from app.mail.smtp import SendError
from app.passwords import check_new_password, hash_password
from app.services import accounts, outgoing_email, passkeys, two_step
from app.settings import Settings
from app.web.ratelimit import LoginLimiter
from app.web.schemas import (
    ForgotPasswordIn, InviteAcceptIn, InviteCheckIn, OkOut, PasskeyOptionsOut, PasskeySignInIn, PasswordLoginIn, ResetCheckIn,
    ResetPasswordIn, SetupIn, PasswordSignInOut, TwoStepCodeIn,
)
from app.web.sso import SignIn

log = logging.getLogger("feedstash.auth")

DEV_LOGIN_SUB = "dev-login"
SESSION_USER_KEY = "uid"
SESSION_VERSION_KEY = "sv"  # see migration 11: a session started before the account's last change doesn't count
SESSION_SSO_KEY = "sso"  # which provider from Settings → Sign-in a sign-in started with (they share one callback)
SESSION_TWO_STEP_KEY = "2step"  # a password that was right, waiting for its code: {user, version, email, at}
TWO_STEP_SECONDS = 5 * 60  # how long the code form waits after the password
SESSION_PASSKEY_KEY = "passkey"  # a passkey sign-in's challenge, waiting for the browser's answer: {challenge, at}
SESSION_TRY_KEY = "sso_try"  # an admin's Try it: the provider being tried, whose result is shown, not signed in
# Errors a provider can cause while we fetch its metadata, keys or tokens.
PROVIDER_ERRORS = (OAuthError, httpx.HTTPError, ValueError, KeyError)

router = APIRouter()

# Each password check costs scrypt's 32 MB and a third of a second or so, so a flood of sign-ins could exhaust the
# machine. A few at a time; the rest wait their turn.
PASSWORD_CHECKS = asyncio.Semaphore(4)


def user_allowed(sign_in: SignIn, user: User) -> bool:
    return user.has_password or sign_in.email_allowed(user.email) or sign_in.trusts(user.signed_in_with)


def session_user(request: Request) -> User | None:
    """The signed-in user, re-checked on every request (accounts can be removed, allowlists changed)."""
    user_id = request.session.get(SESSION_USER_KEY)
    if not user_id:
        return None
    db: Database = request.app.state.db
    with db.transaction() as conn:
        user = users_repo.get(conn, user_id)
        version = users_repo.session_version(conn, user_id)
    sign_in: SignIn = request.app.state.sign_in
    if user is None or not user_allowed(sign_in, user) or request.session.get(SESSION_VERSION_KEY, 0) != version:
        request.session.clear()
        return None
    return user


def bearer_token(request: Request) -> str | None:
    """A token from `Authorization: Bearer ...`, or from `?token=` on reads (so a URL can carry one)."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    if request.method in ("GET", "HEAD"):
        return request.query_params.get("token") or None
    return None


def token_user(request: Request, token: str) -> User | None:
    """The user an API token belongs to. Remembers which token was used on `request.state.api_token`."""
    db: Database = request.app.state.db
    with db.transaction() as conn:
        match = tokens_repo.authenticate(conn, token, now=now())
        user = users_repo.get(conn, match.user_id) if match else None
    if user is None or not user_allowed(request.app.state.sign_in, user):
        return None
    request.state.api_token = match
    return user


async def start_session(request: Request, user_id: int, session_version: int | None = None) -> None:
    """Signs this browser in as the user: a fresh session, carrying the account's session number. A password sign-in
    passes the number it read with the password, so a password changed in between doesn't leave this one valid."""
    db: Database = request.app.state.db

    def current() -> int:
        with db.transaction() as conn:
            return users_repo.session_version(conn, user_id) or 0

    version = session_version if session_version is not None else await run_in_threadpool(current)
    request.session.clear()  # a fresh session on every sign-in
    request.session[SESSION_USER_KEY] = user_id
    request.session[SESSION_VERSION_KEY] = version


# ------------------------------------------------------------------ Google and OIDC


@router.get("/auth/login")
async def login(request: Request):
    """Signs straight in with DEV_LOGIN, or goes to the only sign-in method there is; otherwise the sign-in page."""
    settings: Settings = request.app.state.settings
    if settings.dev_login:
        db: Database = request.app.state.db

        def upsert() -> int:
            with db.transaction() as conn:
                return users_repo.upsert(conn, sub=DEV_LOGIN_SUB, email="dev@localhost", name="Local user", picture=None)

        await start_session(request, await run_in_threadpool(upsert))
        return RedirectResponse("/", status_code=303)
    providers = request.app.state.sign_in.providers()
    if len(providers) == 1 and not settings.password_login:
        return RedirectResponse(f"/auth/login/{providers[0].key}", status_code=303)
    return RedirectResponse("/", status_code=303)


@router.get("/auth/login/{provider}")
async def login_with(provider: str, request: Request):
    settings: Settings = request.app.state.settings
    sign_in: SignIn = request.app.state.sign_in
    # Try it (Settings → Sign-in): an admin checks a provider, even one that's turned off, without signing in with it.
    trying = request.query_params.get("try") == "1"
    if trying and not await _is_admin(request):
        return RedirectResponse("/?error=not_configured", status_code=303)
    chosen, client = sign_in.resolve(provider, trying=trying)
    if chosen is None or client is None:
        return RedirectResponse("/?error=not_configured", status_code=303)
    extra = {"prompt": "select_account"} if chosen.kind == "google" else {}
    # Come back to the address the browser is using (LAN or reverse proxy), so the session cookie carries over.
    redirect_uri = f"{settings.base_url_for(str(request.base_url))}{chosen.callback_path}"
    if not chosen.from_server_settings:
        request.session[SESSION_SSO_KEY] = chosen.key
    if trying:
        request.session[SESSION_TRY_KEY] = chosen.key
    else:
        request.session.pop(SESSION_TRY_KEY, None)
    try:
        return await client.authorize_redirect(request, redirect_uri, **extra)
    except PROVIDER_ERRORS as exc:
        log.warning("Couldn't start %s sign-in: %s", chosen.label, exc)
        return RedirectResponse("/?error=oauth", status_code=303)


@router.get("/auth/callback")
async def google_callback_before_oidc(request: Request):
    """The Google redirect URI from before other providers existed."""
    return await _finish_external_sign_in(request, "google")


@router.get("/auth/sso/callback")
async def settings_provider_callback(request: Request):
    """Where every provider added in Settings → Sign-in comes back; the session says which one this is."""
    return await _finish_external_sign_in(request, request.session.pop(SESSION_SSO_KEY, None) or "")


@router.get("/auth/{provider}/callback")
async def provider_callback(provider: str, request: Request):
    if provider.startswith("p"):  # providers from Settings only come back through /auth/sso/callback
        return RedirectResponse("/?error=not_configured", status_code=303)
    return await _finish_external_sign_in(request, provider)


def _verified(value) -> bool | None:
    """The email_verified claim as a bool, or None when the provider didn't send it. Some send it as a string."""
    if value is None:
        return None
    return value if isinstance(value, bool) else str(value).strip().lower() == "true"


async def _finish_external_sign_in(request: Request, provider: str):
    sign_in: SignIn = request.app.state.sign_in
    trying = bool(provider) and request.session.pop(SESSION_TRY_KEY, None) == provider and await _is_admin(request)
    chosen, client = sign_in.resolve(provider, trying=trying)
    if chosen is None or client is None:
        return RedirectResponse("/?error=not_configured", status_code=303)
    try:
        token = await client.authorize_access_token(request)
        info = dict(token.get("userinfo") or {})
        if not info.get("email") and client.server_metadata.get("userinfo_endpoint"):
            info = {**dict(await client.userinfo(token=token)), **info}  # some providers keep the email out of the ID token
    except PROVIDER_ERRORS as exc:
        log.warning("%s failed: %s", chosen.label, exc)
        if trying:
            return _try_result(request, chosen, failed=str(exc) or exc.__class__.__name__)
        return RedirectResponse("/?error=oauth", status_code=303)

    email = str(info.get("email") or "").strip().lower()
    verified = _verified(info.get("email_verified"))
    if trying:
        return await run_in_threadpool(_try_result, request, chosen, info=info, email=email, verified=verified)
    # Google always says whether the address is verified; other providers may leave it out, which is accepted for a
    # new account but not for joining an existing one (see find_or_add_account).
    if not info.get("sub") or not email or verified is False or (chosen.kind == "google" and not verified):
        return RedirectResponse("/?error=unverified", status_code=303)

    db: Database = request.app.state.db

    def find_or_add_account() -> int | str | None:
        with db.transaction() as conn:
            existing = users_repo.find_by_email(conn, email)
            # Joining an account that already exists needs the provider's word that the address is theirs;
            # otherwise whoever could claim that address at the provider would get the account.
            if existing and not users_repo.has_sub(conn, f"{chosen.account_prefix}:{info['sub']}") and verified is not True:
                return "unverified"
            if not (sign_in.email_allowed(email) or chosen.trust_all or (existing and existing.has_password)):
                return None
            if not existing and not users_repo.has_sub(conn, f"{chosen.account_prefix}:{info['sub']}"):
                try:
                    accounts.check_room(conn, request.app.state.settings.account_limit, now=now())
                except Conflict:
                    return "full"
            user_id = users_repo.upsert(
                conn, sub=f"{chosen.account_prefix}:{info['sub']}", email=email, name=info.get("name"),
                picture=info.get("picture"), link_by_email=True,
            )
            users_repo.set_signed_in_with(conn, user_id, chosen.key)
            return user_id

    user_id = await run_in_threadpool(find_or_add_account)
    if user_id == "full":
        log.warning("Rejected %s sign-in from %s: ACCOUNT_LIMIT reached", provider, email)
        return RedirectResponse("/?error=full", status_code=303)
    if user_id == "unverified":
        log.warning("Rejected %s sign-in to the existing account %s: the provider didn't verify the address", provider, email)
        return RedirectResponse("/?error=unverified", status_code=303)
    if user_id is None:
        log.warning("Rejected %s from %s (not on the allowed list)", chosen.label, email)
        return RedirectResponse("/?error=not_allowed", status_code=303)
    await start_session(request, user_id)
    return RedirectResponse("/", status_code=303)


async def _is_admin(request: Request) -> bool:
    user = await run_in_threadpool(session_user, request)
    return bool(user and user.is_admin)


def _try_result(
    request: Request, chosen, *, failed: str | None = None, info: dict | None = None, email: str = "",
    verified: bool | None = None,
) -> HTMLResponse:
    """What Try it found, on a page of its own (the admin stays signed in as themselves; no account is made)."""
    name = html.escape(chosen.label.removeprefix("Sign in with "))
    settings: Settings = request.app.state.settings
    callback = html.escape(f"{settings.base_url_for(str(request.base_url))}{chosen.callback_path}")
    if failed:
        title = f"{name} didn't finish the sign-in"
        lines = [
            f"What it said: <code>{html.escape(failed[:300])}</code>",
            f"Check the client ID and secret, and that the redirect URI at the provider is <code>{callback}</code>.",
        ]
    elif not (info or {}).get("sub") or not email:
        title = f"{name} answered, but without an email address"
        lines = ["FeedStash needs one to know whose account it is. Make sure the client asks for the "
                 "<code>email</code> scope and that your account there has an address."]
    else:
        title = f"{name} works"
        lines = [f"It signed in <b>{html.escape(email)}</b>."]
        refused = verified is False or (chosen.kind == "google" and not verified)
        if refused:
            lines.append("But it says that address isn't verified, so FeedStash won't accept it.")
        elif verified is None:
            lines.append("It didn't say whether the address is verified. That's fine for a new account, but it can't "
                         "join an account that already exists.")
        db: Database = request.app.state.db
        with db.transaction() as conn:
            existing = users_repo.find_by_email(conn, email)
            linked = users_repo.has_sub(conn, f"{chosen.account_prefix}:{info['sub']}")
        sign_in: SignIn = request.app.state.sign_in
        # The same checks as a real sign-in (find_or_add_account), so the page never promises more than it would do.
        if refused:
            pass
        elif existing and not linked and verified is not True:
            lines.append("That address already has an account here, and without the provider saying it's verified, "
                         "FeedStash won't let this sign-in into it.")
        elif chosen.trust_all:
            lines.append(f"{name} decides who gets in with this sign-in, so they can sign in.")
        elif sign_in.email_allowed(email):
            lines.append("That address is on the allowed list, so they can sign in.")
        elif existing and existing.has_password:
            lines.append("That address has a password account here, so they can sign in.")
        else:
            lines.append("That address isn't on the allowed list yet, so FeedStash would turn them away. Add it "
                         "under <b>Who can sign in</b>.")
        if not chosen.shown:
            lines.append("Its button is hidden right now, so nobody sees it on the sign-in page until you turn it on.")
    body = "".join(f"<p>{line}</p>" for line in lines)
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Try {name} · FeedStash</title><link rel="icon" href="/static/icon.svg"><link rel="stylesheet" href="/static/style.css"></head>
<body class="login-body"><main class="login-card try-result">
<img src="/static/icon.svg" alt="" width="56" height="56"><h1>{title}</h1>
{body}
<p class="muted">You're still signed in as yourself, and no account was made. You can close this tab.</p>
<a class="btn btn-primary btn-lg" href="/#/settings">Back to Settings</a>
</main></body></html>""")


# ------------------------------------------------------------------ passwords


def _two_step_on(db: Database, user_id: int) -> bool:
    with db.transaction() as conn:
        return two_step_repo.enabled(conn, user_id)


def _wait_for_code(request: Request, user: User, session_version: int) -> PasswordSignInOut:
    """The password was right but the account also asks for a code: nothing is signed in until /auth/two-step."""
    request.session.clear()
    request.session[SESSION_TWO_STEP_KEY] = {"user": user.id, "version": session_version, "email": user.email,
                                             "at": now()}
    return PasswordSignInOut(two_step=True)


@router.post("/auth/password", response_model=PasswordSignInOut)
async def password_sign_in(body: PasswordLoginIn, request: Request) -> PasswordSignInOut:
    settings: Settings = request.app.state.settings
    if not settings.password_login:
        raise HTTPException(status_code=404, detail="Password sign-in is turned off")
    limiter: LoginLimiter = request.app.state.login_limiter
    address = request.client.host if request.client else "unknown"
    if wait := limiter.retry_after(address, body.email):
        minutes = max(1, round(wait / 60))
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed sign-ins. Try again in {minutes} minute{'' if minutes == 1 else 's'}.",
            headers={"Retry-After": str(wait)},
        )
    # Counted before it's checked, and uncounted if it's right: a burst of guesses sent at once would otherwise
    # all pass the limit above before any of them had failed.
    limiter.record_failure(address, body.email)
    async with PASSWORD_CHECKS:
        found = await run_in_threadpool(accounts.authenticate, request.app.state.db, body.email, body.password)
    if found is None:
        raise HTTPException(status_code=401, detail="Wrong email or password")
    limiter.forgive(address, body.email)
    user, session_version = found
    if await run_in_threadpool(_two_step_on, request.app.state.db, user.id):
        return _wait_for_code(request, user, session_version)  # failures are cleared once the code is right too
    limiter.clear_account(body.email)
    await start_session(request, user.id, session_version)
    return PasswordSignInOut()


@router.post("/auth/two-step", response_model=OkOut)
async def two_step_sign_in(body: TwoStepCodeIn, request: Request) -> OkOut:
    """The second step: a code from the authenticator app, or a recovery code. Wrong codes count toward the same
    limit as wrong passwords."""
    pending = request.session.get(SESSION_TWO_STEP_KEY)
    if not isinstance(pending, dict) or now() - int(pending.get("at", 0)) > TWO_STEP_SECONDS:
        request.session.pop(SESSION_TWO_STEP_KEY, None)
        raise HTTPException(status_code=401, detail="That took too long. Sign in with your password again.")
    limiter: LoginLimiter = request.app.state.login_limiter
    address = request.client.host if request.client else "unknown"
    email = pending["email"]
    if wait := limiter.retry_after(address, email):
        minutes = max(1, round(wait / 60))
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed sign-ins. Try again in {minutes} minute{'' if minutes == 1 else 's'}.",
            headers={"Retry-After": str(wait)},
        )
    limiter.record_failure(address, email)  # counted before it's checked, as with passwords above
    right = await run_in_threadpool(
        two_step.verify, request.app.state.db, request.app.state.secrets, pending["user"], body.code, now=now())
    if not right:
        raise HTTPException(status_code=401, detail="That code isn't right, or it was already used")
    limiter.forgive(address, email)
    limiter.clear_account(email)
    await start_session(request, pending["user"], pending["version"])
    return OkOut()


@router.post("/auth/passkey/options", response_model=PasskeyOptionsOut)
def passkey_sign_in_options(request: Request) -> PasskeyOptionsOut:
    """A challenge for the browser's passkey to sign. The sign-in page asks for one as it opens, so the button can
    go straight to the passkey (Safari wants that to follow the click directly)."""
    party = passkeys.relying_party(request.app.state.settings, str(request.base_url))
    if party is None:
        raise HTTPException(status_code=404, detail=passkeys.unavailable_reason(request.app.state.settings))
    options, challenge = passkeys.authentication_options(party)
    request.app.state.passkey_challenges.issue(challenge)
    request.session[SESSION_PASSKEY_KEY] = {"challenge": challenge, "at": now()}
    return PasskeyOptionsOut(options=options)


@router.post("/auth/passkey", response_model=OkOut)
async def passkey_sign_in(body: PasskeySignInIn, request: Request) -> OkOut:
    """Signs in with a passkey. It counts as both steps: the device checked the person as well as the key. A passkey
    can't be guessed (it's a signature over a fresh challenge), so there's no limit on tries like passwords have."""
    settings: Settings = request.app.state.settings
    party = passkeys.relying_party(settings, str(request.base_url))
    pending = request.session.pop(SESSION_PASSKEY_KEY, None)  # each challenge is used once, right or wrong
    if party is None:
        raise HTTPException(status_code=404, detail=passkeys.unavailable_reason(settings))
    if not isinstance(pending, dict) or now() - int(pending.get("at", 0)) > passkeys.CEREMONY_SECONDS:
        raise HTTPException(status_code=401, detail="That took too long. Try the passkey again.")
    # The session cookie is the browser's copy, and an old copy still holds the challenge: the server's own record
    # is what makes it once only.
    if not request.app.state.passkey_challenges.use(str(pending.get("challenge"))):
        raise HTTPException(status_code=401, detail="That took too long. Try the passkey again.")
    db: Database = request.app.state.db
    try:
        user_id = await run_in_threadpool(
            passkeys.authenticate, db, party, credential=body.credential, challenge=pending["challenge"], now=now())
    except InvalidInput as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from None

    def account() -> User | None:
        with db.transaction() as conn:
            return users_repo.get(conn, user_id)

    user = await run_in_threadpool(account)
    if user is None or not user_allowed(request.app.state.sign_in, user):
        raise HTTPException(status_code=403, detail="This account can't sign in here any more")
    await start_session(request, user.id)
    return OkOut()


# Addresses on the server's own network: loopback, private LAN and Docker ranges, IPv6 unique-local and link-local,
# and 100.64.0.0/10 (Tailscale). Listed rather than ip.is_private, which also counts documentation and reserved
# ranges.
OWN_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10",
))


def from_own_network(request: Request) -> bool:
    """Whether the request comes from the server's own network (LAN, Docker, VPN), as far as FeedStash can tell.
    With FORWARDED_ALLOW_IPS=* anyone can claim any address, so then it can't tell, and says no."""
    settings: Settings = request.app.state.settings
    if "*" in [part.strip() for part in settings.forwarded_allow_ips.split(",")]:
        return False
    try:
        ip = ipaddress.ip_address((request.client.host if request.client else "").split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in network for network in OWN_NETWORKS)


def setup_needs_token(request: Request) -> bool:
    """First-run setup is open on the server's own network. From anywhere else it needs SETUP_TOKEN, so whoever
    finds a new server on the internet before its owner can't claim it. Once SETUP_TOKEN is set it is always
    required: a Docker gateway or NAT can make an outside visitor look like part of the own network."""
    if request.app.state.settings.setup_token.get_secret_value():
        return True
    return not from_own_network(request)


SETUP_BLOCKED = (
    "For safety, FeedStash can only be set up from your own network. Open it at the server's address on your "
    "network (like http://192.168.1.50:8672) rather than through your domain, or set SETUP_TOKEN in the server's "
    "settings and enter it here."
)


@router.post("/auth/setup", response_model=OkOut)
async def first_run_setup(body: SetupIn, request: Request) -> OkOut:
    """Creates the first account (an admin) and signs in. Only works while nobody exists yet."""
    settings: Settings = request.app.state.settings
    if not settings.password_login or settings.dev_login:
        raise HTTPException(status_code=404, detail="Setup isn't available")
    if setup_needs_token(request):
        expected = settings.setup_token.get_secret_value()
        if not expected:
            raise HTTPException(status_code=403, detail=SETUP_BLOCKED)
        if not secrets.compare_digest((body.setup_token or "").strip().encode(), expected.encode()):
            raise HTTPException(status_code=403, detail="That setup token isn't right")
    sign_in: SignIn = request.app.state.sign_in
    if sign_in.has_allowed_list and not sign_in.email_allowed(body.email):
        raise HTTPException(status_code=403, detail="Use an email address from ALLOWED_EMAILS or ALLOWED_DOMAINS")
    async with PASSWORD_CHECKS:
        user = await run_in_threadpool(
            lambda: accounts.setup_first_account(
                request.app.state.db, email=body.email, name=body.name, password=body.password,
                version=settings.feedstash_version,
            )
        )
    await start_session(request, user.id)
    return OkOut()


# ------------------------------------------------------------------ invite links


def _invites_open(request: Request) -> None:
    settings: Settings = request.app.state.settings
    if not settings.password_login or settings.dev_login:
        raise HTTPException(status_code=404, detail="This server doesn't take invites: password sign-in is turned off")


@router.post("/auth/invite/check")
def check_invite(body: InviteCheckIn, request: Request) -> dict:
    """Whether an invite link still works, and the address it's for (if one), so the page can say so up front. A
    link that doesn't work is an answer here, not an error: `{"usable": false, "detail": why}`."""
    _invites_open(request)
    try:
        with request.app.state.db.transaction() as conn:
            invite = invites_repo.usable(conn, body.token, now=now())
    except NotFound as exc:
        return {"usable": False, "email": None, "detail": str(exc)}
    return {"usable": True, "email": invite.email, "detail": None}


@router.post("/auth/invite", response_model=OkOut)
async def accept_invite(body: InviteAcceptIn, request: Request) -> OkOut:
    """Makes an ordinary account from an invite link and signs in. An allowed list (ALLOWED_EMAILS, ALLOWED_DOMAINS)
    still applies: an invite doesn't get around it."""
    _invites_open(request)
    settings: Settings = request.app.state.settings
    sign_in: SignIn = request.app.state.sign_in
    if sign_in.has_allowed_list and not sign_in.email_allowed(body.email):
        raise HTTPException(status_code=403, detail="This server only takes some email addresses, and that isn't one. "
                                                    "Ask whoever invited you which to use.")
    # The link first: hashing the password is slow and shares PASSWORD_CHECKS with sign-in, so a made-up link
    # mustn't get that far. (accept_invite checks it again in the transaction that uses it up.)
    with request.app.state.db.transaction() as conn:
        invites_repo.usable(conn, body.token, now=now())
    async with PASSWORD_CHECKS:
        user = await run_in_threadpool(
            lambda: accounts.accept_invite(
                request.app.state.db, body.token, email=body.email, name=body.name, password=body.password,
                now=now(), version=settings.feedstash_version, limit=settings.account_limit,
            )
        )
    await start_session(request, user.id)
    return OkOut()


# ------------------------------------------------------------------ forgot password


def password_reset_available(request: Request) -> bool:
    """"Forgot password?" works when passwords are in use and the server can send email."""
    settings: Settings = request.app.state.settings
    if not settings.password_login or settings.dev_login:
        return False
    return outgoing_email.configured(request.app.state.db, settings, request.app.state.secrets)


FORGOT_SENT = "If that address has an account here, we've sent it a link to reset the password."


@router.post("/auth/forgot")
async def forgot_password(body: ForgotPasswordIn, request: Request) -> dict:
    """Emails a reset link to the password account with this address. The answer is the same whether or not one
    exists, and comes before the email is sent, so neither the reply nor its timing tells anyone who has an account."""
    if not await run_in_threadpool(password_reset_available, request):
        raise HTTPException(status_code=404, detail="Password reset by email isn't set up on this server. "
                                                    "Ask whoever runs it to reset your password.")
    limiter: LoginLimiter = request.app.state.reset_limiter
    address = request.client.host if request.client else "unknown"
    if wait := limiter.retry_after(address, body.email):
        minutes = max(1, round(wait / 60))
        raise HTTPException(
            status_code=429, detail=f"Too many reset requests. Try again in {minutes} minute{'' if minutes == 1 else 's'}.",
            headers={"Retry-After": str(wait)},
        )
    limiter.record_failure(address, body.email)  # every request counts, found or not
    base = request.app.state.settings.base_url_for(str(request.base_url))
    task = asyncio.create_task(run_in_threadpool(_send_reset_link, request.app, body.email, base))
    request.app.state.background_tasks.add(task)
    task.add_done_callback(request.app.state.background_tasks.discard)
    return {"ok": True, "detail": FORGOT_SENT}


def _send_reset_link(app, email: str, base: str) -> None:
    db: Database = app.state.db
    with db.transaction() as conn:
        password_resets_repo.purge(conn, now=now())
        found = users_repo.credentials(conn, email)
        if found is None:
            return
        user_id = found[0]
        to = users_repo.get(conn, user_id).email
        token = password_resets_repo.create(conn, user_id, now=now())
    try:
        outgoing_email.send_reset(db, app.state.settings, app.state.secrets, to=to, link=f"{base.rstrip('/')}/reset#{token}")
    except SendError as exc:
        log.warning("Couldn't email a password-reset link: %s", exc)


@router.post("/auth/reset/check")
def check_reset(body: ResetCheckIn, request: Request) -> dict:
    """Whether a reset link still works, so the page can say so before asking for a new password."""
    try:
        with request.app.state.db.transaction() as conn:
            password_resets_repo.usable(conn, body.token, now=now())
    except NotFound as exc:
        return {"usable": False, "detail": str(exc)}
    return {"usable": True, "detail": None}


@router.post("/auth/reset", response_model=PasswordSignInOut)
async def reset_password(body: ResetPasswordIn, request: Request) -> PasswordSignInOut:
    """Sets a new password from a reset link and signs in. Every other browser signed in to the account is signed
    out (set_password ends its sessions). With two-step sign-in on, the link doesn't skip it: the code comes next."""
    check_new_password(body.password)
    # The link first: hashing the password is slow and shares PASSWORD_CHECKS with sign-in, so a made-up link
    # mustn't get that far.
    with request.app.state.db.transaction() as conn:
        reset_id = password_resets_repo.usable(conn, body.token, now=now())
    async with PASSWORD_CHECKS:
        password_hash = await run_in_threadpool(hash_password, body.password)
    with request.app.state.db.transaction() as conn:
        user_id = password_resets_repo.use(conn, reset_id, now=now())
        users_repo.set_password(conn, user_id, password_hash)
        user = users_repo.get(conn, user_id)
        version = users_repo.session_version(conn, user_id) or 0
        wants_code = two_step_repo.enabled(conn, user_id)
    request.app.state.login_limiter.clear_account(user.email)  # a fresh password starts with a clean slate
    state = request.app.state  # (deps.run_in_background would do, but deps imports this module)
    notice = asyncio.create_task(run_in_threadpool(
        outgoing_email.tell_password_changed, state.db, state.settings, state.secrets, to=user.email))
    state.background_tasks.add(notice)
    notice.add_done_callback(state.background_tasks.discard)
    if wants_code:
        return _wait_for_code(request, user, version)
    await start_session(request, user_id, version)
    return PasswordSignInOut()


@router.post("/auth/logout")
async def logout(request: Request):
    request.session.clear()
    return {"ok": True}
