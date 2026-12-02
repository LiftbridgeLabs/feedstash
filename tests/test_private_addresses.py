"""Private addresses when FETCH_PUBLIC_ONLY isn't set: one person's server reaches its own network, a shared one
doesn't unless an admin allows it (Settings → Admin → Private addresses)."""

from test_auth import PASSWORD, client_for, set_up
from test_invites import token_of


def test_a_server_stops_reaching_its_own_network_once_someone_else_is_invited(start_server, feed_server):
    server = start_server(DEV_LOGIN="false", FETCH_PUBLIC_ONLY="")
    owner = set_up(server)
    assert owner.get("/api/admin/fetching").json() == {
        "public_only": False, "fixed": False, "shared": False, "allow_private": False}
    tech = owner.post("/api/feeds", json={"url": f"{feed_server}/tech.xml"})  # the feed server is on this machine
    assert tech.status_code == 200, tech.text

    invite = owner.post("/api/invites", json={"days": 7}).json()
    assert owner.get("/api/admin/fetching").json()["shared"] is True
    refused = owner.post("/api/feeds", json={"url": f"{feed_server}/longreads.xml"})
    assert refused.status_code == 400 and "only fetches public addresses" in refused.json()["detail"]
    assert "Settings → Admin" in refused.json()["detail"]
    # The feed followed earlier stays, stops updating and says why.
    owner.post("/api/refresh", json={"scope": "all"})
    [feed] = owner.get("/api/tree").json()["feeds"]
    assert "only fetches public addresses" in feed["last_error"]

    # Canceling the invite makes it one person's server again.
    assert owner.delete(f"/api/invites/{invite['id']}").status_code == 200
    assert owner.get("/api/admin/fetching").json()["public_only"] is False
    assert owner.post("/api/feeds", json={"url": f"{feed_server}/longreads.xml"}).status_code == 200


def test_an_admin_can_allow_private_addresses_on_a_shared_server(start_server, feed_server):
    server = start_server(DEV_LOGIN="false", FETCH_PUBLIC_ONLY="")
    owner = set_up(server)
    invite = owner.post("/api/invites", json={"days": 7}).json()
    guest = client_for(server)
    guest.post("/auth/invite", json={
        "token": token_of(invite), "email": "guest@example.com", "name": "Guest", "password": PASSWORD,
    }).raise_for_status()

    assert guest.post("/api/feeds", json={"url": f"{feed_server}/tech.xml"}).status_code == 400
    assert guest.get("/api/admin/fetching").status_code == 403
    assert guest.put("/api/admin/fetching", json={"allow_private": True}).status_code == 403

    allowed = owner.put("/api/admin/fetching", json={"allow_private": True})
    assert allowed.status_code == 200 and allowed.json() == {
        "public_only": False, "fixed": False, "shared": True, "allow_private": True}
    assert guest.post("/api/feeds", json={"url": f"{feed_server}/tech.xml"}).status_code == 200

    # The choice outlives a restart, and can be taken back.
    server.stop()
    again = start_server(db_path=server.db_path, DEV_LOGIN="false", FETCH_PUBLIC_ONLY="")
    owner = client_for(again)
    owner.post("/auth/password", json={"email": "owner@example.com", "password": PASSWORD}).raise_for_status()
    assert owner.get("/api/admin/fetching").json()["allow_private"] is True
    assert owner.put("/api/admin/fetching", json={"allow_private": False}).json()["public_only"] is True
    assert owner.post("/api/feeds", json={"url": f"{feed_server}/longreads.xml"}).status_code == 400


def test_the_servers_own_setting_wins_and_the_app_says_so(start_server, feed_server):
    strict = set_up(start_server(DEV_LOGIN="false", FETCH_PUBLIC_ONLY="true"))
    assert strict.get("/api/admin/fetching").json() == {
        "public_only": True, "fixed": True, "shared": False, "allow_private": False}
    changed = strict.put("/api/admin/fetching", json={"allow_private": True})
    assert changed.status_code == 409 and "FETCH_PUBLIC_ONLY" in changed.json()["detail"]
    refused = strict.post("/api/feeds", json={"url": f"{feed_server}/tech.xml"})
    assert refused.status_code == 400 and "Settings → Admin" not in refused.json()["detail"]

    # Set to false, a shared server keeps reaching its own network, as before.
    open_server = start_server(DEV_LOGIN="false", FETCH_PUBLIC_ONLY="false")
    owner = set_up(open_server)
    owner.post("/api/invites", json={"days": 7}).raise_for_status()
    assert owner.get("/api/admin/fetching").json()["public_only"] is False
    assert owner.post("/api/feeds", json={"url": f"{feed_server}/tech.xml"}).status_code == 200


def test_a_managed_servers_host_decides(start_server):
    admin = set_up(start_server(DEV_LOGIN="false", MANAGED="true", FETCH_PUBLIC_ONLY=""))
    assert admin.get("/api/admin/fetching").status_code == 403
    assert admin.put("/api/admin/fetching", json={"allow_private": True}).status_code == 403
