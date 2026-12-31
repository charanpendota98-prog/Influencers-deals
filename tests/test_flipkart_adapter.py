"""The Flipkart adapter: its shape, its statuses, its sub-id, its money.

The network is faked here on purpose. What is being held is the translation -
that Flipkart's statuses land in the right ledger state, that MM-DD-YYYY becomes
a date, that the sub-id we minted is what attributes the order, and that running
the same report twice pays nobody twice.
"""

from __future__ import annotations

import pytest

from influencer_hub import config, db, earnings, flipkart

ORDER_LIST = [
    {
        "affiliateOrderItemId": "FK-5001",
        "orderDate": "12-20-2026",
        "status": "approved",
        "sales": {"amount": 1899, "currency": "INR"},
        "tentativeCommission": {"amount": 151.92, "currency": "INR"},
        "affExtParam2": "C0DE0001",
        "title": "Running Shoes",
    },
    {
        "affiliateOrderItemId": "FK-5002",
        "orderDate": "12-21-2026",
        "status": "cancelled",
        "sales": {"amount": 649, "currency": "INR"},
        "tentativeCommission": {"amount": 51.92, "currency": "INR"},
        "affExtParam2": "C0DE0001",
    },
    {
        "affiliateOrderItemId": "FK-5003",
        "orderDate": "12-22-2026",
        "status": "tentative",
        "sales": {"amount": 999, "currency": "INR"},
        "tentativeCommission": {"amount": 79.92, "currency": "INR"},
        "affExtParam2": "C0DE0001",
    },
]


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.setattr(config, "FLIPKART_AFFILIATE_ID", "ourid")
    monkeypatch.setattr(config, "FLIPKART_AFFILIATE_TOKEN", "ourtoken")
    return "ourid"


def test_the_report_url_carries_the_date_range_and_status(configured):
    url = flipkart.orders_url("2026-12-01", "2026-12-28", "approved", 0)
    assert url.startswith("https://affiliate-api.flipkart.net/affiliate/report/orders/detail/json?")
    assert "startDate=2026-12-01" in url and "endDate=2026-12-28" in url
    assert "status=approved" in url and "offset=0" in url


def test_credentials_travel_in_headers_not_in_the_url(configured):
    seen = {}

    def fetcher(url, headers):
        seen["url"], seen["headers"] = url, headers
        return {"orderList": ORDER_LIST}

    flipkart.fetch_orders("2026-12-01", "2026-12-28", fetcher=fetcher)
    assert "ourtoken" not in seen["url"]
    assert seen["headers"]["Fk-Affiliate-Token"] == "ourtoken"
    assert seen["headers"]["Fk-Affiliate-Id"] == "ourid"


def test_flipkart_statuses_land_in_the_right_ledger_state():
    rows = flipkart.rows_from_orders(ORDER_LIST)
    assert [row["status"] for row in rows] == ["approved", "rejected", "pending"]


def test_dates_are_rewritten_from_mm_dd_yyyy():
    rows = flipkart.rows_from_orders(ORDER_LIST)
    assert rows[0]["occurred_at"] == "2026-12-20"


def test_the_sub_id_we_minted_is_what_attributes_the_order(configured):
    ravi = db.add_influencer("Ravi Loots", "ravi-21")
    sita = db.add_influencer("Sita Deals", "sita-77")
    from influencer_hub import creator_links

    code = creator_links.mint(ravi, "generic", "https://www.flipkart.com/p/itm123", sub_id="ravi-01")
    orders = [dict(ORDER_LIST[0], affExtParam2=code)]

    report = flipkart.import_orders("2026-12-01", "2026-12-28", fetcher=lambda url, h: {"orderList": orders})
    assert report["imported"] == 1
    assert db.creator_earnings(ravi)["approved_paise"] == 15192
    assert db.creator_earnings(sita)["approved_paise"] == 0


def test_the_same_report_twice_never_pays_twice(configured):
    db.add_influencer("Ravi Loots", "ravi-21")
    from influencer_hub import creator_links

    code = creator_links.mint(1, "generic", "https://www.flipkart.com/p/itm123")
    orders = [dict(ORDER_LIST[0], affExtParam2=code)]
    fetcher = lambda url, headers: {"orderList": orders}

    first = flipkart.import_orders("2026-12-01", "2026-12-28", fetcher=fetcher)
    second = flipkart.import_orders("2026-12-01", "2026-12-28", fetcher=fetcher)

    assert first["imported"] == 1 and second["duplicate"] == 1
    assert db.creator_earnings(1)["approved_paise"] == 15192


def test_an_unconfigured_hub_says_what_to_set(monkeypatch):
    monkeypatch.setattr(config, "FLIPKART_AFFILIATE_ID", "")
    monkeypatch.setattr(config, "FLIPKART_AFFILIATE_TOKEN", "")
    with pytest.raises(RuntimeError) as error:
        flipkart.fetch_orders("2026-12-01", "2026-12-28")
    assert "FLIPKART_AFFILIATE_TOKEN" in str(error.value)


def test_a_product_link_carries_exactly_one_affid(configured):
    link = flipkart.affiliate_link("https://www.flipkart.com/p/itm123?pid=ABC&affid=old")
    assert "affid=ourid" in link
    assert link.count("affid=") == 1
    assert "pid=ABC" in link
