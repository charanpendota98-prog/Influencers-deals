"""The click contract: their link opens their destination, at every click.

Written before the code, because this property is what the business rests on.
A click on a creator's link must open that creator's tagged destination - never
another creator's, never the untagged original, never a different merchant.
The tag is read at click time, so a tag changed today still resolves correctly
on a link posted months ago.
"""

from __future__ import annotations

import pytest

from influencer_hub import config, db


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "links.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", "owner-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setattr(config, "DASHBOARD_COOKIE_SECURE", False)
    db.init()
    import dashboard.app as dashboard_module
    monkeypatch.setattr(dashboard_module.app, "testing", True)
    with dashboard_module.app.test_client() as test_client:
        yield test_client


ASIN = "B0D9P2M1PB"
PRODUCT = f"https://www.amazon.in/dp/{ASIN}"


def two_creators():
    first = db.add_influencer("Ravi Loots", "ravi-21")
    second = db.add_influencer("Sita Deals", "sita-77")
    return first, second


def test_two_creators_get_two_links_from_one_deal(client):
    from influencer_hub import creator_links

    first, second = two_creators()
    code_a = creator_links.mint(first, "amazon", PRODUCT, channel_id=0)
    code_b = creator_links.mint(second, "amazon", PRODUCT, channel_id=0)

    assert code_a != code_b
    assert creator_links.CODE_RE.fullmatch(code_a)
    assert creator_links.CODE_RE.fullmatch(code_b)


def test_a_click_opens_that_creators_tagged_destination(client):
    from influencer_hub import creator_links

    first, second = two_creators()
    code_a = creator_links.mint(first, "amazon", PRODUCT)
    code_b = creator_links.mint(second, "amazon", PRODUCT)

    answer_a = client.get(f"/g/{code_a}")
    answer_b = client.get(f"/g/{code_b}")

    assert answer_a.status_code == 302
    assert answer_b.status_code == 302
    assert "tag=ravi-21" in answer_a.headers["Location"]
    assert "tag=sita-77" in answer_b.headers["Location"]
    assert answer_a.headers["Location"] != answer_b.headers["Location"]


def test_the_untagged_original_is_never_returned(client):
    from influencer_hub import creator_links

    first, _ = two_creators()
    code = creator_links.mint(first, "amazon", PRODUCT)
    location = client.get(f"/g/{code}").headers["Location"]

    assert "tag=" in location
    assert location != PRODUCT


def test_a_tag_changed_today_still_resolves_on_an_old_link(client):
    from influencer_hub import creator_links

    first, _ = two_creators()
    code = creator_links.mint(first, "amazon", PRODUCT)
    assert "tag=ravi-21" in client.get(f"/g/{code}").headers["Location"]

    db.update_influencer(first, amazon_tag="ravi-new-21")

    assert "tag=ravi-new-21" in client.get(f"/g/{code}").headers["Location"]


def test_a_revoked_link_opens_nothing(client):
    from influencer_hub import creator_links

    first, _ = two_creators()
    code = creator_links.mint(first, "amazon", PRODUCT)
    creator_links.revoke(code)

    answer = client.get(f"/g/{code}")
    assert answer.status_code == 410
    assert "Location" not in answer.headers


def test_a_target_edited_to_another_merchant_is_refused(client):
    from influencer_hub import creator_links

    first, _ = two_creators()
    code = creator_links.mint(first, "amazon", PRODUCT)
    with db._connect() as conn:
        conn.execute(
            "UPDATE creator_links SET target_url=? WHERE code=?",
            ("https://www.flipkart.com/p/itm123", code),
        )

    assert client.get(f"/g/{code}").status_code == 410


def test_every_click_is_recorded_before_the_redirect(client):
    from influencer_hub import creator_links

    first, _ = two_creators()
    code = creator_links.mint(first, "amazon", PRODUCT, channel_id=0)
    client.get(f"/g/{code}")
    client.get(f"/g/{code}")

    stats = db.creator_link_stats(first)
    assert stats["clicks"] == 2
    assert stats["last_click_at"]


def test_an_unknown_code_is_not_a_redirect(client):
    answer = client.get("/g/ZZZZZZZZ")
    assert answer.status_code == 404
    assert "Location" not in answer.headers


def test_a_generic_network_link_carries_the_creators_sub_id(client):
    from influencer_hub import creator_links

    first, _ = two_creators()
    code = creator_links.mint(
        first, "generic", "https://www.flipkart.com/p/itm123", sub_id="ravi-01"
    )
    location = client.get(f"/g/{code}").headers["Location"]
    assert "subid=ravi-01" in location
