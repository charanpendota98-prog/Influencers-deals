"""Cuelinks: one token, and the widest catalogue we can reach.

Why this adapter matters more than the others: a single Cuelinks account covers
Myntra, Ajio, Nykaa and the rest of its campaigns, so it widens the catalogue
without one integration per shop.

The API is a JSON one, authenticated with ``Authorization: Token <key>`` and
never a key in a URL. Two calls do the work:

  POST /links/convert   any merchant URL in, a tracking_url out, plus an
                        ``affiliated`` flag that says whether the link will
                        actually earn. ``false`` means the campaign is inactive
                        or our account is not approved, and the hub must HOLD
                        that post rather than publish a link that pays nothing.
  GET  /transactions    orders for a date range, with incremental sync.

Field names in the transactions payload are read tolerantly here and must be
confirmed against the live account before the numbers are trusted: run
``cli cuelinks-transactions --start ... --end ... --dry-run`` and read the first
raw row before importing a month of them.
"""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime

from . import config, earnings

TIMEOUT_SECONDS = 20

STATUS_MAP = {
    "approved": "approved",
    "confirmed": "approved",
    "paid": "approved",
    "pending": "pending",
    "tentative": "pending",
    "rejected": "rejected",
    "cancelled": "rejected",
    "canceled": "rejected",
    "declined": "rejected",
    "failed": "rejected",
}


class NotAffiliated(Exception):
    """The conversion worked but the link will not earn. Never post it."""

    def __init__(self, reason: str = "campaign inactive or account not approved"):
        super().__init__(reason)
        self.reason = reason


def is_configured() -> bool:
    return bool(config.CUELINKS_API_KEY)


def _headers() -> dict:
    return {
        "Authorization": f"Token {config.CUELINKS_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _default_request(method: str, url: str, headers: dict, body: dict | None) -> dict:
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=payload, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as answer:
        return json.loads(answer.read().decode("utf-8"))


def _call(method: str, path: str, body: dict | None = None, fetcher=None) -> dict:
    if not is_configured():
        raise RuntimeError(
            "Cuelinks is not configured: set CUELINKS_API_KEY to the token from "
            "the Cuelinks publisher panel, then run this again"
        )
    url = f"{config.CUELINKS_API_BASE}{path}"
    if fetcher:
        return fetcher(method, url, _headers(), body)
    return _default_request(method, url, _headers(), body)


def ping(fetcher=None) -> dict:
    """Verify the key and read the publisher identity (and its currency)."""
    return _call("GET", "/ping", fetcher=fetcher)


def convert(url: str, sub_id: str = "", shorten: bool = False, fetcher=None) -> dict:
    """Turn a merchant URL into a tracked link, or raise NotAffiliated."""
    body = {"url": url}
    if sub_id:
        body["subid"] = sub_id
    if shorten:
        body["shorten"] = True
    answer = _call("POST", "/links/convert", body, fetcher=fetcher)
    if not answer.get("affiliated", False):
        raise NotAffiliated(
            "Cuelinks says this link will not earn "
            f"(campaign {answer.get('campaign') or 'not matched'})"
        )
    tracking = str(answer.get("tracking_url") or "")
    if not tracking.startswith("https://"):
        raise NotAffiliated("Cuelinks returned no usable tracking URL")
    return answer


def transactions(start_date: str, end_date: str, updated_since: str = "",
                 fetcher=None) -> list[dict]:
    """One page of transactions for a date range."""
    query = f"?start_date={start_date}&end_date={end_date}"
    if updated_since:
        query += f"&updated_since={updated_since}"
    answer = _call("GET", f"/transactions{query}", fetcher=fetcher)
    for key in ("transactions", "data", "results"):
        if isinstance(answer.get(key), list):
            return list(answer[key])
    return []


def _first(item: dict, *names, default=""):
    for name in names:
        if item.get(name) not in (None, ""):
            return item[name]
    return default


def _iso_date(value) -> str:
    text = str(value or "").strip()
    for pattern in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d",
                    "%d-%m-%Y", "%m-%d-%Y"):
        try:
            return datetime.strptime(text[:19], pattern).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text[:10]


def rows_from_transactions(items: list[dict]) -> list[dict]:
    """Cuelinks transactions as ledger rows. One row per transaction id."""
    rows = []
    for item in items:
        status = str(_first(item, "status", "commission_status", "state")).strip().casefold()
        rows.append({
            "external_id": str(_first(item, "transaction_id", "txn_id", "id", "order_id")),
            # subid carries the link code we minted, so the code - not a name -
            # decides who earned.
            "link_code": str(_first(item, "subid", "sub_id", "subid1", "sub_id_1")),
            "creator": str(_first(item, "subid", "sub_id", "subid1", "sub_id_1")),
            "order_value": _first(item, "sale_amount", "order_value", "amount", default=0),
            "commission": _first(item, "commission", "payout", "earnings", "amount", default=0),
            "status": STATUS_MAP.get(status, "pending"),
            "occurred_at": _iso_date(_first(item, "transaction_date", "date", "created_at")),
        })
    return rows


def import_transactions(start_date: str, end_date: str, updated_since: str = "",
                        fetcher=None) -> dict:
    """Fetch and store. Safe to run again: a transaction id lands once."""
    items = transactions(start_date, end_date, updated_since=updated_since, fetcher=fetcher)
    report = earnings.import_rows(rows_from_transactions(items), "cuelinks", source="api")
    report["fetched"] = len(items)
    return report
