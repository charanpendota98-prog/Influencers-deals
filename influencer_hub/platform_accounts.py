"""Who may generate a link, for which platform, and what must accompany it.

The model changed after the platforms' own terms were read: a creator's Amazon
tag and Flipkart affid are THEIRS. Amazon forbids generating a tracking id under
our account for someone else, and Flipkart pays on the creator's own affid. So
there is no shared fallback here and no generated tag: a creator who has not
supplied their account gets a refusal, not a link that earns into the wrong
pocket.

Three other rules live in this file because they are properties of the platform,
not of the caller:

  * Amazon and Flipkart links are never shortened or redirected. The creator
    posts the full tagged URL, so the destination is visible before the click.
  * Every Amazon link travels with the disclosure sentence, verbatim.
  * Flipkart's influencer terms pay on Facebook, Instagram, Snapchat and YouTube
    only and state that Telegram promotion is prohibited, so a Flipkart link is
    refused for a channel of any other kind.

Platforms that only make links inside their own portal (Meesho, EarnKaro) are
marked manual: the hub tells the creator what to do and stores the link they
bring back. It never invents one.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from . import config, db, link_router

AMAZON_DISCLOSURE = "As an Amazon Associate I earn from qualifying purchases."
AMAZON_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{1,28}-21$")

PLATFORMS: dict[str, dict] = {
    "amazon": {
        "label": "Amazon",
        "generator": True,
        "redirect_allowed": False,
        "disclosure": AMAZON_DISCLOSURE,
        "channel_kinds": None,          # any channel we can post to
    },
    "flipkart": {
        "label": "Flipkart",
        "generator": True,
        "redirect_allowed": False,
        "disclosure": "",
        # Flipkart pays on these only, and forbids Telegram outright.
        "channel_kinds": {"facebook", "instagram", "snapchat", "youtube"},
    },
    "meesho": {
        "label": "Meesho",
        "generator": False,
        "redirect_allowed": False,
        "disclosure": "",
        "channel_kinds": None,
        "guidance": "Make the link in the Meesho creator portal, then paste it here. "
                    "Meesho links must sit inside content, not bare.",
    },
    "earnkaro": {
        "label": "EarnKaro",
        "generator": False,
        "redirect_allowed": False,
        "disclosure": "",
        "channel_kinds": None,
        "guidance": "Make the link in the EarnKaro portal, then paste it here.",
    },
}


class Refused(Exception):
    """No link may be generated, and the post must not go out.

    ``reason`` is a short machine token: ``no_account``, ``bad_amazon_tag``,
    ``channel_not_eligible``, ``not_a_product_url``, ``manual_only``.
    """

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


class Manual(Exception):
    """This platform only makes links in its own portal; guidance, not a link."""

    def __init__(self, guidance: str):
        super().__init__(guidance)
        self.guidance = guidance


def policy(platform: str) -> dict:
    return PLATFORMS.get(str(platform or "").strip().lower(), {})


def channel_kind(channel: dict) -> str:
    """The kind of destination a channel is, for the platform's rules."""
    platform = str((channel or {}).get("platform") or "").strip().lower()
    if platform in {"telegram", "whatsapp", "facebook", "instagram", "snapchat", "youtube"}:
        return platform
    return platform or "unknown"


def account_for(creator_id: int, platform: str) -> str:
    """The creator's own account on this platform, or a refusal.

    Never returns our own tag, and never invents one.
    """
    row = db.get_platform_account(int(creator_id), str(platform))
    ref = str((row or {}).get("account_ref") or "").strip()
    if ref:
        return ref
    if str(platform) == "amazon":
        # The creator's own tag may already live on their record (the column the
        # hub has always used). It counts only when it is really theirs: a tag
        # equal to our shared account is our tag, not theirs, and is refused.
        legacy = str(db.creator_amazon_tag(int(creator_id)) or "").strip()
        shared = str(getattr(config, "AMAZON_ASSOCIATE_TAG", "") or "").strip()
        if legacy and legacy != shared and AMAZON_TAG_RE.fullmatch(legacy):
            return legacy
    raise Refused("no_account", f"this creator has not supplied their {platform} account")


def resolved_amazon_tag(creator_id: int) -> str:
    """The tag a post for this creator will carry: theirs, or empty.

    The builder and the commission guard both ask this question, so they must
    get the same answer or a correct post is held as unverified.
    """
    try:
        return account_for(int(creator_id), "amazon")
    except Refused:
        return ""


def _with_params(url: str, params: dict[str, str]) -> str:
    parsed = urlparse(url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if key not in params]
    query.extend((key, value) for key, value in params.items() if value)
    return urlunparse(("https", parsed.netloc, parsed.path or "/", "", urlencode(query), ""))


def build(creator_id: int, platform: str, product_url: str, channel: dict | None = None) -> str:
    """The exact URL this creator may post for this product on this platform.

    Raises Refused when no link may be generated, Manual when the platform only
    makes links in its own portal.
    """
    platform = str(platform or "").strip().lower()
    rules = policy(platform)
    if not rules:
        raise Refused("manual_only", f"no link generator for {platform or 'this platform'}")

    if not rules.get("generator"):
        raise Manual(str(rules.get("guidance") or "Make this link in the platform's own portal."))

    kinds = rules.get("channel_kinds")
    if kinds is not None and channel is not None and channel_kind(channel) not in kinds:
        raise Refused(
            "channel_not_eligible",
            f"{rules['label']} pays on {', '.join(sorted(kinds))} only; "
            f"this channel is {channel_kind(channel)}",
        )

    if platform == "amazon":
        # A channel-level override is the creator's second account for that
        # channel, set by the operator. It is used only when it is a real
        # tracking id and is not our shared tag, which is the same test the
        # creator's own account has to pass.
        tag = account_for(creator_id, "amazon")
        if not AMAZON_TAG_RE.fullmatch(tag):
            raise Refused("bad_amazon_tag", f"{tag!r} is not an Amazon India tracking id (XXXXX-21)")
        if link_router.classify_url(product_url) != "amazon":
            raise Refused("not_a_product_url", "that URL is not an Amazon product page")
        url = link_router.apply_amazon_tag(product_url, tag)
        tags = [value for key, value in parse_qsl(urlparse(url).query, keep_blank_values=True)
                if key.casefold() == "tag"]
        if tags != [tag]:
            raise Refused("bad_amazon_tag", "the tagged URL did not keep exactly this tag")
        return url

    if platform == "flipkart":
        affid = account_for(creator_id, "flipkart")
        row = db.get_platform_account(creator_id, "flipkart") or {}
        extra = str(row.get("extra_ref") or "").strip()
        params = {"affid": affid}
        if extra:
            # The creator's own sub-id, carried through as affExtParam1.
            params["affExtParam1"] = extra
        if "flipkart.com" not in (urlparse(product_url).hostname or ""):
            raise Refused("not_a_product_url", "that URL is not a Flipkart product page")
        return _with_params(product_url, params)

    raise Refused("manual_only", f"no link generator for {platform}")


def ensure_disclosure(text: str, platform: str = "amazon") -> str:
    """Put the platform's disclosure beside a post that carries its links."""
    sentence = str(policy(platform).get("disclosure") or "")
    if not sentence:
        return text
    if sentence.casefold() in str(text or "").casefold():
        return text
    body = str(text or "").rstrip()
    return f"{body}\n\n{sentence}" if body else sentence


def may_redirect(platform: str) -> bool:
    """Whether a link on this platform may pass through our own redirect."""
    return bool(policy(platform).get("redirect_allowed"))


def summary(creator_id: int) -> list[dict]:
    """What this creator has supplied, per platform, for the operator screen."""
    accounts = {row["platform"]: row for row in db.list_platform_accounts(int(creator_id))}
    rows = []
    for platform, rules in PLATFORMS.items():
        account = accounts.get(platform, {})
        rows.append({
            "platform": platform,
            "label": rules["label"],
            "account": account.get("account_ref", ""),
            "extra": account.get("extra_ref", ""),
            "generator": bool(rules.get("generator")),
            "verified_at": account.get("verified_at", ""),
            "verified_note": account.get("verified_note", ""),
            "ready": bool(account.get("account_ref")) or not rules.get("generator"),
        })
    return rows
