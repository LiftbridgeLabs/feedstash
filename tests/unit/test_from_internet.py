"""A website, feed or email can't lead FeedStash to a private address; the person using it still can.

A pretend network: names resolve as each test says, and each address answers with a canned reply, so the real
transport, redirects included, runs without leaving the machine."""

import asyncio
import socket

import httpcore
import pytest

from app import netguard
from app.clock import now
from app.db.repositories import articles, feeds, items, pages
from app.feeds import ingest
from app.feeds.fetcher import Fetcher, FetchError, create_client
from app.pages.fetch import PageBlocked, fetch_page

PUBLIC, HOME = "93.184.216.34", "192.168.1.50"
RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title><link>http://x.example/</link>
<item><title>One</title><link>http://192.168.1.50/relay/0?turn=on</link><guid>1</guid></item></channel></rss>"""
PAGE = b"<html><head><title>Hello</title></head><body><article><p>Some words to read here.</p></article></body></html>"


class Stream(httpcore.AsyncNetworkStream):
    def __init__(self, network, address):
        self.network, self.address, self.sent, self.reply = network, address, b"", None

    async def read(self, max_bytes, timeout=None):
        if self.reply is None:
            path = self.sent.split(b" ")[1].decode()
            self.network.opened.append((self.address, path))
            self.reply = self.network.replies[(self.address, path)]
        chunk, self.reply = self.reply[:max_bytes], self.reply[max_bytes:]
        return chunk

    async def write(self, buffer, timeout=None):
        self.sent += buffer

    async def aclose(self):
        pass

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        raise httpcore.ConnectError("no https here")

    def get_extra_info(self, info):
        return (self.address, 80) if info == "server_addr" else None


class Network(httpcore.AsyncNetworkBackend):
    def __init__(self):
        self.names, self.replies, self.opened = {}, {}, []

    def serve(self, address, path, body=b"", *, status="200 OK", headers=""):
        self.replies[(address, path)] = (
            f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n{headers}\r\n".encode() + body)

    def redirect(self, address, path, to):
        self.serve(address, path, status="302 Found", headers=f"Location: {to}\r\n")

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return Stream(self, host)

    async def sleep(self, seconds):
        pass

    @property
    def home_opened(self):
        return [path for address, path in self.opened if address == HOME]


@pytest.fixture
def network(monkeypatch):
    net = Network()

    async def getaddrinfo(self, host, port, **kwargs):
        answer = net.names.get(host, [host])
        if callable(answer):
            answer = answer()
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 0)) for address in answer]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    netguard.configure(public_only=False)
    net.names["site.example"] = [PUBLIC]
    return net


def with_client(network, use):
    async def go():
        async with create_client() as client:
            client._transport._pool._network_backend._inner = network
            return await use(client)
    return asyncio.run(go())


def test_a_public_site_cant_redirect_to_the_home_network(network):
    network.redirect(PUBLIC, "/feed", "http://192.168.1.50/relay/0?turn=on")
    with pytest.raises(FetchError, match="on your home network"):
        with_client(network, lambda client: Fetcher(client).fetch("http://site.example/feed"))
    assert network.home_opened == []


def test_nor_by_way_of_another_public_site_or_a_name_of_its_own(network):
    network.names["lan.site.example"] = [HOME]
    network.redirect(PUBLIC, "/feed", "http://site.example/next")
    network.redirect(PUBLIC, "/next", "http://lan.site.example/relay")
    with pytest.raises(FetchError, match="on your home network"):
        with_client(network, lambda client: Fetcher(client).fetch("http://site.example/feed"))
    assert network.home_opened == []


def test_nor_by_answering_name_lookups_with_both_kinds_of_address(network):
    network.names["site.example"] = [PUBLIC, HOME]
    network.redirect(PUBLIC, "/feed", "http://192.168.1.50/relay")
    with pytest.raises(FetchError, match="on your home network"):
        with_client(network, lambda client: Fetcher(client).fetch("http://site.example/feed"))
    assert network.home_opened == []


def test_nor_by_changing_its_answer_between_the_check_and_the_connection(network):
    answers = iter([[PUBLIC], [PUBLIC], [PUBLIC], [HOME]])  # two lookups a request: checked, then connected
    network.names["site.example"] = lambda: next(answers)
    network.redirect(PUBLIC, "/feed", "http://site.example/relay")
    with pytest.raises(FetchError, match="on your home network"):
        with_client(network, lambda client: Fetcher(client).fetch("http://site.example/feed"))
    assert network.home_opened == []


def test_a_public_page_cant_offer_a_feed_on_the_home_network(network):
    page = b'<html><head><link rel="alternate" type="application/rss+xml" href="http://192.168.1.50/x"></head></html>'
    network.serve(PUBLIC, "/", page)
    for path in ("feed", "rss", "feed.xml", "rss.xml", "atom.xml", "index.xml"):
        network.serve(PUBLIC, f"/{path}", status="404 Not Found")
    with pytest.raises(FetchError, match="Couldn't find"):
        with_client(network, lambda client: Fetcher(client).discover("http://site.example/"))
    assert network.home_opened == []


def test_your_own_home_feeds_still_work_redirects_and_all(network):
    network.names["reader.home.example"] = [HOME]
    network.redirect(HOME, "/feed", "http://192.168.1.50/feed.xml")
    network.serve(HOME, "/feed.xml", RSS)
    result = with_client(network, lambda client: Fetcher(client).fetch("http://reader.home.example/feed"))
    assert result.home is True and result.feed.entries


def test_a_home_server_reached_both_ways_can_redirect_to_itself(network):
    # A public (IPv6, say) and a private address for one name: the redirect stays on the public one.
    network.names["nas.example"] = [PUBLIC, HOME]
    network.redirect(PUBLIC, "/feed", "http://nas.example/feed.xml")
    network.serve(PUBLIC, "/feed.xml", RSS)
    result = with_client(network, lambda client: Fetcher(client).fetch("http://nas.example/feed"))
    assert result.home is False and network.home_opened == []


def test_a_page_you_ask_for_can_be_at_home_and_one_from_the_internet_cant(network):
    network.serve(HOME, "/notes", PAGE)
    page = with_client(network, lambda client: fetch_page(client, "http://192.168.1.50/notes"))
    assert page.title == "Hello"
    with pytest.raises(PageBlocked, match="on your home network"):
        with_client(network, lambda client: fetch_page(client, "http://192.168.1.50/notes", from_internet=True))
    assert network.home_opened == ["/notes"]


# ------------------------------------------------------------------ who brought the address


def feed_at(conn, user_id, url, *, home):
    feed_id = feeds.create(conn, user_id, url=url, title=url)
    feeds.set_home(conn, feed_id, home)
    feeds.set_full_text(conn, user_id, feed_id, True)
    return feed_id


def test_an_articles_page_counts_as_its_feeds(conn, user_id):
    from app.feeds.parser import parse_feed

    for url, home in (("http://site.example/feed", False), ("http://192.168.1.50/feed", True)):
        feed_id = feed_at(conn, user_id, url, home=home)
        ingest.save_entries(conn, feed_id, parse_feed(RSS, url, "application/rss+xml"), first_fetch=True,
                            retention_days=0, now=now())
        [article_id] = [row[0] for row in conn.execute("SELECT id FROM articles WHERE feed_id = ?", (feed_id,))]
        assert articles.full_text_job(conn, user_id, article_id).from_internet is not home
        [job] = [job for job in articles.claim_full_text(conn, now=now(), limit=10) if job.article_id == article_id]
        assert job.from_internet is not home


@pytest.mark.parametrize("source, home, from_internet", [
    ("web", None, False), ("email", None, True), ("feed", False, True), ("feed", True, False), ("feed", None, True),
])
def test_a_stash_link_counts_as_whoever_brought_it(conn, user_id, source, home, from_internet):
    feed_id = None if home is None else feed_at(conn, user_id, "http://a.example/feed", home=home)
    item = items.create(conn, user_id, type="link", title=None, content=None, url="http://192.168.1.50/x",
                        source=source, tags=[], now=now(), feed_id=feed_id)
    conn.execute("INSERT OR IGNORE INTO item_pages (item_id, url, status, not_before) VALUES (?, ?, 'pending', 0)",
                 (item.id, item.url))
    [job] = pages.claim(conn, now=now() + 60, limit=5)
    assert job.from_internet is from_internet
