"""The platform rules, one test each, each traceable to a clause.

A creator's Amazon tag and Flipkart affid are theirs. Nothing here generates a
tracking id under our account, shortens a link those platforms bar shortening,
or pays a percentage of commission.
"""

from __future__ import annotations

import asyncio

import pytest

from influencer_hub import config, db, earnings, flipkart, platform_accounts, pipeline

DEAL = "NIRLON Shirt at ₹399 — Sizes: M, L, XL https://www.amazon.in/dp/B0D9P2M1PB"
FLIPKART_DEAL = "Roadster Jeans at ₹899 https://www.flipkart.com/p/itm123"


@pytest.fixture()
def capture(monkeypatch):
    sent = []

    async def post(identifier, text, **kwargs):
        sent.append({"identifier": identifier, "text": text})

    monkeypatch.setattr(pipeline.telegram_ops, "post_to_channel", post)
    monkeypatch.setattr(config, "AMAZON_ASSOCIATE_TAG", "ourhub-21")
    return sent


def creator_with_channel(name="Ravi Loots", tag="ravi-21", platform="telegram"):
    creator = db.add_influencer(name, tag)
    db.add_channel(creator, platform, f"@{name.lower().replace(' ', '')}", status="ready")
    db.set_platform_account(creator, "amazon", tag)
    return creator


def test_rule_1_an_amazon_link_is_never_a_clickable_anchor_on_our_site(monkeypatch, tmp_path):
    """Participation Requirements bar creating or displaying our links on a site
    that is not ours, so the creator's tag is shown as copy-only text."""
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "anchor.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", "owner-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    db.init()
    creator = creator_with_channel()
    import dashboard.app as dashboard_module
    monkeypatch.setattr(dashboard_module.app, "testing", True)

    with dashboard_module.app.test_client() as client:
        code = platform_accounts  # noqa: F841 - keeps the import honest for readers
        from influencer_hub import creator_links

        page = client.get(f"/c/{creator_links.mint_access(creator)}").get_data(as_text=True)

    assert "ravi-21" in page
    assert 'href="https://www.amazon' not in page
    assert "amazon.in/dp/" not in page


def test_rule_2_an_amazon_or_flipkart_link_is_never_shortened(capture):
    """Clause #30 names a redirecting page, and the Linking Requirements bar a
    shortener that hides the destination, so the full URL is posted."""
    creator = creator_with_channel()
    asyncio.run(pipeline.render_and_dispatch(DEAL, [creator]))

    posted = capture[0]["text"]
    assert "https://www.amazon.in/dp/B0D9P2M1PB?tag=ravi-21" in posted
    assert "/a/" not in posted
    assert "/g/" not in posted


def test_rule_3_every_amazon_post_carries_the_disclosure(capture):
    creator = creator_with_channel()
    asyncio.run(pipeline.render_and_dispatch(DEAL, [creator]))
    assert platform_accounts.AMAZON_DISCLOSURE in capture[0]["text"]


def test_rule_4_no_shared_fallback_and_no_api_call_with_a_creators_tag(capture):
    """A creator without their own tag does not post, and our own tag never
    appears in a creator's post."""
    creator = db.add_influencer("New Creator", "")
    db.add_channel(creator, "telegram", "@newcreator", status="ready")

    result = asyncio.run(pipeline.render_and_dispatch(DEAL, [creator]))

    assert list(result[creator].values())[0].startswith("skipped:")
    assert capture == []
    assert "ourhub-21" not in " ".join(post["text"] for post in capture)


def test_rule_5_a_flipkart_link_is_refused_for_a_telegram_channel(capture):
    creator = creator_with_channel(platform="telegram")
    db.set_platform_account(creator, "flipkart", "creator-affid")

    result = asyncio.run(pipeline.render_and_dispatch(FLIPKART_DEAL, [creator]))

    assert list(result[creator].values())[0] == "skipped:channel_not_eligible"
    assert capture == []


def test_rule_5b_a_flipkart_link_is_built_for_an_eligible_channel():
    creator = creator_with_channel(platform="instagram")
    db.set_platform_account(creator, "flipkart", "creator-affid", extra_ref="ravi-sub")
    url = platform_accounts.build(creator, "flipkart", "https://www.flipkart.com/p/itm123",
                                  {"platform": "instagram"})
    assert "affid=creator-affid" in url
    assert "affExtParam1=ravi-sub" in url


def test_rule_6_flipkart_credentials_can_be_verified():
    ok, note = flipkart.verify_account(
        "creator-affid", "creator-token",
        fetcher=lambda url, headers: {"orderList": []})
    assert ok is True
    assert "accepted" in note

    refused, why = flipkart.verify_account(
        "creator-affid", "wrong",
        fetcher=lambda url, headers: (_ for _ in ()).throw(RuntimeError("401 Unauthorized")))
    assert refused is False
    assert "401" in why


def test_the_fee_is_flat_and_never_a_share_of_commission():
    creator = creator_with_channel()
    earnings.import_report(
        "Order ID,Creator,Order Value,Commission,Status\n"
        "AMZ-1,Ravi Loots,1899.00,151.92,Approved\n", "amazon")
    db.set_flat_fee(creator, 5000)

    numbers = db.creator_earnings(creator)
    assert "share_pct" not in numbers
    assert numbers["fee_paise"] == 5000
    assert numbers["payable_paise"] == 15192 - 5000


def test_rule_1b_the_tag_is_copy_text_and_a_scannable_qr_never_a_link(monkeypatch, tmp_path):
    """The QR must actually scan: a standard QR Code (not Micro QR, which most
    phone cameras cannot read), big enough to read, decoding back to the tag, and
    never a link on our page."""
    import io
    import re

    import pytest as _pytest
    from PIL import Image

    zxingcpp = _pytest.importorskip("zxingcpp")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "qr.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", "owner-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    db.init()
    creator = creator_with_channel(tag="qrsupplier-21")
    import dashboard.app as dashboard_module
    from influencer_hub import creator_links, qr

    monkeypatch.setattr(dashboard_module.app, "testing", True)
    with dashboard_module.app.test_client() as client:
        page = client.get(f"/c/{creator_links.mint_access(creator)}").get_data(as_text=True)

    assert "qrsupplier-21" in page
    assert "<svg" in page
    assert 'href="https://www.amazon' not in page
    assert "amazon.in/dp/" not in page

    code = qr.make_code("qrsupplier-21")
    assert code is not None
    assert code.is_micro is False, "a Micro QR cannot be read by most phone cameras"

    svg = qr.svg_for("qrsupplier-21")
    width = int(re.search(r'width="(\d+)"', svg).group(1))
    assert width >= 180, f"a {width}px symbol is a thumbnail, not a scan"

    # The page's own stylesheet must not shrink the symbol back into a thumbnail.
    css = re.search(r"\.qr svg \{[^}]*width:\s*(\d+)px", page)
    if css:
        assert int(css.group(1)) >= 180, f"CSS renders the QR at {css.group(1)}px"

    decoded = zxingcpp.read_barcode(Image.open(io.BytesIO(qr.png_bytes("qrsupplier-21"))))
    assert decoded is not None, "the symbol did not decode at all"
    assert decoded.text == "qrsupplier-21"
    assert "Micro" not in str(decoded.format), f"decoded as {decoded.format}"


def test_a_creator_without_an_account_is_told_why_nothing_posts(monkeypatch, tmp_path):
    """Silent is not acceptable: the creator sees the gap on their own page."""
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "told.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", "owner-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setattr(config, "AMAZON_ASSOCIATE_TAG", "ourhub-21")
    db.init()
    creator = db.add_influencer("No Account", "")
    db.add_channel(creator, "telegram", "@noaccount", status="ready")
    import dashboard.app as dashboard_module
    from influencer_hub import creator_links

    monkeypatch.setattr(dashboard_module.app, "testing", True)
    with dashboard_module.app.test_client() as client:
        page = client.get(f"/c/{creator_links.mint_access(creator)}").get_data(as_text=True)

    # The message names the platform it is about. A flat "nothing is posting"
    # above a live Amazon link and an approved order is a contradiction, and it
    # is the sentence that makes a creator distrust the numbers.
    assert "Amazon has no account on your record yet" in page
    assert "Nothing is posting" not in page


def test_the_missing_account_message_names_only_the_platform_that_is_missing(monkeypatch, tmp_path):
    """A creator with Amazon set up and Flipkart missing must not be told that
    nothing posts: the banner is scoped to Flipkart by name."""
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "scoped.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", "owner-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    db.init()
    creator = creator_with_channel(tag="bothways-21")
    import dashboard.app as dashboard_module
    from influencer_hub import creator_links

    monkeypatch.setattr(dashboard_module.app, "testing", True)
    with dashboard_module.app.test_client() as client:
        page = client.get(f"/c/{creator_links.mint_access(creator)}").get_data(as_text=True)

    assert "Flipkart has no account on your record yet" in page
    assert "Amazon has no account on your record" not in page
    assert "Nothing is posting" not in page
