"""The earnings ledger: what the network paid, what the creator gets.

Written against the two things that go wrong in affiliate money: paying twice
for the same order, and paying the wrong person. So an order id is unique per
network, attribution prefers the link code over any name in the report, and a
row that cannot be attributed is reported rather than dropped.
"""

from __future__ import annotations

import pytest

from influencer_hub import db, earnings

REPORT = """Order ID,Created At,Creator,Order Value,Commission,Status
FK-1001,2026-12-20,Ravi Loots,1899.00,151.92,Approved
FK-1002,2026-12-20,Ravi Loots,649.00,51.92,Pending
FK-1003,2026-12-21,Sita Deals,2499.00,199.92,Returned
"""


def two_creators():
    return db.add_influencer("Ravi Loots", "ravi-21"), db.add_influencer("Sita Deals", "sita-77")


def test_a_report_imports_once_and_never_twice():
    ravi, _ = two_creators()
    first = earnings.import_report(REPORT, "flipkart")
    assert first["imported"] == 3
    assert first["duplicate"] == 0

    second = earnings.import_report(REPORT, "flipkart")
    assert second["imported"] == 0
    assert second["duplicate"] == 3

    assert db.creator_earnings(ravi)["orders"] == 2


def test_the_fee_is_flat_and_the_commission_is_the_creators():
    ravi, _ = two_creators()
    earnings.import_report(REPORT, "flipkart")
    numbers = db.creator_earnings(ravi)

    # No percentage anywhere: the approved commission is theirs, and the hub's
    # fee is a flat amount set per creator.
    assert numbers["approved_paise"] == 15192
    assert numbers["fee_paise"] == 0
    assert numbers["payable_paise"] == 15192
    assert "share_pct" not in numbers


def test_a_returned_order_is_not_payable():
    _, sita = two_creators()
    earnings.import_report(REPORT, "flipkart")
    numbers = db.creator_earnings(sita)

    assert numbers["rejected_paise"] == 19992
    assert numbers["payable_paise"] == 0


def test_an_unattributable_row_is_reported_not_dropped():
    two_creators()
    report = earnings.import_report(
        "Order ID,Creator,Order Value,Commission,Status\n"
        "AMZ-9,Somebody New,999.00,79.92,Approved\n", "amazon")
    assert report["imported"] == 0
    assert report["unknown_creator"] == [{"external_id": "AMZ-9", "creator": "Somebody New"}]


def test_the_link_code_beats_a_wrong_name_in_the_report():
    ravi, sita = two_creators()
    from influencer_hub import creator_links

    code = creator_links.mint(sita, "generic", "https://www.flipkart.com/p/itm123")
    report = earnings.import_report(
        "Order ID,Creator,Link Code,Order Value,Commission,Status\n"
        f"FK-2001,Ravi Loots,{code},500.00,40.00,Approved\n", "flipkart")

    assert report["imported"] == 1
    assert db.creator_earnings(sita)["approved_paise"] == 4000
    assert db.creator_earnings(ravi)["approved_paise"] == 0


def test_money_is_parsed_without_a_float():
    assert earnings.paise("1,234.50") == 123450
    assert earnings.paise("₹1,234.5") == 123450
    assert earnings.paise("") == 0
    assert earnings.paise("0.99") == 99
    assert earnings.paise("1,000") == 100000


def test_a_row_without_an_order_id_is_counted_and_not_stored():
    two_creators()
    report = earnings.import_report(
        "Order ID,Creator,Order Value,Commission,Status\n"
        ",Ravi Loots,999.00,79.92,Approved\n", "amazon")
    assert report["no_order_id"] == 1
    assert report["imported"] == 0


def test_earnings_summary_lists_every_creator_with_its_share():
    ravi, sita = two_creators()
    earnings.import_report(REPORT, "flipkart")
    summary = {row["name"]: row for row in db.earnings_summary()}

    assert summary["Ravi Loots"]["payable_paise"] == 15192
    assert summary["Ravi Loots"]["fee_paise"] == 0
    assert summary["Sita Deals"]["payable_paise"] == 0
