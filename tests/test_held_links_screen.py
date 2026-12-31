"""The held-links screen: the answer to "why did nothing go out".

A refused link is invisible work. The channel is quiet, nobody knows why, and
"the guard held it" is not something an operator can act on. So the page names
the reason, shows the provider's own words, and offers one retry.
"""

from __future__ import annotations

import pytest

from influencer_hub import config, db

ADMIN_PASSWORD = "owner-password-16chars"


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "held.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setattr(config, "DASHBOARD_TEAM_PASSWORD", "team-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setattr(config, "DASHBOARD_COOKIE_SECURE", False)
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


def park(detail="Unverified other link (host=go.example.in): https://go.example.in/g/abc; "
                "The post contains no verified affiliate link for this account"):
    return db.defer_deal(
        "NIRLON Shirt at ₹399 https://www.amazon.in/dp/B0D9P2M1PB",
        source="LootZoneIndia11", reason="strict_commission_unverified",
        detail=detail, delay_seconds=600,
    )


def test_the_page_needs_the_admin_sign_in(client):
    park()
    answer = client.get("/held")
    assert answer.status_code == 302
    assert "/login" in answer.headers["Location"]


def test_the_page_names_the_reason_and_the_providers_own_words(client):
    signed_in(client)
    park()
    page = client.get("/held").get_data(as_text=True)

    assert "strict_commission_unverified" in page
    assert "Unverified other link (host=go.example.in)" in page
    assert "LootZoneIndia11" in page
    assert "NIRLON Shirt" in page
    assert "Retry this deal" in page


def test_retry_makes_the_deal_due_now_with_a_fresh_budget(client):
    headers = signed_in(client)
    deal_hash = park()
    with db._connect() as conn:
        conn.execute("UPDATE deferred_deals SET attempts=4 WHERE deal_hash=?", (deal_hash,))
        conn.commit()

    answer = client.post("/held/retry", data={"deal_hash": deal_hash}, headers=headers)
    assert answer.status_code == 302

    with db._connect() as conn:
        row = conn.execute(
            "SELECT attempts, not_before FROM deferred_deals WHERE deal_hash=?", (deal_hash,)
        ).fetchone()
    assert row["attempts"] == 0
    assert row["not_before"] == 0


def test_an_empty_queue_says_so_rather_than_looking_broken(client):
    signed_in(client)
    page = client.get("/held").get_data(as_text=True)
    assert "Nothing is held" in page


def test_a_deal_parked_before_the_detail_column_still_renders(client):
    signed_in(client)
    deal_hash = db.defer_deal("Old deal https://www.flipkart.com/p/itm1", source="src",
                              reason="no_own_amazon_tag", delay_seconds=0)
    with db._connect() as conn:
        conn.execute("UPDATE deferred_deals SET detail='' WHERE deal_hash=?", (deal_hash,))
        conn.commit()
    page = client.get("/held").get_data(as_text=True)
    assert "no_own_amazon_tag" in page
    assert "Old deal" in page
