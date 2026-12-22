"""A website, feed or email can't lead FeedStash to a private address; the person using it still can.

A pretend network: names resolve as each test says, and each address answers with a canned reply, so the real
transport, redirects included, runs without leaving the machine."""

import asyncio
import json
import socket
import sqlite3

import httpcore
import pytest

from app import netguard
from app.clock import now
from app.db.models import ItemLink
from app.db.repositories import account_transfer, articles, feeds, items, pages
from app.feeds import ingest
from app.feeds.fetcher import Fetcher, FetchError, create_client
from app.feeds.parser import parse_feed
from app.feeds.to_stash import stash_article
from app.pages.fetch import PageBlocked, fetch_page

PUBLIC, HOME = "93.184.216.34", "192.168.1.50"
RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title><link>http://x.example/</link>
<item><title>One</title><link>http://192.168.1.50/relay/0?turn=on</link><guid>1</guid></item></channel></rss>"""
PAGE = b"<html><head><title>Hello</title></head><body><article><p>Some words to read here.</p></article></body></html>"


class Stream(httpcore.AsyncNetworkStream):
    def __init__(self, network, address):
        self.network, self.address, self.sent, self.reply = network, address, b"", None
        network.connected.append(address)

    async def read(self, max_bytes, timeout=None):
        if self.reply is None:
            path = self.sent.split(b" ")[1].decode()
            self.network.opened.append((self.address, path))
            self.reply = self.network.replies[(self.address, path)]
        chunk, self.reply = self.reply[:max_bytes], self.reply[max_bytes:]
        return chunk

    async def write(self, buffer, timeout=None):
        if self.reply == b"":  # answered before: the next request on a connection kept open
            self.sent, self.reply = b"", None
        self.sent += buffer

    async def aclose(self):
        pass

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        raise httpcore.ConnectError("no https here")

    def get_extra_info(self, info):
        return (self.address, 80) if info == "server_addr" else None


class Network(httpcore.AsyncNetworkBackend):
    def __init__(self):
        self.names, self.replies, self.opened, self.connected = {}, {}, [], []
        self.connection = "close"

    def serve(self, address, path, body=b"", *, status="200 OK", headers=""):
        self.replies[(address, path)] = (
            f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\nConnection: {self.connection}\r\n{headers}\r\n".encode() + body)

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
            for transport in (client._transport, client._transport._for_internet):
                transport._pool._network_backend._inner = network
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
    assert result.from_internet is False and result.feed.entries


def test_a_home_server_reached_both_ways_can_redirect_to_itself(network):
    # A public (IPv6, say) and a private address for one name: the redirect stays on the public one.
    network.names["nas.example"] = [PUBLIC, HOME]
    network.redirect(PUBLIC, "/feed", "http://nas.example/feed.xml")
    network.serve(PUBLIC, "/feed.xml", RSS)
    result = with_client(network, lambda client: Fetcher(client).fetch("http://nas.example/feed"))
    assert result.from_internet is True and network.home_opened == []


def test_a_page_you_ask_for_can_be_at_home_and_one_from_the_internet_cant(network):
    network.serve(HOME, "/notes", PAGE)
    page = with_client(network, lambda client: fetch_page(client, "http://192.168.1.50/notes"))
    assert page.title == "Hello"
    with pytest.raises(PageBlocked, match="on your home network"):
        with_client(network, lambda client: fetch_page(client, "http://192.168.1.50/notes", from_internet=True))
    assert network.home_opened == ["/notes"]


def test_a_connection_left_open_to_a_home_address_isnt_used_for_the_internets_requests(network):
    network.connection = "keep-alive"
    network.names["nas.example"] = lambda: [HOME, PUBLIC]
    network.serve(HOME, "/notes", PAGE)
    network.serve(PUBLIC, "/relay", PAGE)
    network.redirect(PUBLIC, "/feed", "http://nas.example/relay")

    async def use(client):
        await fetch_page(client, "http://nas.example/notes")
        await fetch_page(client, "http://nas.example/notes")
        await fetch_page(client, "http://site.example/feed")

    with_client(network, use)
    assert network.home_opened == ["/notes", "/notes"]
    assert network.connected == [HOME, PUBLIC, PUBLIC]  # the person's own two shared one connection


# ------------------------------------------------------------------ who brought the address


def article_from(conn, user_id, url, *, from_internet):
    feed_id = feeds.create(conn, user_id, url=url, title=url)
    feeds.set_full_text(conn, user_id, feed_id, True)
    ingest.save_entries(conn, feed_id, parse_feed(RSS, url, "application/rss+xml"), first_fetch=True,
                        retention_days=0, now=now(), from_internet=from_internet)
    return conn.execute("SELECT id FROM articles WHERE feed_id = ?", (feed_id,)).fetchone()[0]


def page_job(conn, item):
    [job] = [job for job in pages.claim(conn, now=now() + 60, limit=5) if job.item_id == item.id]
    return job


@pytest.mark.parametrize("from_internet, expected", [
    (True, True), (False, False),
    (None, False),  # from before this was kept: fetched as it always was
])
def test_an_articles_page_and_its_copy_in_the_stash_count_as_its_feed(conn, user_id, from_internet, expected):
    article_id = article_from(conn, user_id, "http://a.example/feed", from_internet=from_internet)
    assert articles.full_text_job(conn, user_id, article_id).from_internet is expected
    [job] = articles.claim_full_text(conn, now=now(), limit=10)
    assert job.from_internet is expected
    item, _ = stash_article(conn, user_id, articles.get(conn, user_id, article_id), now=now())
    assert page_job(conn, item).from_internet is expected


def test_an_articles_origin_outlives_its_feed_moving_home(conn, user_id):
    article_id = article_from(conn, user_id, "http://site.example/feed", from_internet=True)
    feed_id = articles.get(conn, user_id, article_id).feed_id
    ingest.save_entries(conn, feed_id, parse_feed(RSS, "http://192.168.1.50/feed", "application/rss+xml"),
                        first_fetch=True, retention_days=0, now=now(), from_internet=False)
    assert articles.full_text_job(conn, user_id, article_id).from_internet is True


def save(conn, user_id, *, from_internet, links=()):
    return items.create(conn, user_id, type="link", title=None, content=None, url="http://site.example/x",
                        source="web", tags=[], now=now(), links=links, from_internet=from_internet)


def test_an_address_the_person_types_is_theirs_and_one_that_came_along_isnt(conn, user_id):
    second = ItemLink(url="http://192.168.1.50/relay")
    item = save(conn, user_id, from_internet=True, links=[ItemLink(url="http://site.example/x"), second])
    items.update(conn, user_id, item.id, now=now(), links=[second])  # the first removed: the second moves up
    assert page_job(conn, item).from_internet is True
    items.update(conn, user_id, item.id, now=now(), url="http://192.168.1.50/mine")
    assert page_job(conn, item).from_internet is False


def test_a_link_keeps_its_origin_while_the_persons_own_comes_and_goes(conn, user_id):
    second = ItemLink(url="http://192.168.1.50/relay")
    item = save(conn, user_id, from_internet=True, links=[ItemLink(url="http://site.example/x"), second])
    items.update(conn, user_id, item.id, now=now(), url="http://192.168.1.50/mine")  # typed over the first
    assert page_job(conn, item).from_internet is False
    items.update(conn, user_id, item.id, now=now(), links=[second])  # and taken out again: the email's moves up
    assert page_job(conn, item).from_internet is True


@pytest.mark.parametrize("from_internet", [True, False])
def test_moving_an_account_to_another_server_keeps_where_links_came_from(conn, user_id, from_internet):
    article_from(conn, user_id, "http://site.example/feed", from_internet=from_internet)
    save(conn, user_id, from_internet=from_internet, links=[ItemLink(url="http://192.168.1.50/relay")])
    moved = json.loads(json.dumps(account_transfer.export(conn, user_id)))
    for table in ("items", "feeds"):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    account_transfer.import_into(conn, user_id, moved, now=now(), image_for=lambda name: None)
    for table in ("articles", "item_links"):
        assert {row[0] for row in conn.execute(f"SELECT from_internet FROM {table}")} == {int(from_internet)}


def test_a_link_from_an_email_counts_as_the_internets(server, api):
    for source in ("email", "web"):
        api.post("/api/items", json={"type": "link", "url": f"http://site.example/{source}", "source": source}
                 ).raise_for_status()
    rows = dict(sqlite3.connect(server.db_path).execute(
        "SELECT i.source, l.from_internet FROM items i JOIN item_links l ON l.item_id = i.id"))
    assert rows == {"email": 1, "web": 0}
