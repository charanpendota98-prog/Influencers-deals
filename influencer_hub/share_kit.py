"""One QR per creator: their channel, their WhatsApp, and their tagged link ready.

What the QR holds
-----------------
The payload is a URL on **our** host - ``/s/<code>`` - and nothing else. Never
an Amazon URL, never a channel invite, never a deep link into somebody's app.
A printed QR cannot be reissued, so it must not carry anything that changes:
the page behind it is what knows where the creator's channel and WhatsApp are
today. They rename the channel, or move to a new WhatsApp group, and the same
QR keeps working.

Why a page and not two QRs
--------------------------
A QR holds exactly one payload. "Open my channel *and* my WhatsApp" is two
destinations, so the QR opens the one page that offers both, plus the deals the
creator has ready to post. The creator scans it to grab their kit; an audience
scans it to reach the creator.

What the page never does
------------------------
It never makes a merchant URL clickable, and never prints one in the clear. The
creator's tagged link reaches WhatsApp or Telegram as a **share intent** - the
URL percent-encoded inside a ``wa.me`` / ``t.me`` href - so no link on our page
is a clickable path to Amazon carrying somebody's tag. That is the same rule the
creator portal keeps (see ``qr.py``): the tag is theirs, and this site is not
theirs.

And it never posts. Automatic posting from a scan is not possible on WhatsApp or
Telegram without bot admin rights on that channel, so the creator's own app does
the sending: the buttons open the app with the link ready, and the creator taps
send. A WhatsApp Channel post is made inside the app for the same reason.
"""

from __future__ import annotations

import re
import sqlite3
from urllib.parse import quote

from . import config, creator_links, db, platform_accounts, qr

CODE_RE = creator_links.CODE_RE
MINT_ATTEMPTS = 8
MAX_DEALS = 3

CHANNEL_LABELS = {
    "telegram": "Telegram channel",
    "whatsapp_channel": "WhatsApp channel",
    "whatsapp_group": "WhatsApp group",
}


class ShareUnavailable(Exception):
    """The kit cannot be handed out yet, with a machine reason a page can print.

    ``no_public_url`` is the only one today: a QR needs an absolute address, and
    the hub only has one when the operator sets it.
    """

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


def base_url() -> str:
    """The public origin a scanned QR must reach, or empty when none is set."""
    configured = str(getattr(config, "PUBLIC_BASE_URL", "") or "").strip()
    if not configured:
        configured = str(getattr(config, "AFFILIATE_SHORT_LINK_BASE_URL", "") or "").strip()
    return configured.rstrip("/")


def page_path(code: str) -> str:
    return f"/s/{code}"


def page_url(code: str) -> str:
    """The exact string the QR encodes: our own page, absolute, or empty."""
    base = base_url()
    return f"{base}{page_path(code)}" if base else ""


def payload(code: str) -> str:
    """What a scan of this creator's QR reads. Kept separate so a test can assert it."""
    return page_url(code)


def ensure_code(creator_id: int) -> str:
    """The creator's one live share code, minted on first ask and then reused."""
    if not db.get_influencer(int(creator_id)):
        raise ValueError("unknown creator")
    live = db.live_creator_share(int(creator_id))
    if live:
        return str(live["code"])
    for _ in range(MINT_ATTEMPTS):
        code = creator_links.new_code()
        try:
            db.add_creator_share(code, int(creator_id))
            return code
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("could not mint a unique share code")


def revoke(code: str) -> bool:
    """Stop a printed code working. The creator keeps their links and earnings."""
    return db.revoke_creator_share(str(code or ""))


def creator_for(code: str) -> dict | None:
    """The creator a live share code belongs to, or None."""
    if not CODE_RE.fullmatch(str(code or "")):
        return None
    return db.get_creator_share(str(code))


def qr_svg(code: str, *, scale: int = qr.MODULE_SCALE) -> str:
    """The QR for this creator's page, inline. Empty when there is no address."""
    url = page_url(code)
    return qr.svg_for(url, scale=scale) if url else ""


def _join_url(channel: dict) -> str:
    """The URL that actually opens this destination, or empty when it has none.

    A Telegram channel is reachable through its invite link or its public
    @handle. A WhatsApp group or channel is reachable only through the invite
    link the operator saved; its JID is not something a phone can open.
    """
    platform = str(channel.get("platform") or "")
    invite = str(channel.get("invite_link") or "").strip()
    identifier = str(channel.get("identifier") or "").strip()
    if platform == "telegram":
        if invite.startswith("http"):
            return invite
        handle = identifier.lstrip("@").strip()
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", handle):
            return f"https://t.me/{handle}"
        return ""
    if platform in {"whatsapp_group", "whatsapp_channel"}:
        return invite if invite.startswith("http") else ""
    return ""


def channels(creator_id: int) -> tuple[list[dict], list[str]]:
    """The destinations this creator's page can open, and the ones still missing.

    The approval channel is never listed: it is the private preview, not
    something an audience is invited into. A destination that exists but is not
    live yet is reported back, so the page says "not live yet" instead of
    offering a button that leads nowhere.
    """
    opened: list[dict] = []
    waiting: list[str] = []
    seen: set[str] = set()
    for channel in db.list_channels(int(creator_id)):
        if str(channel.get("role") or "broadcast") == "approval":
            continue
        platform = str(channel.get("platform") or "")
        label = CHANNEL_LABELS.get(platform)
        if not label:
            continue
        url = _join_url(channel)
        if str(channel.get("status") or "") != "ready" or not url:
            waiting.append(label)
            continue
        if url in seen:
            continue
        seen.add(url)
        opened.append({
            "kind": platform,
            "label": label,
            "title": str(channel.get("title") or "").strip() or label,
            "url": url,
        })
    return opened, waiting


def chat_url(creator_id: int) -> str:
    """A WhatsApp chat with the creator, from the number their hub is linked to."""
    digits = ""
    for session in db.list_wa_sessions(int(creator_id)):
        digits = re.sub(r"\D", "", str(session.get("phone") or ""))
        if digits:
            break
    if not digits:
        row = db.get_influencer(int(creator_id)) or {}
        digits = re.sub(r"\D", "", str(row.get("phone_number") or ""))
    if len(digits) == 10:  # a bare Indian mobile number, as the hub stores it
        digits = f"91{digits}"
    return f"https://wa.me/{digits}" if len(digits) >= 11 else ""


def post_intents(url: str, caption: str = "", disclosure: str = "") -> dict:
    """The same message, ready to send, for each app the creator posts from.

    Both are the platforms' own share intents: the app opens with the text
    filled in and the creator picks the chat or channel and taps send. Nothing
    is sent from here, and no bot needs admin rights on anybody's channel.
    """
    text = str(caption or "").strip()
    if disclosure:
        text = f"{text}\n\n{disclosure}".strip() if text else str(disclosure)
    message = f"{text}\n{url}" if text else str(url)
    return {
        "telegram": f"https://t.me/share/url?url={quote(url, safe='')}"
                    f"&text={quote(text, safe='')}",
        "whatsapp": f"https://wa.me/?text={quote(message, safe='')}",
    }


def generic_url(code: str, target_url: str) -> str:
    """Our own click-attributed link for a non-Amazon deal, or the destination.

    ``creator_links.short_url`` returns a relative ``/g/<code>`` when no short
    domain is configured. A QR is scanned from a phone somewhere else, so a
    relative path would be useless in a share intent: it is made absolute
    against the public address when there is one, and dropped for the real
    destination when there is not - the same choice the pipeline makes.
    """
    short = creator_links.short_url(str(code))
    if short.startswith("/"):
        base = base_url()
        return f"{base}{short}" if base else str(target_url)
    return short or str(target_url)


def _merchant_label(network: str, target_url: str) -> str:
    if network == "amazon":
        return "Amazon"
    host = creator_links.merchant_of(target_url)
    name = host.split(".")[0] if host else ""
    return name[:1].upper() + name[1:] if name else "Deal"


def deals(creator_id: int, limit: int = MAX_DEALS) -> list[dict]:
    """The creator's newest links, each with its own tag already applied.

    A row is ready only when the link can be built with **their** account. A
    creator without their own Amazon tag gets a reason, never a link carrying
    ours - the same refusal the pipeline makes before it posts.
    """
    ready: list[dict] = []
    for row in db.creator_links_list(int(creator_id), limit=int(limit)):
        network = str(row.get("network") or "")
        target = str(row.get("target_url") or "")
        entry = {
            "code": str(row.get("code") or ""),
            "label": _merchant_label(network, target),
            "created_at": str(row.get("created_at") or ""),
            "ready": False,
            "reason": "",
            "telegram": "",
            "whatsapp": "",
            "shown": "",
        }
        try:
            if network == "amazon":
                url = platform_accounts.build(int(creator_id), "amazon", target)
                disclosure = platform_accounts.AMAZON_DISCLOSURE
            else:
                url = generic_url(entry["code"], target)
                disclosure = ""
        except platform_accounts.Refused as refusal:
            entry["reason"] = refusal.reason
            ready.append(entry)
            continue
        except platform_accounts.Manual:
            entry["reason"] = "manual_only"
            ready.append(entry)
            continue
        except Exception:  # noqa: BLE001 - one bad row must not empty the page
            entry["reason"] = "link_failed"
            ready.append(entry)
            continue
        entry.update({
            "ready": True,
            "disclosure": disclosure,
            "telegram": post_intents(url, "", disclosure)["telegram"],
            "whatsapp": post_intents(url, "", disclosure)["whatsapp"],
        })
        if network != "amazon":
            # A destination that is not an Amazon link may be shown as text.
            entry["shown"] = url
        ready.append(entry)
    return ready


def kit(creator_id: int) -> dict:
    """Everything the creator's QR card and their public page need."""
    creator_id = int(creator_id)
    creator = db.get_influencer(creator_id)
    if not creator:
        raise ValueError("unknown creator")
    code = ensure_code(creator_id)
    url = page_url(code)
    opened, waiting = channels(creator_id)
    return {
        "creator_id": creator_id,
        "name": str(creator.get("name") or ""),
        "code": code,
        "page_url": url,
        "ready": bool(url),
        "reason": "" if url else "no_public_url",
        "qr_svg": qr_svg(code) if url else "",
        "channels": opened,
        "waiting": waiting,
        "chat": chat_url(creator_id),
        "deals": deals(creator_id),
        "disclosure": platform_accounts.AMAZON_DISCLOSURE,
    }
