"""Turn a network's report into rows a creator can actually be paid on.

Every network reports differently and most of them have no API at all, so the
one path that works on day one is a report file. This module reads that file,
attributes each order to a creator, and stores it exactly once.

Money is integer paise from the file to the sum. Nothing in the payout path
touches a float, because a float that loses a paisa is a creator who stops
trusting the number.
"""

from __future__ import annotations

import csv
import io
import re

from . import db

STATUS_APPROVED = {"approved", "confirmed", "paid", "valid", "completed", "settled"}
STATUS_REJECTED = {"rejected", "cancelled", "canceled", "returned", "failed", "invalid", "rto"}

_HEADER_ALIASES = {
    "external id": "external_id",
    "order id": "external_id",
    "network order id": "external_id",
    "transaction id": "external_id",
    "order number": "external_id",
    "id": "external_id",
    "creator": "creator",
    "creator name": "creator",
    "influencer": "creator",
    "publisher": "creator",
    "sub id": "creator",
    "subid": "creator",
    "link code": "link_code",
    "code": "link_code",
    "order value": "order_value",
    "sale amount": "order_value",
    "gmv": "order_value",
    "amount": "order_value",
    "commission": "commission",
    "payout": "commission",
    "earnings": "commission",
    "status": "status",
    "order status": "status",
    "date": "occurred_at",
    "order date": "occurred_at",
    "transaction date": "occurred_at",
}


def _header_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").strip().casefold()).strip()


def paise(value) -> int:
    """'1,234.50' or '₹1,234.50' or 1234.5 -> 123450 paise, without a float sum."""
    text = re.sub(r"[^0-9.\-]", "", str(value or ""))
    if not text or text in {"-", "."}:
        return 0
    negative = text.startswith("-")
    text = text.lstrip("-")
    whole, _, fraction = text.partition(".")
    fraction = (fraction + "00")[:2]
    total = int(whole or 0) * 100 + int(fraction or 0)
    return -total if negative else total


def rupees(amount_paise: int) -> str:
    """Paise back to a readable rupee figure."""
    sign = "-" if amount_paise < 0 else ""
    value = abs(int(amount_paise))
    return f"{sign}{value // 100:,}.{value % 100:02d}"


def normalize_status(value: str) -> str:
    text = str(value or "").strip().casefold()
    if text in STATUS_APPROVED:
        return "approved"
    if text in STATUS_REJECTED:
        return "rejected"
    return "pending"


def parse_report(text: str) -> list[dict]:
    """Read a CSV report into rows, tolerating the usual header spellings."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("the report has no header row")
    mapping = {}
    for name in reader.fieldnames:
        key = _header_key(name)
        mapping[name] = _HEADER_ALIASES.get(key, key.replace(" ", "_"))

    rows = []
    for raw in reader:
        row = {}
        for name, value in raw.items():
            field = mapping.get(name)
            if field:
                row[field] = (value or "").strip()
        if any(row.values()):
            rows.append(row)
    return rows


def _creator_for(row: dict) -> int | None:
    """The creator this order belongs to: the link first, then the name."""
    code = str(row.get("link_code") or "").strip()
    if code:
        link = db.get_creator_link(code)
        if link:
            return int(link["creator_id"])
    who = str(row.get("creator") or "").strip()
    if not who:
        return None
    direct = re.fullmatch(r"c(\d+)", who, re.I)
    if direct:
        return int(direct.group(1))
    if who.isdigit():
        return int(who)
    return db.creator_id_for_name(who)


def import_report(text: str, network: str, *, source: str = "csv") -> dict:
    """Read a CSV report and store every order once."""
    return import_rows(parse_report(text), network, source=source)


def import_rows(rows: list[dict], network: str, *, source: str = "csv") -> dict:
    """Store already-normalized rows once. Returns what happened, row by row.

    A network adapter builds these rows from its own API shape and calls this,
    so every network lands in the same ledger with the same rules.
    """
    report = {"rows": len(rows), "imported": 0, "duplicate": 0, "unknown_creator": [],
              "no_order_id": 0}
    for row in rows:
        external_id = str(row.get("external_id") or "").strip()
        if not external_id:
            report["no_order_id"] += 1
            continue
        creator_id = _creator_for(row)
        if not creator_id:
            report["unknown_creator"].append(
                {"external_id": external_id, "creator": row.get("creator", "")}
            )
            continue
        link_code = str(row.get("link_code") or "").strip()
        channel_id = 0
        if link_code:
            link = db.get_creator_link(link_code)
            channel_id = int(link.get("channel_id") or 0) if link else 0
        outcome = db.upsert_conversion(
            network, external_id, creator_id,
            channel_id=channel_id,
            link_code=link_code,
            order_value_paise=paise(row.get("order_value")),
            commission_paise=paise(row.get("commission")),
            status=normalize_status(row.get("status")),
            occurred_at=str(row.get("occurred_at") or ""),
            source=source,
        )
        report[outcome] += 1
    return report
