"""The Cuelinks adapter: the flag that decides whether a link may be posted.

Cuelinks returns a tracking URL for almost anything and an ``affiliated`` flag
for whether it will actually earn. The whole point of this adapter is to obey
that flag: a link that cannot earn is held, never published, because a post that
pays nothing is worse than a post that did not go out.
"""

from __future__ import annotations

import pytest

from influencer_hub import config, cuelinks, creator_links, db

TRANSACTIONS = [
    {"transaction_id": "CL-9001", "subid": "C0DE0001", "status": "approved",
     "sale_amount": 2499, "commission": 214.92, "transaction_date": "2026-12-20T10:11:12"},
    {"transaction_id": "CL-9002", "subid": "C0DE0001", "status": "cancelled",
     "sale_amount": 999, "commission": 79.92, "transaction_date": "2026-12-21"},
    {"transaction_id": "CL-9003", "subid": "C0DE0001", "status": "pending",
     "sale_amount": 499, "commission": 39.92, "transaction_date": "2026-12-22"},
]


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.setattr(config, "CUELINKS_API_KEY", "cl-token")
    return "cl-token"


def test_an_unconfigured_hub_names_the_exact_variable(monkeypatch):
    monkeypatch.setattr(config, "CUELINKS_API_KEY", "")
    with pytest.raises(RuntimeError) as error:
        cuelinks.convert("https://www.myntra.com/p/1")
    assert "CUELINKS_API_KEY" in str(error.value)


def test_the_token_travels_in_a_header_not_the_url(configured):
    seen = {}

    def fetcher(method, url, headers, body):
        seen.update(method=method, url=url, headers=headers, body=body)
        return {"tracking_url": "https://clnk.in/abc", "affiliated": True, "campaign": {"id": 7}}

    cuelinks.convert("https://www.myntra.com/p/1", sub_id="C0DE0001", fetcher=fetcher)

    assert seen["method"] == "POST"
    assert "cl-token" not in seen["url"]
    assert seen["headers"]["Authorization"] == "Token cl-token"
    assert seen["body"] == {"url": "https://www.myntra.com/p/1", "subid": "C0DE0001"}


def test_a_link_that_cannot_earn_is_refused_rather_than_posted(configured):
    def fetcher(method, url, headers, body):
        return {"tracking_url": "https://clnk.in/abc", "affiliated": False, "campaign": None}

    with pytest.raises(cuelinks.NotAffiliated) as error:
        cuelinks.convert("https://www.nykaa.com/p/1", fetcher=fetcher)
    assert "will not earn" in str(error.value)


def test_a_conversion_without_a_tracking_url_is_refused(configured):
    def fetcher(method, url, headers, body):
        return {"affiliated": True}

    with pytest.raises(cuelinks.NotAffiliated):
        cuelinks.convert("https://www.ajio.com/p/1", fetcher=fetcher)


def test_transactions_normalize_into_ledger_rows():
    rows = cuelinks.rows_from_transactions(TRANSACTIONS)
    assert [row["external_id"] for row in rows] == ["CL-9001", "CL-9002", "CL-9003"]
    assert [row["status"] for row in rows] == ["approved", "rejected", "pending"]
    assert rows[0]["occurred_at"] == "2026-12-20"
    assert rows[0]["link_code"] == "C0DE0001"


def test_the_sub_id_we_minted_decides_who_earned(configured):
    ravi = db.add_influencer("Ravi Loots", "ravi-21")
    sita = db.add_influencer("Sita Deals", "sita-77")
    code = creator_links.mint(ravi, "generic", "https://www.myntra.com/p/1")

    items = [dict(TRANSACTIONS[0], subid=code)]
    report = cuelinks.import_transactions(
        "2026-12-01", "2026-12-28",
        fetcher=lambda method, url, headers, body: {"transactions": items})

    assert report["imported"] == 1
    assert db.creator_earnings(ravi)["approved_paise"] == 21492
    assert db.creator_earnings(sita)["approved_paise"] == 0


def test_the_same_transaction_twice_is_stored_once(configured):
    db.add_influencer("Ravi Loots", "ravi-21")
    code = creator_links.mint(1, "generic", "https://www.myntra.com/p/1")
    items = [dict(TRANSACTIONS[0], subid=code)]
    fetcher = lambda method, url, headers, body: {"transactions": items}

    first = cuelinks.import_transactions("2026-12-01", "2026-12-28", fetcher=fetcher)
    second = cuelinks.import_transactions("2026-12-01", "2026-12-28", fetcher=fetcher)

    assert first["imported"] == 1 and second["duplicate"] == 1
    assert db.creator_earnings(1)["approved_paise"] == 21492


def test_the_date_range_is_sent_as_a_query_not_a_body(configured):
    seen = {}

    def fetcher(method, url, headers, body):
        seen.update(method=method, url=url, body=body)
        return {"transactions": []}

    cuelinks.transactions("2026-12-01", "2026-12-28", fetcher=fetcher)
    assert seen["method"] == "GET"
    assert "start_date=2026-12-01" in seen["url"] and "end_date=2026-12-28" in seen["url"]
    assert seen["body"] is None
