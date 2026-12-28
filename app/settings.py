"""Typed, validated configuration read from environment variables (see .env.example).

Constructing Settings has no side effects; `resolve_secret_key` is the only function that touches disk.
"""

import contextlib
import logging
import os
import secrets
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

log = logging.getLogger("feedstash.settings")

# Comma-separated in the environment ("a@x.com, b@y.com"), a list in Python.
CommaSeparated = Annotated[list[str], NoDecode]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(frozen=True, extra="ignore", env_ignore_empty=True)

    # The addresses the app is reached at, comma separated, e.g. "https://feedstash.example.com,http://192.168.1.50:8672".
    # Google/OIDC sign-in comes back to whichever one the browser used; the first is the main address.
    base_urls: CommaSeparated = Field(default_factory=lambda: ["http://localhost:8672"], validation_alias="BASE_URL")
    database_path: Path = Path("data/feedstash.db")
    host: str = "127.0.0.1"
    port: int = Field(default=8672, ge=1, le=65535)
    # Proxies whose X-Forwarded-For/-Proto headers are trusted: addresses or ranges, comma-separated. The Docker
    # image trusts private networks (where a reverse proxy normally sits). "*" trusts anyone, which lets any client
    # claim any address, so it also turns off setup from your own network (see SETUP_TOKEN).
    forwarded_allow_ips: str = "127.0.0.1"

    # Accounts with a FeedStash password. The first one is created on the setup page and is an admin.
    password_login: bool = True
    # The setup page only works from the server's own network. Set this to also allow it from anywhere else, by
    # entering the token on the setup page (a server on a VPS, set up from home).
    setup_token: SecretStr = SecretStr("")

    # Google and any other OpenID Connect provider (Authentik, Authelia, Keycloak, Pocket ID...).
    # Their users need an email in ALLOWED_EMAILS or ALLOWED_DOMAINS, or an existing password account.
    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: SecretStr = SecretStr("")
    oidc_name: str = "single sign-on"
    oidc_scopes: str = "openid email profile"
    allowed_emails: CommaSeparated = Field(default_factory=list)
    allowed_domains: CommaSeparated = Field(default_factory=list)
    # Skips sign-in and signs everyone in as one local user. Never enable on a reachable server.
    dev_login: bool = False

    # Signs session cookies. When unset, a key is generated once and stored next to the database.
    secret_key: SecretStr | None = None
    # Forces session cookies to be Secure (or not). By default they are Secure when served over https.
    cookie_secure: bool | None = None
    session_days: int = Field(default=30, ge=1, le=400)

    refresh_interval_minutes: int = Field(default=15, ge=5, le=24 * 60)
    retention_days: int = Field(default=90, ge=1)
    keep_per_feed: int = Field(default=50, ge=1)
    # Run the background refresher in this process. Keep it on in exactly one process.
    scheduler_enabled: bool = True
    # Fetch the web page behind each saved link: its preview, a readable copy, and its text for search.
    page_capture: bool = True
    # How often a connected mailbox is checked for mail to save (Settings -> Email).
    mail_poll_minutes: int = Field(default=5, ge=1, le=24 * 60)
    # Sending email (password-reset links, invites), through any SMTP service. Settings → Admin → Email can set these
    # instead; what's saved there wins.
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""
    smtp_from_name: str = "FeedStash"
    # Set by the Docker image from the release tag; shown in the sidebar and /api/health.
    feedstash_version: str = "dev"
    # Ask GitHub (at most once a day, while an admin has the app open) whether a newer release is out.
    update_check: bool = True
    # For a server run on someone else's behalf (a host, or whoever runs it for a family): hides the settings the host
    # looks after (sending email, sign-in providers, the update notice) and refuses changes to them. Logs stay with
    # the server's admins.
    managed: bool = False
    # How many accounts the server takes (counting invites not yet used); 0 for no limit.
    account_limit: int = Field(default=0, ge=0)
    # How much the database and uploaded pictures may take, in GB; new saves, pictures and imports stop at the limit
    # (feeds keep updating: their cleanup keeps them in bounds). 0 for no limit.
    storage_limit_gb: float = Field(default=0, ge=0)
    # How many emails (reset links, invites, tests) the server sends in a day (UTC); past it, sending waits until
    # tomorrow. For a host whose servers share one sending account. 0 for no limit.
    email_daily_limit: int = Field(default=0, ge=0)
    # Feeds, saved pages and mailboxes only at public addresses: nothing on the server's own network, the machine
    # itself included. Not set, the server decides for itself: private addresses are fetched while it has one
    # account (people follow feeds on their own network) and refused once it has a second account or an invite
    # waiting, unless an admin allows them in Settings → Admin. true or false settles it either way.
    fetch_public_only: bool | None = None
    # More addresses or networks never to fetch, comma-separated: public ones the server is reached at but doesn't
    # hold itself (the host of its container, a router), which FETCH_PUBLIC_ONLY can't recognize.
    fetch_refuse: str = ""
    # Which requests get a line in the log: all, changes (saves, edits and failures; the default), errors or none.
    # Health checks and page loads add up to thousands of lines a day, so only "all" logs them.
    log_requests: Literal["all", "changes", "errors", "none"] = "changes"

    @field_validator("fetch_public_only", mode="before")
    @classmethod
    def _empty_means_not_set(cls, value: object) -> object:
        # Docker templates pass a variable that was left blank as an empty string.
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("fetch_refuse")
    @classmethod
    def _refused_addresses_make_sense(cls, value: str) -> str:
        from app.netguard import parse_refused

        try:
            parse_refused(value)
        except ValueError as exc:
            raise ValueError(f"FETCH_REFUSE takes addresses or networks separated by commas ({exc})") from exc
        return value

    @field_validator("base_urls", mode="before")
    @classmethod
    def _split_base_urls(cls, value: object) -> list[str]:
        items = value.split(",") if isinstance(value, str) else list(value or [])
        urls: list[str] = []
        for item in items:
            url = str(item).strip().rstrip("/")
            if not url:
                continue
            if not url.startswith(("http://", "https://")):
                raise ValueError(f"{url!r} must start with http:// or https://")
            if url not in urls:
                urls.append(url)
        if not urls:
            raise ValueError("needs at least one address")
        return urls

    @field_validator("oidc_issuer")
    @classmethod
    def _check_issuer(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return value

    @field_validator("allowed_emails", "allowed_domains", mode="before")
    @classmethod
    def _split_list(cls, value: object) -> list[str]:
        items = value.split(",") if isinstance(value, str) else list(value or [])
        return [str(item).strip().lower() for item in items if str(item).strip()]

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret.get_secret_value())

    @property
    def oidc_configured(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret.get_secret_value())

    @property
    def oidc_discovery_url(self) -> str:
        """OIDC_ISSUER may be the issuer itself or the full URL of its discovery document."""
        suffix = "/.well-known/openid-configuration"
        return self.oidc_issuer if self.oidc_issuer.endswith(suffix) else self.oidc_issuer + suffix

    @property
    def base_url(self) -> str:
        """The main address: the first one in BASE_URL."""
        return self.base_urls[0]

    def base_url_for(self, origin: str) -> str:
        """The configured address a request came in on (compared as scheme://host:port), or the main address."""
        wanted = origin_of(origin)
        return next((url for url in self.base_urls if origin_of(url) == wanted), self.base_url)

    @property
    def secure_cookies(self) -> bool | None:
        """Whether session cookies are Secure: as COOKIE_SECURE says, else True when every address is https and False
        when every address is http. None when the addresses mix both: then each response decides by its scheme."""
        if self.cookie_secure is not None:
            return self.cookie_secure
        schemes = {url.split("://", 1)[0] for url in self.base_urls}
        return None if len(schemes) > 1 else schemes == {"https"}

    @property
    def uploads_dir(self) -> Path:
        """Uploaded images live next to the database, so backing up the data directory covers both."""
        return self.database_path.parent / "uploads"


def origin_of(url: str) -> str:
    """scheme://host[:port] in lowercase and without a default port, so equivalent spellings compare equal."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host:  # IPv6
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    default_port = {"http": 80, "https": 443}.get(scheme)
    return f"{scheme}://{host}" + (f":{port}" if port and port != default_port else "")


def resolve_secret_key(settings: Settings) -> str:
    """SECRET_KEY if set; otherwise a key generated on first run and kept in the data directory."""
    if settings.secret_key and settings.secret_key.get_secret_value():
        return settings.secret_key.get_secret_value()
    path = settings.database_path.resolve().parent / "secret.key"
    if path.exists():
        # Keys written by earlier releases were readable by everyone; this one signs sessions and encrypts the
        # mailbox password, so only the server's own user may read it.
        with contextlib.suppress(OSError):
            path.chmod(0o600)
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(48)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(key)
    log.warning("SECRET_KEY not set; generated one at %s", path)
    return key
