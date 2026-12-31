"""One link per creator and product, and the click that proves who earned it.

The rule this module exists to keep:

    a click on a creator's link opens THAT creator's tagged destination -
    never another creator's, never the untagged original, never a different
    merchant than the one the deal named.

So the stored row holds the destination **untagged**. The creator's tag is read
from the creator record at click time, not baked into the post. A creator who
changes their Amazon tag next month keeps every link already posted, and a link
can never be quietly attributed to the wrong person by editing a message.

Codes are eight characters from an alphabet without look-alikes (no 0/O/1/l/I),
minted at random and collision-checked on insert. There is no counter, so there
is no ceiling to run out of.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from . import db, link_router

CODE_ALPHABET = "23456789abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"
CODE_LENGTH = 8
CODE_RE = re.compile(r"[%s]{%d}\Z" % (re.escape(CODE_ALPHABET), CODE_LENGTH))

NETWORKS = ("amazon", "generic")
SUBID_PARAM = "subid"
MINT_ATTEMPTS = 8


class LinkUnavailable(Exception):
    """A code that must not redirect: unknown, revoked, or failed its checks.

    ``reason`` is a short machine token the caller maps to a status code:
    ``unknown_code``, ``revoked``, ``merchant_changed``, ``no_own_tag``,
    ``bad_target``.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def new_code() -> str:
    """An opaque code that does not depend on any counter."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def merchant_of(url: str) -> str:
    """The host family a link belongs to, used to prove it never changes shop."""
    host = (urlparse(str(url or "")).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = [part for part in host.split(".") if part]
    if len(parts) < 2:
        return host
    return ".".join(parts[-2:])


def _clean_target(url: str) -> str:
    """A destination worth storing: https, a real host, no credentials."""
    text = str(url or "").strip()
    parsed = urlparse(text)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("a link target must be an https URL with a host")
    if parsed.username or parsed.password:
        raise ValueError("a link target must not carry credentials")
    return urlunparse(("https", parsed.netloc, parsed.path or "/", "", parsed.query, ""))


def mint(creator_id: int, network: str, target_url: str, channel_id: int = 0,
         sub_id: str = "") -> str:
    """Mint one code for one creator and one product. Returns the code."""
    if network not in NETWORKS:
        raise ValueError(f"unknown network {network!r}; expected one of {NETWORKS}")
    if not db.get_influencer(int(creator_id)):
        raise ValueError("unknown creator")
    target = _clean_target(target_url)
    if network == "amazon" and link_router.classify_url(target) != "amazon":
        raise ValueError("an amazon link must point at an Amazon URL")
    merchant = merchant_of(target)

    for _ in range(MINT_ATTEMPTS):
        code = new_code()
        try:
            db.add_creator_link(code, network, int(creator_id), int(channel_id or 0),
                                target, merchant, sub_id)
            return code
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("could not mint a unique link code")


def revoke(code: str) -> bool:
    """Stop a code resolving. The row, its clicks and its earnings history stay."""
    return db.revoke_creator_link(code)


def _with_sub_id(url: str, sub_id: str) -> str:
    """Set exactly one attribution sub-id on a non-Amazon affiliate URL."""
    parsed = urlparse(url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if key.casefold() != SUBID_PARAM]
    query.append((SUBID_PARAM, sub_id))
    return urlunparse(("https", parsed.netloc, parsed.path, "", urlencode(query), ""))


def destination_for(link: dict) -> str:
    """The exact URL this creator's click must open, or raise LinkUnavailable."""
    target = str(link.get("target_url") or "")
    if merchant_of(target) != str(link.get("merchant") or ""):
        raise LinkUnavailable("merchant_changed")

    creator_id = int(link.get("creator_id") or 0)
    if str(link.get("network")) == "amazon":
        tag = db.creator_amazon_tag(creator_id)
        if not link_router.amazon_tag_is_usable(tag):
            raise LinkUnavailable("no_own_tag")
        resolved = link_router.apply_amazon_tag(target, tag)
        tags = [value for key, value in parse_qsl(urlparse(resolved).query, keep_blank_values=True)
                if key.casefold() == "tag"]
        if len(tags) != 1 or tags[0] != tag:
            raise LinkUnavailable("bad_target")
        return resolved

    sub_id = str(link.get("sub_id") or "").strip() or f"c{creator_id}"
    # Only a plain shop page takes our sub-id. A URL that is already an
    # attributed wrapper (HYPD, LehLah, an EarnKaro short link) is left exactly
    # as the network issued it: rewriting it would break the attribution the
    # network signed, and the click is still recorded by the /g/ hop.
    if not link_router.is_known_merchant_host(target):
        return target
    if any(key.casefold() == SUBID_PARAM for key, _ in parse_qsl(urlparse(target).query, keep_blank_values=True)):
        return target
    return _with_sub_id(target, sub_id)


def resolve(code: str, *, device: str = "", referrer: str = "", record: bool = True) -> dict:
    """Resolve a code, writing the click before returning the destination."""
    if not CODE_RE.fullmatch(str(code or "")):
        raise LinkUnavailable("unknown_code")
    link = db.get_creator_link(code)
    if not link:
        raise LinkUnavailable("unknown_code")
    if link.get("revoked_at"):
        raise LinkUnavailable("revoked")

    url = destination_for(link)
    click_id = 0
    if record:
        click_id = db.record_link_click(
            code, int(link["creator_id"]), int(link.get("channel_id") or 0),
            device=device, referrer=referrer,
        )
    return {"url": url, "link": link, "click_id": click_id}


def coarse_device(user_agent: str) -> str:
    """One of phone, tablet, desktop. No user agent is stored anywhere."""
    text = str(user_agent or "").lower()
    if "ipad" in text or "tablet" in text:
        return "tablet"
    if any(word in text for word in ("iphone", "android", "mobile")):
        return "phone"
    return "desktop"


def mint_access(creator_id: int) -> str:
    """Mint the code a creator signs in with. Their own link, not a shared one."""
    if not db.get_influencer(int(creator_id)):
        raise ValueError("unknown creator")
    for _ in range(MINT_ATTEMPTS):
        code = new_code()
        try:
            db.add_creator_access(code, int(creator_id))
            return code
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("could not mint a unique sign-in code")


def access_url(code: str) -> str:
    """The link to hand a creator, under our own short domain when there is one."""
    from . import config

    base = str(config.AFFILIATE_SHORT_LINK_BASE_URL or "").rstrip("/")
    return f"{base}/c/{code}" if base else f"/c/{code}"


def short_url(code: str) -> str:
    """The link a post carries, under our own host when one is configured."""
    from . import config

    base = str(config.AFFILIATE_SHORT_LINK_BASE_URL or "").rstrip("/")
    return f"{base}/g/{code}" if base else f"/g/{code}"


def mint_or_reuse(creator_id: int, network: str, target_url: str,
                  channel_id: int = 0, sub_id: str = "") -> str:
    """One code per creator, channel and target. Retries never mint a second."""
    existing = db.find_creator_link(int(creator_id), int(channel_id or 0), _clean_target(target_url))
    if existing:
        return str(existing["code"])
    return mint(creator_id, network, target_url, channel_id=channel_id, sub_id=sub_id)


def audit_target(url: str) -> str | None:
    """What a click on our own /g/ link actually opens, for an audit to judge.

    Returns None for anything that is not one of our live creator links, so a
    foreign URL is never silently swapped for a friendly one.
    """
    from urllib.parse import urlparse as _urlparse

    parsed = _urlparse(str(url or ""))
    path = parsed.path or ""
    if not path.startswith("/g/"):
        return None
    code = path[3:].strip("/")
    if not CODE_RE.fullmatch(code):
        return None
    link = db.get_creator_link(code)
    if not link or link.get("revoked_at"):
        return None
    try:
        return destination_for(link)
    except LinkUnavailable:
        return None


def link_for_url(url: str) -> dict | None:
    """The stored link a /g/ URL points at, or None."""
    from urllib.parse import urlparse as _urlparse

    path = _urlparse(str(url or "")).path or ""
    if not path.startswith("/g/"):
        return None
    code = path[3:].strip("/")
    if not CODE_RE.fullmatch(code):
        return None
    return db.get_creator_link(code)
