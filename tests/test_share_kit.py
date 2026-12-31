"""A creator's QR: their channel, their WhatsApp, and their tagged link ready.

One QR per creator, and its payload is our own page - never a merchant URL and
never a channel invite, because a printed QR cannot be reissued. The page behind
it opens their channel and their WhatsApp and hands their deals to the app with
their own tag already on the link. It never makes a merchant link clickable, and
it never posts: without bot admin rights on a channel nothing can post from a
scan, so the creator taps send.
"""

from __future__ import annotations

import re
from html import unescape
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from influencer_hub import config, creator_links, db, platform_accounts, qr, share_kit

AMAZON_PRODUCT = "https://www.amazon.in/dp/B0D9P2M1PB"


@pytest.fixture()
def hub(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "share.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", "owner-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setattr(config, "AMAZON_ASSOCIATE_TAG", "ourhub-21")
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://hub.example")
    monkeypatch.setattr(config, "AFFILIATE_SHORT_LINK_BASE_URL", "")
    db.init()
    import dashboard.app as dashboard_module

    monkeypatch.setattr(dashboard_module.app, "testing", True)
    return dashboard_module


def a_creator(name="Ravi Loots", tag="ravi-21", platform="telegram",
              identifier="@raviloots", status="ready", role="broadcast"):
    creator_id = db.add_influencer(name, tag)
    if tag:
        db.set_platform_account(creator_id, "amazon", tag)
    if platform:
        db.add_channel(creator_id, platform, identifier, status=status, role=role)
    return creator_id


def page_for(hub, creator_id):
    code = share_kit.ensure_code(creator_id)
    with hub.app.test_client() as client:
        response = client.get(f"/s/{code}")
    assert response.status_code == 200
    return response.get_data(as_text=True)


def intent_text(page, pattern):
    """The message text a share-intent href carries, decoded."""
    match = re.search(pattern, page)
    assert match, "no share intent on the page"
    query = parse_qs(urlparse(unescape(match.group(1))).query)
    return query["text"][0]


# --------------------------------------------------------------------------
# the QR itself
# --------------------------------------------------------------------------

def test_the_qr_holds_our_own_page_and_nothing_that_can_go_stale(hub):
    creator_id = a_creator()
    code = share_kit.ensure_code(creator_id)

    assert share_kit.payload(code) == f"https://hub.example/s/{code}"
    assert "amazon" not in share_kit.payload(code)
    assert "t.me" not in share_kit.payload(code)
    assert "whatsapp" not in share_kit.payload(code)
    assert share_kit.qr_svg(code).startswith("<svg")


def test_the_qr_decodes_back_to_the_share_page(hub):
    """A real decode, not just the string we meant to encode."""
    pytest.importorskip("zxingcpp")
    import io

    from PIL import Image

    import zxingcpp

    creator_id = a_creator()
    code = share_kit.ensure_code(creator_id)
    symbol = zxingcpp.read_barcode(Image.open(io.BytesIO(qr.png_bytes(share_kit.payload(code)))))
    assert symbol is not None
    assert symbol.text == f"https://hub.example/s/{code}"


def test_one_qr_per_creator_and_they_do_not_share_a_code(hub):
    ravi = a_creator()
    sita = a_creator(name="Sita Deals", tag="sita-21", identifier="@sitadeals")

    assert share_kit.ensure_code(ravi) == share_kit.ensure_code(ravi)
    assert share_kit.ensure_code(sita) != share_kit.ensure_code(ravi)


def test_a_scan_opens_the_channel_and_the_whatsapp(hub):
    creator_id = a_creator(platform="telegram", identifier="@raviloots")
    db.add_channel(creator_id, "whatsapp_group", "12036@g.us",
                   invite_link="https://chat.whatsapp.com/ABC123", status="ready")

    page = page_for(hub, creator_id)

    assert 'href="https://t.me/raviloots"' in page
    assert 'href="https://chat.whatsapp.com/ABC123"' in page


def test_the_whatsapp_chat_uses_the_number_the_hub_linked(hub):
    creator_id = a_creator()
    db.upsert_wa_session(creator_id, "wa_raviloots", phone="+91 98765 43210")

    assert 'href="https://wa.me/919876543210"' in page_for(hub, creator_id)


def test_a_bare_mobile_number_gets_the_country_code(hub):
    creator_id = a_creator(platform=None)
    db.update_influencer(creator_id, phone_number="9876543210")

    assert 'href="https://wa.me/919876543210"' in page_for(hub, creator_id)


def test_a_channel_that_is_not_live_yet_is_named_not_offered(hub):
    creator_id = a_creator(platform="telegram", identifier="@stillpending", status="pending")

    page = page_for(hub, creator_id)

    assert 'href="https://t.me/stillpending"' not in page
    assert "Not live yet: Telegram channel." in page


def test_the_approval_channel_is_never_invited_in(hub):
    creator_id = a_creator(platform="telegram", identifier="@privatenew", role="approval")

    page = page_for(hub, creator_id)

    assert "privatenew" not in page
    assert "No channel on record yet." in page


# --------------------------------------------------------------------------
# the tagged link, ready to send
# --------------------------------------------------------------------------

def test_the_ready_link_carries_their_own_tag_and_the_disclosure(hub):
    creator_id = a_creator()
    creator_links.mint(creator_id, "amazon", AMAZON_PRODUCT)

    page = page_for(hub, creator_id)
    text = intent_text(page, r'href="(https://wa\.me/\?text=[^"]+)"')

    assert "tag=ravi-21" in text
    assert platform_accounts.AMAZON_DISCLOSURE in text
    assert "ourhub-21" not in page


def test_the_link_is_built_at_scan_time_so_a_new_tag_is_picked_up(hub):
    creator_id = a_creator()
    creator_links.mint(creator_id, "amazon", AMAZON_PRODUCT)
    db.set_platform_account(creator_id, "amazon", "ravi-new-21")

    page = page_for(hub, creator_id)
    text = intent_text(page, r'href="(https://wa\.me/\?text=[^"]+)"')

    assert "tag=ravi-new-21" in text
    assert "ravi-21" not in text.replace("ravi-new-21", "")


def test_a_creator_without_their_own_tag_gets_a_reason_not_a_link(hub):
    creator_id = db.add_influencer("New Creator", "")
    db.add_channel(creator_id, "telegram", "@newcreator", status="ready")
    creator_links.mint(creator_id, "amazon", AMAZON_PRODUCT)

    page = page_for(hub, creator_id)

    assert "their own Amazon tracking id is not on file yet" in page
    assert "tag=" not in page
    assert "ourhub-21" not in page


def test_nothing_on_the_page_is_a_clickable_path_to_a_merchant(hub):
    creator_id = a_creator()
    creator_links.mint(creator_id, "amazon", AMAZON_PRODUCT)

    page = page_for(hub, creator_id)

    assert 'href="https://www.amazon' not in page
    assert 'href="https://amazon' not in page
    assert 'href="https://www.flipkart' not in page
    # The tagged link travels percent-encoded inside the share intent, so the
    # page never prints a merchant URL in the clear.
    assert "amazon.in/dp/" not in page
    assert "https%3A%2F%2Fwww.amazon.in%2Fdp%2F" in page


def test_a_non_amazon_deal_shows_our_own_link_never_a_merchant_one(hub):
    creator_id = a_creator()
    code = creator_links.mint(creator_id, "generic", "https://www.flipkart.com/p/itm123")

    page = page_for(hub, creator_id)

    # The click is attributed through our own /g/ code, so the merchant URL is
    # never printed and never a link.
    assert f"https://hub.example/g/{code}" in page
    assert "flipkart.com/p/itm123" not in page
    assert 'href="https://www.flipkart' not in page


def test_without_a_short_domain_the_real_destination_is_shown_as_text(hub, monkeypatch):
    creator_id = a_creator()
    creator_links.mint(creator_id, "generic", "https://www.flipkart.com/p/itm123")
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(config, "AFFILIATE_SHORT_LINK_BASE_URL", "")

    kit = share_kit.kit(creator_id)

    assert kit["deals"][0]["shown"] == "https://www.flipkart.com/p/itm123"


# --------------------------------------------------------------------------
# what the page must never carry
# --------------------------------------------------------------------------

def test_the_share_code_is_not_the_sign_in_code(hub):
    creator_id = a_creator()
    access = creator_links.mint_access(creator_id)
    code = share_kit.ensure_code(creator_id)

    assert access != code
    with hub.app.test_client() as client:
        assert client.get(f"/s/{access}").status_code == 404
        assert client.get(f"/c/{code}").status_code == 404
        assert client.get(f"/s/{code}").status_code == 200


def test_the_public_page_shows_no_money(hub):
    creator_id = a_creator()
    page = page_for(hub, creator_id)

    assert "₹" not in page
    assert "Payable" not in page
    assert "Pending" not in page
    assert "clicks" not in page.lower()


def test_the_page_is_read_only(hub):
    creator_id = a_creator()
    code = share_kit.ensure_code(creator_id)

    with hub.app.test_client() as client:
        assert client.post(f"/s/{code}").status_code == 405


def test_revoking_the_qr_stops_the_page_and_a_new_one_is_minted(hub):
    creator_id = a_creator()
    code = share_kit.ensure_code(creator_id)

    assert share_kit.revoke(code) is True
    with hub.app.test_client() as client:
        assert client.get(f"/s/{code}").status_code == 404

    fresh = share_kit.ensure_code(creator_id)
    assert fresh != code
    with hub.app.test_client() as client:
        assert client.get(f"/s/{fresh}").status_code == 200


def test_an_unknown_or_malformed_code_is_a_404(hub):
    with hub.app.test_client() as client:
        assert client.get("/s/zzzzzzzz").status_code == 404
        assert client.get("/s/not-a-code").status_code == 404


# --------------------------------------------------------------------------
# setup: the operator's side
# --------------------------------------------------------------------------

def test_without_a_public_address_no_qr_is_drawn_and_the_page_says_why(hub, monkeypatch):
    creator_id = a_creator()
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(config, "AFFILIATE_SHORT_LINK_BASE_URL", "")

    kit = share_kit.kit(creator_id)

    assert kit["ready"] is False
    assert kit["reason"] == "no_public_url"
    assert kit["qr_svg"] == ""
    assert share_kit.page_url(kit["code"]) == ""


def test_the_creator_portal_carries_the_qr_and_never_the_sign_in_code(hub):
    creator_id = a_creator()
    access = creator_links.mint_access(creator_id)

    with hub.app.test_client() as client:
        page = client.get(f"/c/{access}").get_data(as_text=True)

    code = share_kit.ensure_code(creator_id)
    assert f"https://hub.example/s/{code}" in page
    assert "<svg" in page
    assert "Your QR" in page
    # the page still shows the tag as copy text and still offers no Amazon link
    assert "ravi-21" in page
    assert 'href="https://www.amazon' not in page
