"""The two screens an operator needs: what was skipped, and who is earning.

Invisible is the failure mode. A skipped post and a quiet channel both look like
"nothing happened", and neither can be acted on until it is named.
"""

from __future__ import annotations

import pytest

from influencer_hub import config, creator_links, db, earnings

ADMIN_PASSWORD = "owner-password-16chars"


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "screens.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setattr(config, "DASHBOARD_TEAM_PASSWORD", "team-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setattr(config, "DASHBOARD_COOKIE_SECURE", False)
    monkeypatch.setattr(config, "AFFILIATE_SHORT_LINK_BASE_URL", "")
    db.init()
    import dashboard.app as dashboard_module
    monkeypatch.setattr(dashboard_module.app, "testing", False)
    monkeypatch.setattr(dashboard_module, "_dashboard_secret_key_is_persistent", lambda: True)
    with dashboard_module.app.test_client() as test_client:
        yield test_client


def signed_in(client):
    with client.session_transaction() as session:
        session["dashboard_authenticated"] = True
        session["dashboard_role"] = "admin"
        session["_csrf_token"] = "test-token"
    return {"X-CSRF-Token": "test-token"}


def test_a_skipped_post_appears_with_its_reason_and_creator(client):
    signed_in(client)
    creator = db.add_influencer("Ravi Loots", "ravi-21")
    channel = db.add_channel(creator, "telegram", "@ravi_loots", status="ready")
    db.record_post(creator, channel, "sig-1", status="failed",
                   error="skipped:category_preferences:phone")

    page = client.get("/held").get_data(as_text=True)
    assert "category_preferences" in page
    assert "Ravi Loots" in page
    assert "@ravi_loots" in page


def test_the_two_lists_are_distinct(client):
    signed_in(client)
    creator = db.add_influencer("Ravi Loots", "ravi-21")
    channel = db.add_channel(creator, "telegram", "@ravi_loots", status="ready")
    db.defer_deal("parked deal https://www.amazon.in/dp/B0D9P2M1PB",
                  source="LootZoneIndia11", reason="no_own_amazon_tag", detail="no tag")
    db.record_post(creator, channel, "sig-2", status="failed", error="skipped:rate_limit_5_per_10min")

    page = client.get("/held").get_data(as_text=True)
    assert "Held links" in page and "Skipped, not parked" in page
    assert "no_own_amazon_tag" in page
    assert "rate_limit_5_per_10min" in page


def test_the_earnings_screen_shows_a_quiet_creator_rather_than_hiding_them(client):
    signed_in(client)
    ravi = db.add_influencer("Ravi Loots", "ravi-21")
    db.add_influencer("Sita Deals", "sita-77")
    creator_links.mint(ravi, "amazon", "https://www.amazon.in/dp/B0D9P2M1PB")

    page = client.get("/earnings").get_data(as_text=True)
    assert "Ravi Loots" in page and "Sita Deals" in page
    assert "links but no clicks" in page
    assert "no links yet" in page


def test_an_earning_creator_is_labelled_and_totalled(client):
    signed_in(client)
    ravi = db.add_influencer("Ravi Loots", "ravi-21")
    code = creator_links.mint(ravi, "amazon", "https://www.amazon.in/dp/B0D9P2M1PB")
    db.record_link_click(code, ravi, 0)
    earnings.import_report(
        "Order ID,Creator,Order Value,Commission,Status\n"
        "AMZ-1,Ravi Loots,1899.00,151.92,Approved\n", "amazon")

    page = client.get("/earnings").get_data(as_text=True)
    assert "earning" in page
    assert "151.92" in page       # approved, and payable with no fee set


def test_both_screens_need_the_admin_sign_in(client):
    for path in ("/held", "/earnings"):
        answer = client.get(path)
        assert answer.status_code == 302
        assert "/login" in answer.headers["Location"]
