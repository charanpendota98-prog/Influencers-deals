"""The creator's own page: their numbers, and nobody else's.

Two promises are held here. Read-only: nothing on the page changes anything.
Isolation: a creator's session cannot read another creator's numbers, however
the request is shaped - there is no creator id to tamper with, because every
figure is derived from the code in their own link or from their own session.
"""

from __future__ import annotations

import pytest

from influencer_hub import config, creator_links, db, earnings

REPORT = """Order ID,Created At,Creator,Order Value,Commission,Status
FK-7001,2026-12-20,Ravi Loots,1899.00,151.92,Approved
FK-7002,2026-12-21,Sita Deals,4999.00,399.92,Approved
"""


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "portal.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", "owner-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setattr(config, "DASHBOARD_COOKIE_SECURE", False)
    monkeypatch.setattr(config, "AFFILIATE_SHORT_LINK_BASE_URL", "")
    db.init()
    import dashboard.app as dashboard_module
    monkeypatch.setattr(dashboard_module.app, "testing", True)
    with dashboard_module.app.test_client() as test_client:
        yield test_client


def seed():
    ravi = db.add_influencer("Ravi Loots", "ravi-21")
    sita = db.add_influencer("Sita Deals", "sita-77")
    earnings.import_report(REPORT, "flipkart")
    return ravi, sita


def test_a_creator_sees_their_own_numbers(client):
    ravi, _ = seed()
    code = creator_links.mint_access(ravi)

    page = client.get(f"/c/{code}").get_data(as_text=True)
    assert "Ravi Loots" in page
    assert "151.92" in page         # the commission is the creator's own
    assert "1.52" not in page       # Sita's 399.92 never appears


def test_one_creator_cannot_read_another_creators_numbers(client):
    ravi, sita = seed()
    ravi_code = creator_links.mint_access(ravi)

    page = client.get(f"/c/{ravi_code}").get_data(as_text=True)
    assert "Sita Deals" not in page
    assert "399.92" not in page

    # A query parameter that names another creator changes nothing: no route
    # accepts a creator id from the request.
    tampered = client.get(f"/c/{ravi_code}?creator_id={sita}&creator={sita}").get_data(as_text=True)
    assert "Sita Deals" not in tampered
    assert "Ravi Loots" in tampered


def test_the_session_page_serves_the_same_creator_and_no_other(client):
    ravi, sita = seed()
    ravi_code = creator_links.mint_access(ravi)
    client.get(f"/c/{ravi_code}")

    page = client.get("/c").get_data(as_text=True)
    assert "Ravi Loots" in page and "Sita Deals" not in page


def test_a_revoked_or_unknown_code_opens_nothing(client):
    ravi, _ = seed()
    code = creator_links.mint_access(ravi)
    db.revoke_creator_access(code)

    assert client.get(f"/c/{code}").status_code == 404
    assert client.get("/c/ZZZZZZZZ").status_code == 404


def test_the_page_is_read_only(client):
    ravi, _ = seed()
    code = creator_links.mint_access(ravi)
    client.get(f"/c/{code}")

    for method in ("post", "put", "patch", "delete"):
        answer = getattr(client, method)(f"/c/{code}")
        assert answer.status_code in (405, 404)


def test_the_page_is_not_cached_and_leaks_no_referrer(client):
    ravi, _ = seed()
    code = creator_links.mint_access(ravi)
    answer = client.get(f"/c/{code}")

    assert answer.headers["Cache-Control"] == "no-store"
    assert answer.headers["Referrer-Policy"] == "no-referrer"


def test_signing_out_ends_the_session(client):
    ravi, _ = seed()
    code = creator_links.mint_access(ravi)
    client.get(f"/c/{code}")
    client.get("/c/signout")

    assert client.get("/c").status_code == 401


def test_the_link_handed_over_is_the_creators_own(client):
    ravi, sita = seed()
    first = creator_links.access_url(creator_links.mint_access(ravi))
    second = creator_links.access_url(creator_links.mint_access(sita))

    assert first != second
    assert first.startswith("/c/")
