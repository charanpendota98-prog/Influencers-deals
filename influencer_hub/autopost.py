"""Posting a curated deal into a creator's own Telegram channel, through our bot.

The lane, end to end:

  1. the creator adds our bot to their channel as an admin;
  2. the hub asks Telegram whether that bot may post there, and records the
     answer on the channel (``bot_state``) - "linked" only when it really may;
  3. the operator queues a deal picked from our own sources (``feed_items``);
  4. the dispatcher builds **that creator's** tagged link at post time and sends
     the deal through the Bot API;
  5. every attempt lands in ``posts``, which is both the record and the reason a
     second run cannot post the same deal to the same channel twice.

What this lane will not do:

  * post with our tag. The link is built by ``platform_accounts.build`` for this
    creator, and a creator without their own account is skipped by name, not
    posted with somebody else's id;
  * print or click a merchant URL on our own pages - the tagged link exists only
    inside the message that goes to their channel;
  * drop a creator silently. A channel that was never linked, or where the bot
    lost admin, is a named state on the creator's own page;
  * touch WhatsApp. A WhatsApp channel or group has no API, so there the creator
    still sends it themselves with the one-tap share from their QR page.
"""

from __future__ import annotations

import hashlib
import json
import logging
import urllib.parse
import urllib.request
from urllib.parse import urlparse

from . import config, db, link_router, platform_accounts

BOT_API = "https://api.telegram.org"
ADMIN_STATES = {"administrator", "creator"}
QUEUE_SCAN = 50

# What the creator's own page says. Never a number, never an order: a state and
# the one thing that unblocks it.
STATE_TEXT = {
    "ready": ("Your channel is connected",
              "Deals picked for you go into it automatically."),
    "paused": ("Posting is paused",
               "Your channel is connected, and the hub is not posting into it right now."),
    "not_linked": ("No Telegram channel connected yet",
                   "Add the hub's bot as an admin of your channel and it appears here."),
    "unchecked": ("Not checked yet",
                  "Add the hub's bot as an admin, then the hub can check that it may post."),
    "not_admin": ("The hub cannot post into your channel yet",
                  "Add the hub's bot as an admin with permission to post messages."),
    "no_bot": ("The hub's bot is not set up",
               "Ask the operator: the bot token is missing."),
    "error": ("The channel could not be checked",
              "Telegram did not answer. The hub will ask again."),
    "no_tag": ("Your own Amazon tag is missing",
               "Send your own tracking id and posting starts. The hub never posts with someone else's."),
}

# Telegram's own words when the bot has lost its place in a channel. The channel
# is marked so the creator's page says so instead of the next run failing quietly.
_LOST_ACCESS = ("not enough rights", "chat not found", "bot was kicked",
                "bot is not a member", "have no rights", "chat_write_forbidden")


class AutopostError(Exception):
    """The bot could not be asked. ``reason`` is a short machine token."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


def bot_token() -> str:
    return str(getattr(config, "BOT_TOKEN", "") or "").strip()


def bot_username() -> str:
    """The bot's @name without the @, for the instruction we show a creator."""
    return str(getattr(config, "BOT_USERNAME", "") or "").strip().lstrip("@")


def _default_poster(url: str, payload: dict) -> dict:
    data = urllib.parse.urlencode(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def call_bot(method: str, payload: dict, *, poster=None) -> dict:
    """One Bot API call. The token is in the URL, so it never reaches a log."""
    token = bot_token()
    if not token:
        raise AutopostError("no_bot_token", "BOT_TOKEN is not set")
    send = poster or _default_poster
    try:
        return send(f"{BOT_API}/bot{token}/{method}", dict(payload or {})) or {}
    except AutopostError:
        raise
    except Exception as error:  # noqa: BLE001 - the network's own words are the answer
        # Never echo the URL: it carries the token.
        raise AutopostError("bot_unreachable", f"Telegram did not answer ({type(error).__name__})")


def _answer_note(answer: dict) -> str:
    return str(answer.get("description") or answer.get("error_code") or "Telegram refused")[:200]


def check_channel(chat_ref: str, *, poster=None) -> dict:
    """Ask Telegram whether our bot may post in this channel, right now.

    Returns ``{"ok", "state", "note", "bot"}`` where state is one of ``linked``,
    ``not_admin``, ``not_linked``, ``no_bot``, ``error``. Only ``linked`` means a
    post will go out.
    """
    ref = str(chat_ref or "").strip()
    if not bot_token():
        return {"ok": False, "state": "no_bot", "note": "BOT_TOKEN is not set", "bot": bot_username()}
    if not ref:
        return {"ok": False, "state": "not_linked", "note": "no channel on record", "bot": bot_username()}
    try:
        me = call_bot("getMe", {}, poster=poster)
        if not me.get("ok"):
            return {"ok": False, "state": "no_bot", "note": _answer_note(me), "bot": bot_username()}
        bot_id = int(((me.get("result") or {}).get("id")) or 0)
        member = call_bot("getChatMember", {"chat_id": ref, "user_id": bot_id}, poster=poster)
    except AutopostError as error:
        return {"ok": False, "state": "error", "note": error.detail or error.reason,
                "bot": bot_username()}
    if not member.get("ok"):
        note = _answer_note(member)
        state = "not_linked" if "not found" in note.lower() else "error"
        return {"ok": False, "state": state, "note": note, "bot": bot_username()}

    result = member.get("result") or {}
    status = str(result.get("status") or "")
    if status in ADMIN_STATES:
        if status == "administrator" and result.get("can_post_messages") is False:
            return {"ok": False, "state": "not_admin",
                    "note": "the bot is an admin but may not post messages", "bot": bot_username()}
        return {"ok": True, "state": "linked", "note": f"bot is {status}", "bot": bot_username()}
    if status in {"left", "kicked"}:
        return {"ok": False, "state": "not_admin", "note": f"the bot is {status}", "bot": bot_username()}
    return {"ok": False, "state": "not_admin",
            "note": "the bot is in the channel but is not an admin", "bot": bot_username()}


def channel_for(creator_id: int) -> dict | None:
    """The creator's Telegram destination, ignoring the private approval channel."""
    for channel in db.list_channels(int(creator_id)):
        if str(channel.get("platform") or "") != "telegram":
            continue
        if str(channel.get("role") or "broadcast") == "approval":
            continue
        return channel
    return None


def link_channel(creator_id: int, channel_id: int, *, poster=None) -> dict:
    """Check the bot's rights in one channel and record the answer."""
    channel = db.get_channel_by_id(int(channel_id))
    if not channel or int(channel["influencer_id"]) != int(creator_id):
        raise ValueError("that channel does not belong to this creator")
    answer = check_channel(channel.get("identifier") or channel.get("invite_link") or "",
                           poster=poster)
    db.set_channel_bot_state(int(channel_id), answer["state"], answer["note"])
    return {**answer, "channel_id": int(channel_id)}


def state_for(creator_id: int) -> dict:
    """The one word that says whether this creator's channel receives deals."""
    creator = db.get_influencer(int(creator_id)) or {}
    channel = channel_for(int(creator_id))
    base = {
        "creator_id": int(creator_id),
        "name": str(creator.get("name") or ""),
        "channel": channel,
        "bot": bot_username(),
        "checked_at": str((channel or {}).get("bot_checked_at") or ""),
        "note": str((channel or {}).get("bot_note") or ""),
        "enabled": bool(creator.get("autopost_enabled")),
    }
    if not channel:
        return {**base, "state": "not_linked",
                "text": STATE_TEXT["not_linked"]}
    recorded = str(channel.get("bot_state") or "")
    if recorded != "linked":
        state = recorded if recorded in STATE_TEXT else "unchecked"
        return {**base, "state": state, "text": STATE_TEXT[state]}
    if not base["enabled"]:
        return {**base, "state": "paused", "text": STATE_TEXT["paused"]}
    if not platform_accounts.resolved_amazon_tag(int(creator_id)):
        return {**base, "state": "no_tag", "text": STATE_TEXT["no_tag"]}
    return {**base, "state": "ready", "text": STATE_TEXT["ready"]}


def deal_signature(deal_text: str) -> str:
    """One deal, one signature: the same offer queued twice is the same row."""
    cleaned = " ".join(str(deal_text or "").split()).strip().lower()
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:32]


def add_deal(deal_text: str, *, product_url: str = "", source_ref: str = "",
             created_by: str = "") -> dict:
    """Queue one curated deal. Returns the row, or the reason it was not queued."""
    text = str(deal_text or "").strip()
    if not text:
        return {"queued": False, "reason": "empty"}
    urls = link_router.find_urls(text)
    target = str(product_url or "").strip() or (urls[0] if urls else "")
    network = ""
    if target:
        kind = link_router.classify_url(target)
        host = (urlparse(target).hostname or "").lower()
        if kind == "amazon":
            network = "amazon"
        elif host.endswith("flipkart.com") or host.endswith("shopsy.com"):
            network = "flipkart"
        else:
            network = "other"
    item_id = db.add_feed_item(deal_signature(text), text, product_url=target,
                               network=network, source_ref=source_ref, created_by=created_by)
    if item_id is None:
        return {"queued": False, "reason": "already_queued"}
    return {"queued": True, "id": item_id, "network": network, "product_url": target}


def render_for(creator_id: int, deal_text: str) -> tuple[str, str]:
    """The exact message this creator's channel gets, or the reason there is none.

    Built at post time, so a tag changed this morning is on the post tonight. The
    merchant URL is replaced, not added to: after this the untagged link is not
    in the message at all, so there is nothing left to click that pays nobody.
    """
    text = str(deal_text or "")
    replaced = text
    amazon_seen = False
    try:
        for url in sorted(set(link_router.find_urls(text)), key=len, reverse=True):
            kind = link_router.classify_url(url)
            platform = ""
            if kind == "amazon":
                platform = "amazon"
            else:
                host = (urlparse(url).hostname or "").lower()
                if (host.endswith("flipkart.com") or host.endswith("shopsy.com")) \
                        and db.get_platform_account(int(creator_id), "flipkart"):
                    platform = "flipkart"
            if not platform:
                continue
            built = platform_accounts.build(int(creator_id), platform, url)
            replaced = replaced.replace(url, built)
            amazon_seen = amazon_seen or platform == "amazon"
    except platform_accounts.Refused as refusal:
        return "", refusal.reason
    except platform_accounts.Manual:
        return "", "manual_only"
    except Exception:  # noqa: BLE001 - a link we cannot build is a post we do not make
        return "", "link_failed"
    if amazon_seen:
        replaced = platform_accounts.ensure_disclosure(replaced, "amazon")
    return replaced, ""


def post_to(creator_id: int, channel: dict, item: dict, *, poster=None) -> dict:
    """Send one deal into one channel, and write down what happened."""
    text, refusal = render_for(int(creator_id), item["deal_text"])
    if refusal:
        db.record_post(int(creator_id), int(channel["id"]), item["deal_sig"],
                       status="skipped", error=f"skipped:{refusal}", deal_text=item["deal_text"])
        return {"status": "skipped", "reason": refusal}

    try:
        answer = call_bot("sendMessage", {
            "chat_id": str(channel.get("identifier") or ""),
            "text": text,
            "disable_web_page_preview": "false",
        }, poster=poster)
    except AutopostError as error:
        db.record_post(int(creator_id), int(channel["id"]), item["deal_sig"],
                       status="failed", error=error.reason, deal_text=text)
        return {"status": "failed", "reason": error.reason}

    if not answer.get("ok"):
        note = _answer_note(answer)
        if any(phrase in note.lower() for phrase in _LOST_ACCESS):
            db.set_channel_bot_state(int(channel["id"]), "not_admin", note)
        db.record_post(int(creator_id), int(channel["id"]), item["deal_sig"],
                       status="failed", error=note, deal_text=text)
        return {"status": "failed", "reason": note}

    db.record_post(int(creator_id), int(channel["id"]), item["deal_sig"],
                   status="posted", deal_text=text)
    message_id = (answer.get("result") or {}).get("message_id")
    return {"status": "posted", "message_id": message_id}


def run(limit: int = 1, *, poster=None, creator_id: int | None = None) -> dict:
    """One pass of the lane: at most ``limit`` deals per channel, in queue order."""
    summary = {"posted": 0, "skipped": 0, "failed": 0, "creators": 0, "detail": []}
    if not bot_token():
        return {**summary, "reason": "no_bot_token"}
    items = db.list_feed_items(limit=QUEUE_SCAN)
    if not items:
        return {**summary, "reason": "empty_feed"}

    for creator in db.list_influencers(active_only=True):
        cid = int(creator["id"])
        if creator_id is not None and cid != int(creator_id):
            continue
        state = state_for(cid)
        if state["state"] != "ready":
            summary["detail"].append({"creator": state["name"], "state": state["state"]})
            continue
        channel = state["channel"]
        window = str(channel.get("posting_schedule") or creator.get("posting_schedule") or "")
        if not link_router.is_time_in_schedule(window):
            summary["detail"].append({"creator": state["name"], "state": "outside_window"})
            continue
        summary["creators"] += 1
        sent = 0
        for item in items:
            if sent >= int(limit):
                break
            if db.already_posted(cid, int(channel["id"]), item["deal_sig"]):
                continue
            outcome = post_to(cid, channel, item, poster=poster)
            summary[outcome["status"]] = summary.get(outcome["status"], 0) + 1
            summary["detail"].append({
                "creator": state["name"], "deal": item["deal_sig"][:8],
                "status": outcome["status"], "reason": outcome.get("reason", ""),
            })
            if outcome["status"] == "posted":
                sent += 1
    logging.getLogger(__name__).info("autopost run: %s", {k: summary[k] for k in
                                                          ("posted", "skipped", "failed", "creators")})
    return summary
