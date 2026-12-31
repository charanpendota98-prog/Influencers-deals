"""Flipkart Affiliate API 1.0: orders into the ledger, and links out of it.

Flipkart is the second catalogue we need and the first network with a real API
for orders, so it is the template every later adapter copies:

  * credentials travel in two headers, ``Fk-Affiliate-Id`` and
    ``Fk-Affiliate-Token`` - never in the URL, so they cannot leak into a log;
  * orders come back as ``orderList`` for a date range and a status, paginated
    by ``offset`` (the docs say the first request uses ``offset=0``);
  * each item carries ``affiliateOrderItemId``, ``sales.amount``,
    ``tentativeCommission.amount``, ``orderDate`` as ``MM-DD-YYYY``, and the
    sub-id we passed as ``affExtParam1``/``affExtParam2``.

Everything here is read-only against Flipkart. Nothing posts, and nothing pays.
"""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime

from . import config, earnings

ORDERS_PATH = "/affiliate/report/orders/detail/json"
FEED_PATH = "/affiliate/1.0/feed/json"
TIMEOUT_SECONDS = 20

STATUS_MAP = {
    "approved": "approved",
    "tentative": "pending",
    "pending": "pending",
    "cancelled": "rejected",
    "canceled": "rejected",
    "disapproved": "rejected",
    "failed": "rejected",
}


def is_configured() -> bool:
    return bool(config.FLIPKART_AFFILIATE_ID and config.FLIPKART_AFFILIATE_TOKEN)


def _headers() -> dict:
    return {
        "Fk-Affiliate-Id": config.FLIPKART_AFFILIATE_ID,
        "Fk-Affiliate-Token": config.FLIPKART_AFFILIATE_TOKEN,
        "Accept": "application/json",
    }


def orders_url(start_date: str, end_date: str, status: str = "approved", offset: int = 0) -> str:
    """The report URL for one page of orders, in the date format the API wants."""
    return (
        f"{config.FLIPKART_API_BASE}{ORDERS_PATH}"
        f"?startDate={start_date}&endDate={end_date}&status={status}&offset={int(offset)}"
    )


def _default_fetcher(url: str, headers: dict) -> dict:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as answer:
        return json.loads(answer.read().decode("utf-8"))


def fetch_orders(start_date: str, end_date: str, status: str = "approved",
                 offset: int = 0, fetcher=None) -> list[dict]:
    """One page of the order report. Raises RuntimeError when not configured."""
    if not is_configured():
        raise RuntimeError(
            "Flipkart is not configured: set FLIPKART_AFFILIATE_ID and "
            "FLIPKART_AFFILIATE_TOKEN, then run this again"
        )
    get = fetcher or _default_fetcher
    payload = get(orders_url(start_date, end_date, status, offset), _headers())
    return list(payload.get("orderList") or [])


def _iso_date(value: str) -> str:
    """Flipkart sends MM-DD-YYYY; the ledger stores YYYY-MM-DD."""
    text = str(value or "").strip()
    for pattern in ("%m-%d-%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, pattern).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text


def _amount(value) -> float:
    """``{"amount": 248, "currency": "INR"}`` or a bare number."""
    if isinstance(value, dict):
        return value.get("amount") or 0
    return value or 0


def rows_from_orders(order_list: list[dict]) -> list[dict]:
    """Flipkart's order items as ledger rows: one row per item, once."""
    rows = []
    for item in order_list:
        rows.append({
            "external_id": str(item.get("affiliateOrderItemId") or ""),
            # affExtParam2 is the sub-id we minted, which is the link code; the
            # ledger prefers the code over any name, so attribution survives a
            # creator renaming their channel.
            "link_code": str(item.get("affExtParam2") or item.get("affExtParam1") or ""),
            "creator": str(item.get("affExtParam2") or item.get("affExtParam1") or ""),
            "order_value": _amount(item.get("sales")) or item.get("price") or 0,
            "commission": _amount(item.get("tentativeCommission")),
            "status": STATUS_MAP.get(str(item.get("status") or "").strip().casefold(), "pending"),
            "occurred_at": _iso_date(item.get("orderDate")),
        })
    return rows


def import_orders(start_date: str, end_date: str, status: str = "approved",
                  fetcher=None) -> dict:
    """Fetch one page and store it. Safe to run again for the same dates."""
    orders = fetch_orders(start_date, end_date, status=status, fetcher=fetcher)
    report = earnings.import_rows(rows_from_orders(orders), "flipkart", source="api")
    report["fetched"] = len(orders)
    return report


def affiliate_link(product_url: str, affiliate_id: str | None = None) -> str:
    """Put our Flipkart tracking id on a product URL, keeping its own query."""
    tracking = str(affiliate_id or config.FLIPKART_AFFILIATE_ID or "").strip()
    if not tracking:
        raise RuntimeError("set FLIPKART_AFFILIATE_ID before building a Flipkart link")
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

    parsed = urlparse(product_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("a Flipkart link must be an https URL")
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if key.casefold() != "affid"]
    query.append(("affid", tracking))
    return urlunparse(("https", parsed.netloc, parsed.path, "", urlencode(query), ""))


def verify_account(affiliate_id: str, token: str, fetcher=None) -> tuple[bool, str]:
    """Check a creator's own Flipkart id and token against the report API.

    Flipkart has a real earnings endpoint, so their figures can be checked rather
    than trusted. Amazon has none, which is why Amazon numbers are labelled
    self-reported wherever they appear.
    """
    affiliate = str(affiliate_id or "").strip()
    secret = str(token or "").strip()
    if not affiliate or not secret:
        return False, "an affiliate id and API token are both needed"
    url = (
        f"{config.FLIPKART_API_BASE}{ORDERS_PATH}"
        f"?startDate=2000-01-01&endDate=2000-01-02&status=approved&offset=0"
    )
    headers = {"Fk-Affiliate-Id": affiliate, "Fk-Affiliate-Token": secret,
               "Accept": "application/json"}
    get = fetcher or _default_fetcher
    try:
        payload = get(url, headers)
    except Exception as error:  # noqa: BLE001 - the network's own words are the answer
        return False, f"Flipkart refused the credentials: {str(error)[:160]}"
    if isinstance(payload, dict) and "orderList" in payload:
        return True, "credentials accepted by the Flipkart report API"
    return False, "Flipkart answered without an order list"
