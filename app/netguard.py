"""Keeps the server's own web requests (feeds, saved pages) away from link-local addresses.

169.254.0.0/16 and fe80::/10 hold cloud metadata services, which hand out credentials to whatever asks from the
machine; a feed or saved link pointed there would have FeedStash fetch them and show the reply. A couple of clouds
put theirs elsewhere (Alibaba's 100.100.100.200, AWS's IPv6 fd00:ec2::254), so those are refused too. Everything
else, your LAN included, stays reachable: people follow feeds on their own network.

`configure(public_only=True)` (the FETCH_PUBLIC_ONLY setting) is for a server whose accounts belong to people who
shouldn't reach the network it sits on: then only public addresses are fetched, and none that belong to this
machine, so a feed or saved link can't be aimed at the machine itself, its neighbors or anything else behind the
same router. A public address the machine is reached at but doesn't hold itself (a container's host, a router) can't
be told apart from any other; `refuse` (the FETCH_REFUSE setting) names those.

When FETCH_PUBLIC_ONLY isn't set, the server decides for itself (`decide`): public addresses only once it has more
than one account, unless an admin allows private ones. That answer can change while the server runs, so it's asked
for again before each fetch.

Even where private addresses are fetched, only the person using FeedStash can point it at one. An address that came
from the internet (a redirect from a public site, a link in a public site's feed, a link in an email) is fetched only
if it's public: some devices do things when an address is merely opened. Requests carry that as FROM_INTERNET, and
a request that reached a public address passes it on to its redirects.

Two checks: each request's host before it's sent (redirects included), for a clear error early; and the address
actually connected to, resolved once and checked at that moment. Without the second, a name could resolve to an
ordinary address for the first check and to the metadata service for the connection (DNS rebinding).
"""

import asyncio
import functools
import ipaddress
import logging
import socket
import threading
from collections.abc import Callable

import httpcore
import httpx

_ALSO_BLOCKED = {ipaddress.ip_address("100.100.100.200"), ipaddress.ip_address("fd00:ec2::254")}

# IPv6 ranges whose last 32 bits are an IPv4 address that a gateway or the system may connect to instead: NAT64, the
# old "IPv4-compatible" form, and IPv4-translated. On a NAT64 network every IPv4-only site is reached this way, so
# what counts is the address inside.
_IPV4_INSIDE = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "::/96", "::ffff:0:0:0/96"))


log = logging.getLogger("feedstash.netguard")

_public_only = False
_decide: Callable[[], bool] | None = None
_refused: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()


# A request extension: the address came from the internet, not from the person using FeedStash.
FROM_INTERNET = "feedstash_from_internet"


def parse_refused(text: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Addresses or networks, separated by commas or spaces. Raises ValueError naming the one that isn't either."""
    return tuple(ipaddress.ip_network(part, strict=False) for part in text.replace(",", " ").split())


def configure(*, public_only: bool, refuse: str = "", decide: Callable[[], bool] | None = None) -> None:
    """Set once at startup from the settings. With `decide`, `public_only` is only where things start: `decide`
    is asked before each fetch whether it's public addresses only right now. It reads the database, so it's
    called from a thread."""
    global _public_only, _decide, _refused
    _public_only = public_only
    _decide = decide
    _refused = parse_refused(refuse)
    _is_own.cache_clear()


_deciding = threading.Lock()


def _refresh() -> None:
    """Asks `decide` again. Blocking. One at a time, so an answer read earlier is never stored over a later one.
    If it can't answer (the database is busy or broken), public addresses only until it can: a guess the other
    way could let a shared server's accounts onto its network."""
    global _public_only
    if _decide is None:
        return
    with _deciding:
        try:
            _public_only = bool(_decide())
        except Exception:
            _public_only = True
            log.exception("Couldn't work out whether private addresses may be fetched; refusing them for now")


@functools.lru_cache(maxsize=4096)
def _is_own(address: str) -> bool:
    """Whether this machine holds `address`: only an address of its own can be bound to."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.bind((address, 0))
    except OSError:
        return False
    return True


def public_only() -> bool:
    """Blocking when the server decides for itself: call it from a thread."""
    _refresh()
    return _public_only


class BlockedAddress(httpx.ConnectError):
    """The address is one FeedStash doesn't fetch; the message is shown to users as the reason a fetch failed."""


def _parse(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


def _forms(address: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """The address and any IPv4 address inside it; each has to be one FeedStash fetches. Empty for a name."""
    ip = _parse(address)
    if ip is None:
        return []
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in network for network in _IPV4_INSIDE):
            return [ip, ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)]
        if ip.sixtofour:
            return [ip, ip.sixtofour]
    return [ip]


def _link_local(address: str) -> bool:
    return any(ip.is_link_local or ip in _ALSO_BLOCKED for ip in _forms(address))


def _blocked(address: str) -> bool:
    if _link_local(address):
        return True
    forms = _forms(address)
    if any(ip in network for ip in forms for network in _refused if network.version == ip.version):
        return True
    # A public address can still be this machine's own.
    return _public_only and (_private(address) or any(_is_own(str(ip)) for ip in forms))


def _private(address: str) -> bool:
    """is_global leaves out private, loopback, shared (100.64/10), link-local, multicast and reserved ranges, but
    not IPv6's old site-local one."""
    return any(not ip.is_global or getattr(ip, "is_site_local", False) for ip in _forms(address))


def _usable(host: str, addresses: list[str], from_internet: bool) -> list[str]:
    """The addresses this request may connect to, or BlockedAddress. A name with a private and a public address (a
    home server reached both ways) keeps the public one when the address came from the internet."""
    if any(_blocked(address) for address in addresses):
        raise _refusal(host, addresses)
    if not from_internet:
        return addresses
    public = [address for address in addresses if not _private(address)]
    if addresses and not public:
        raise BlockedAddress(f"{host} is on your home network, and FeedStash doesn't go there when a website, feed or "
                             "email sends it. If you trust that address, follow or save it yourself")
    return public


def _refusal(host: str, addresses: list[str] | None = None) -> BlockedAddress:
    """`addresses` is what the name resolved to; None when `host` is itself the address."""
    if any(_link_local(address) for address in ([host] if addresses is None else addresses)):
        if addresses is None:
            return BlockedAddress(f"FeedStash doesn't fetch link-local addresses like {host}")
        return BlockedAddress(f"FeedStash doesn't fetch link-local addresses ({host} points to one)")
    if not _public_only:  # only FETCH_REFUSE is set
        if addresses is None:
            return BlockedAddress(f"This FeedStash doesn't fetch {host}")
        return BlockedAddress(f"This FeedStash doesn't fetch the address {host} points to")
    # Only where the server decided this for itself can an admin change it in the app.
    hint = ". An admin can change that in Settings → Admin → Home network" if _decide is not None else ""
    return BlockedAddress(f"This FeedStash only fetches from the internet, and {host} is on the server's own "
                          f"network{hint}")


def checked_addresses(host: str, port: int) -> list[str]:
    """For connections that aren't HTTP (a mailbox): the addresses `host` resolves to, resolved once, or
    BlockedAddress if any is one FeedStash doesn't connect to. Blocking: call it from a thread. Connect to one of
    the addresses returned, not to the name again, or the name could point somewhere else the second time."""
    _refresh()
    if _blocked(host):
        raise _refusal(host)
    if _is_address(host):
        return [str(_parse(host))]
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if any(_blocked(address) for address in addresses):
        raise _refusal(host, addresses)
    return addresses


async def _resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, None, type=socket.SOCK_STREAM, flags=socket.AI_ADDRCONFIG
    )
    return list(dict.fromkeys(info[4][0] for info in infos))  # in order, without repeats


async def check_host(host: str, *, from_internet: bool = False) -> None:
    """Raises BlockedAddress if `host` is, or resolves to, an address FeedStash doesn't fetch."""
    if _decide is not None:
        await asyncio.to_thread(_refresh)
    if _blocked(host):
        raise _refusal(host)
    try:
        addresses = await _resolve(host)
    except OSError:
        return  # unresolvable: the request itself will fail with the usual error
    _usable(host, addresses, from_internet)


class _CheckedNetwork(httpcore.AsyncNetworkBackend):
    """Connects to the addresses a host name resolves to, checked just before connecting, instead of letting the
    connection resolve the name again. TLS still checks the certificate against the host name."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, *, from_internet: bool = False):
        self._inner = inner
        self._from_internet = from_internet

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if _blocked(host):
            raise _refusal(host)
        try:
            addresses = [str(ipaddress.ip_address(host.split("%", 1)[0]))] if _is_address(host) else await _resolve(host)
        except OSError as exc:
            raise httpcore.ConnectError(f"Couldn't find {host} ({exc.__class__.__name__})") from exc
        addresses = _usable(host, addresses, self._from_internet)
        error: Exception | None = None
        for address in addresses:  # each in turn, as the connection would have (IPv6 and IPv4)
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error or httpcore.ConnectError(f"Couldn't connect to {host}")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("FeedStash doesn't fetch over Unix sockets")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return True


class GuardedTransport(httpx.AsyncHTTPTransport):
    """An HTTP transport that checks each request's host first (redirects are separate requests, so they're checked
    too) and connects only to addresses checked at connection time. Requests whose address came from the internet
    have connections of their own: one left open to a private address must not be used again for them."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._for_internet = httpx.AsyncHTTPTransport(**kwargs)
        # httpx has no public way to give its connection pool a network backend; the pool keeps it here.
        self._pool._network_backend = _CheckedNetwork(self._pool._network_backend)
        pool = self._for_internet._pool
        pool._network_backend = _CheckedNetwork(pool._network_backend, from_internet=True)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.extensions.get(FROM_INTERNET):
            await check_host(request.url.host, from_internet=True)
            return await self._for_internet.handle_async_request(request)
        await check_host(request.url.host)
        response = await super().handle_async_request(request)
        if not _answered_from_home(response):
            request.extensions[FROM_INTERNET] = True  # httpx copies a request's extensions to its redirect
        return response

    async def __aenter__(self):
        await self._for_internet.__aenter__()
        return await super().__aenter__()

    async def __aexit__(self, *exc) -> None:
        await self._for_internet.__aexit__(*exc)
        await super().__aexit__(*exc)

    async def aclose(self) -> None:
        await self._for_internet.aclose()
        await super().aclose()


def _answered_from_home(response: httpx.Response) -> bool:
    """Whether the connection really went to a private address. Asked of the connection, not of the name again: a
    name's owner can answer each question differently."""
    stream = response.extensions.get("network_stream")
    peer = stream.get_extra_info("server_addr") if stream is not None else None
    return bool(peer) and _private(str(peer[0]))


def came_from_internet(response: httpx.Response) -> bool:
    """Whether a public address answered anywhere on the way to this response, or sent FeedStash there."""
    return bool(response.request.extensions.get(FROM_INTERNET))
