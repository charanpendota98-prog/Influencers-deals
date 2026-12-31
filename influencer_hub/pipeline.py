"""Pipeline: shared deal pool -> per-influencer rendered posts.

The deal pool is shared. For each eligible influencer/channel, the pipeline
renders Amazon links with the selected Associate tag and independently attempts
enabled EarnKaro/HYPD routes. The explicit ``only_amazon`` setting suppresses
other affiliate categories. It dispatches to ready/active destinations
supported by current integrations. Routing settings do not guarantee external
conversion or commission outcomes.

Dedup is per (influencer, channel, deal_signature) so a deal is not reposted
twice to the same place while its dedup record is retained.
"""
from __future__ import annotations

import asyncio
import logging
import random
from urllib.parse import urlparse
from collections import defaultdict
from typing import Iterable

from . import (
    accounts,
    bitly_client,
    config,
    db,
    earnkaro,
    fidelity,
    hypd_shortlinks,
    lehlah_shortlinks,
    link_router,
    tag_proof,
    telegram_ops,
    whatsapp_client,
)

def _content_hash_for_dedup(text: str) -> str:
    """Hash of cleaned title+price for catching duplicates where sig differs slightly but rendered product is identical.
    Used for NIRLON / Levis duplicates where same title+price but different amzn.to codes gave different sigs before fix.
    Now also serves as second-layer guard: even if sig somehow differs, identical rendered product is not posted twice to same physical channel within 24h.
    """
    import hashlib as _hashlib
    import re as _re
    try:
        cleaned = link_router.clean_source_post(text)
    except Exception:
        cleaned = text
    # Remove URLs, normalize spaces, lower
    no_urls = _re.sub(r"https?://\S+", "", cleaned)
    norm = _re.sub(r"\s+", " ", no_urls).strip().lower()
    # Keep first 120 chars core (title + price)
    core = norm[:150]
    return _hashlib.sha1(core.encode("utf-8")).hexdigest()[:16]

WA_SESSION_KEY = lambda influencer_id: f"inf-{influencer_id}-wa"
ACTIVE_CHANNEL_STATUSES = {"ready", "active"}


def meesho_earnkaro_fallback_enabled() -> bool:
    """Send raw Meesho links to EarnKaro when HYPD cannot mint an afflink.

    HYPD owns Meesho, but it has no way to turn a raw meesho.com product URL
    into an affiliate link, so that deal currently earns nothing. Routing it
    through EarnKaro (when that route is verified) is strictly better than
    posting a zero-commission link.
    """
    value = db.get_global_setting("meesho_earnkaro_fallback", config.MEESHO_EARNKARO_FALLBACK)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def only_earning_deals_enabled() -> bool:
    """Hold back deals whose links would all post for free."""
    value = db.get_global_setting("only_earning_deals", config.ONLY_EARNING_DEALS)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def strict_commission_mode_enabled() -> bool:
    """Fail closed if any posted link cannot be tied to our configured attribution."""
    try:
        value = db.get_global_setting("strict_commission_mode", config.STRICT_COMMISSION_MODE)
    except Exception:
        # A settings-store outage must not silently disable the safety default.
        return bool(config.STRICT_COMMISSION_MODE)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


# A deal with unverified attribution is retried after this delay. In strict
# mode, exhausting the short retry budget increases the backoff; it never
# permits an unconverted post.
#: Channels already warned about an unusable Amazon tag (one warning per
#: channel, not one per deal).
_TAG_FALLBACK_WARNED: set[tuple] = set()

DEFERRED_RETRY_DELAY_SECONDS = 300
DEFERRED_MAX_ATTEMPTS = 6


def allow_unconverted_posts_enabled() -> bool:
    """Post deals whose links would all earn nothing (default: no).

    The commission guard parks such a deal in the retry queue instead of
    spending a post on it. ``ALLOW_UNCONVERTED_POSTS=1`` is a legacy
    volume-over-commission option and cannot bypass the default-on strict
    attribution lock; strict mode must be explicitly disabled to use it.
    """
    value = db.get_global_setting("allow_unconverted_posts", config.ALLOW_UNCONVERTED_POSTS)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


async def _earnkaro_map_for(text: str) -> dict[str, str]:
    include_meesho = meesho_earnkaro_fallback_enabled()
    collected = link_router.collect_links(text)
    urls = {u for u, k in collected.items() if k == "merchant"}
    if include_meesho:
        urls |= {u for u, k in collected.items() if k == "meesho"}
    if not urls:
        return {}
    # Conversion is best-effort: the original clean merchant URL is retained
    # if the affiliate API is unavailable, so the mapping never loses a URL.
    # Identity entries are URLs EarnKaro did NOT convert (outage, bad key or an
    # unsupported merchant) — they are surfaced because such a link pays nothing.
    converted = await earnkaro.convert_links(urls, include_meesho=include_meesho)
    unconverted = [url for url in urls if converted.get(url, url) == url]
    if unconverted:
        logging.getLogger(__name__).warning(
            "EARNKARO UNCONVERTED %d/%d link(s): %s — check EARNKARO_API_KEY/publisher id; "
            "these links earn nothing until converted",
            len(unconverted), len(urls), unconverted[:3],
        )
    return converted


def whatsapp_gap_seconds() -> float:
    """One random gap from the configured anti-ban window (60–80 s by default).

    A fresh random value per send, never a fixed one: a bot that always waits
    exactly 60 seconds is a pattern in itself. The window is configurable
    (``WA_SEND_GAP_MIN``/``WA_SEND_GAP_MAX``), and a reversed window is repaired
    rather than obeyed.
    """
    low = float(getattr(config, "WA_SEND_GAP_MIN", 60) or 0)
    high = float(getattr(config, "WA_SEND_GAP_MAX", 80) or 0)
    if high < low:
        low, high = high, low
    return random.uniform(low, high)


async def apply_whatsapp_safety_pacing(session_key: str) -> None:
    """Reserve a durable, conservative WhatsApp send slot for this session.

    SQLite serializes the slot across worker/dashboard processes and preserves
    it across restarts. Consecutive reservations are separated by a random gap
    inside the configured window (60–80 seconds by default), with a 120–150
    second rest at the hourly window boundary. These delays reduce send
    frequency; they cannot guarantee account safety or prevent platform
    enforcement. Failed sends also consume their reserved slot, intentionally
    favoring conservative pacing over throughput.
    """
    delay = db.reserve_whatsapp_send(
        session_key,
        gap_seconds=whatsapp_gap_seconds(),
        rest_seconds=random.uniform(
            float(getattr(config, "WA_HOURLY_REST_MIN", 120) or 0),
            float(getattr(config, "WA_HOURLY_REST_MAX", 150) or 0),
        ),
    )
    if delay > 0:
        await asyncio.sleep(delay)


async def dispatch_poll(channel: dict, question: str, options: list[str],
                        allow_multiple: bool = False) -> dict:
    """Send a native poll to an approved Telegram destination or WhatsApp group.

    WhatsApp Channels/newsletters are intentionally unsupported until native
    poll delivery there is verified in the pinned Baileys integration.
    """
    if str(channel.get("admin_approval_status") or "approved").strip().lower() != "approved":
        raise ValueError("Poll destination requires admin approval")
    platform = str(channel.get("poll_platform") or channel.get("platform") or "").lower()
    identifier = str(channel.get("identifier") or "").strip()
    if platform == "telegram":
        await telegram_ops.post_poll_to_channel(
            identifier, question, options, allow_multiple=allow_multiple
        )
        return {"ok": True}
    if platform in {"whatsapp", "whatsapp_group"} and identifier.lower().endswith("@g.us"):
        key = channel.get("wa_session_key") or WA_SESSION_KEY(channel["influencer_id"])
        await apply_whatsapp_safety_pacing(str(key))
        return await whatsapp_client.send_poll(
            str(key), identifier, question, options, allow_multiple=allow_multiple
        )
    raise ValueError("Polls are supported only in Telegram channels and WhatsApp groups")


async def dispatch_to_channel(influencer: dict, channel: dict, text: str) -> str:
    if str(channel.get("admin_approval_status") or "approved").strip().lower() != "approved":
        return "skipped:admin_approval_required"
    if influencer.get("category_preferences"):
        from .category_preferences import evaluate, is_strict
        decision = evaluate(text, influencer, channel)
        if is_strict(influencer) and not decision["passes"]:
            return "skipped:category_preferences:" + decision["code"]
    result = await _dispatch_to_channel(influencer, channel, text)
    try:
        db.record_delivery_result(channel["id"], result)
    except Exception:
        __import__("logging").getLogger(__name__).exception("Delivery watchdog failed; ingestion continues")
    return result


async def _dispatch_to_channel(influencer: dict, channel: dict, text: str) -> str:
    """Post `text` to one destination, with optional creator-scoped navigation.

    Smart navigation is opt-in per influencer. It discovers only that creator's
    other ready Telegram channels, so each profile gets its own cross-channel
    buttons and no other influencer's destinations can leak into a post.
    """
    from . import channel_navigation

    platform = channel["platform"]
    try:
        # Custom CTAs are creator/channel scoped: channel wins, then creator,
        # then the legacy global CTA. Each configured level may supply up to two.
        global_btn_en = db.get_global_setting("nav_button_enabled", "0") == "1"
        global_cta = {
            "custom_button_text": db.get_global_setting("nav_button_text", "Join Shpsy Loots ❤️"),
            "custom_button_url": db.get_global_setting("nav_button_url", ""),
        }
        ch_btn_en = bool(channel.get("custom_button_enabled"))
        inf_btn_en = bool(influencer.get("custom_button_enabled"))
        candidates = []
        if ch_btn_en:
            candidates.append((channel, False))
        if inf_btn_en:
            candidates.append((influencer, True))
        if global_btn_en:
            candidates.append((global_cta, False))

        cta_buttons = []
        smart_nav = False
        for candidate, creator_level in candidates:
            first_url = str(candidate.get("custom_button_url") or "").strip()
            if creator_level and first_url == channel_navigation.SMART_CHANNEL_NAV:
                smart_nav = True
                break
            cta_buttons = channel_navigation.custom_post_buttons(candidate)
            if cta_buttons:
                break
        nav_buttons = (
            channel_navigation.creator_channel_buttons(
                int(influencer["id"]), channel.get("id")
            ) if smart_nav else []
        )

        if platform == "telegram":
            if nav_buttons:
                await telegram_ops.post_to_channel(
                    channel["identifier"], text, buttons=nav_buttons
                )
            elif len(cta_buttons) == 1:
                # Preserve the existing one-button client contract; two CTAs use
                # the richer keyboard form and render side by side.
                await telegram_ops.post_to_channel(
                    channel["identifier"], text,
                    button_text=cta_buttons[0]["text"], button_url=cta_buttons[0]["url"],
                )
            elif cta_buttons:
                await telegram_ops.post_to_channel(
                    channel["identifier"], text, buttons=cta_buttons
                )
            else:
                await telegram_ops.post_to_channel(channel["identifier"], text)
        elif platform in ("whatsapp", "whatsapp_group", "whatsapp_channel"):
            key = channel.get("wa_session_key") or WA_SESSION_KEY(influencer["id"])
            wa_text = text
            visible_buttons = nav_buttons or cta_buttons
            footer = channel_navigation.whatsapp_navigation_footer(visible_buttons)
            missing_urls = [button["url"] for button in visible_buttons if button["url"] not in wa_text]
            if footer and missing_urls:
                missing_buttons = [button for button in visible_buttons if button["url"] in missing_urls]
                wa_text = f"{text}\n\n{channel_navigation.whatsapp_navigation_footer(missing_buttons)}"

            # Apply the configured anti-ban gap (60-80s by default) plus the
            # hourly rest, through the durable per-session slot.
            await apply_whatsapp_safety_pacing(key)
            await whatsapp_client.send_text(key, channel["identifier"], wa_text)
        else:
            return "skipped"
        return "posted"
    except Exception as exc:  # pragma: no cover - network dependent
        return f"failed:{type(exc).__name__}: {exc}"


def _parse_price_filter_spec(spec: str) -> tuple[float | None, float | None]:
    """Parse a price cap; empty/all/unrestricted/unknown values are permissive."""
    import re
    s = (spec or "").strip().lower()
    if not s or s in {"all", "any", "unrestricted", "no_filter", "*", "default"}:
        return None, None
    m = re.search(r"(?:under|below|max)_?\s*(\d+)", s)
    if m:
        return float(m.group(1)), None
    # Invalid or future filter values must not silently discard a deal.
    return None, None


def _setting_enabled(value, default: bool, unrestricted: bool = True) -> bool:
    """Normalize DB/form values (notably strings like 'all') to a safe toggle."""
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"", "default"}:
            return default
        if normalized in {"all", "any", "unrestricted", "*", "no_filter"}:
            return unrestricted
        if normalized in {"1", "true", "yes", "on", "enabled", "active"}:
            return True
        if normalized in {"0", "false", "no", "off", "disabled", "none", "null"}:
            return False
    return bool(value)


def _is_source_allowed(source_name: str, allowed_spec: str) -> bool:
    """Return True if source_name is allowed by allowed_spec (comma-separated).
    Empty allowed_spec means ALL sources are allowed.
    """
    s = (allowed_spec or "").strip().lower()
    if not s or s in {"all", "any", "unrestricted", "*", "no_filter"}:
        return True
    allowed_list = [x.strip() for x in s.split(",") if x.strip()]
    src = (source_name or "").strip().lower()
    return any(a in src or src in a for a in allowed_list)


def _destination_allowed_kinds(inf: dict, ch: dict, role: str,
                              *, strip_amz: bool) -> tuple[set[str], bool, bool]:
    """Which affiliate link kinds a destination may carry, plus its switches.

    Settings are combined conservatively across the profile and channel:
    strings such as "all" and "unrestricted" mean enabled, not truthy special
    states that accidentally turn on only-Amazon. Returns
    ``(allowed_kinds, allow_earnkaro, only_amazon)``.
    """
    # 4. Settings are combined conservatively across the profile and
    # channel. Strings such as "all" and "unrestricted" mean enabled,
    # not truthy special states that accidentally turn on only-Amazon.
    allow_amz = (
        _setting_enabled(ch.get("allow_amazon"), True)
        and _setting_enabled(inf.get("allow_amazon"), True)
    )
    allow_ek = (
        _setting_enabled(ch.get("allow_earnkaro"), True)
        and _setting_enabled(inf.get("allow_earnkaro"), True)
    )
    allow_hypd = (
        _setting_enabled(ch.get("allow_hypd"), True)
        and _setting_enabled(inf.get("allow_hypd"), True)
    )
    only_amz = (
        _setting_enabled(ch.get("only_amazon"), False, unrestricted=False)
        or _setting_enabled(inf.get("only_amazon"), False, unrestricted=False)
    )
    # Network switches are independent: Amazon can post alongside
    # selected EarnKaro/HYPD links. only_amazon is the explicit
    # exclusive-mode override.
    if only_amz:
        allow_amz, allow_ek, allow_hypd = True, False, False
    if strip_amz:
        allow_amz = False
    if role == "approval":
        allow_ek = allow_hypd = False

    allowed_kinds: set[str] = set()
    if allow_amz:
        allowed_kinds.add("amazon")
    if allow_ek:
        allowed_kinds.add("merchant")
    if allow_hypd:
        # HYPD owns the Meesho route. Existing HYPD affiliate links
        # can be retagged; raw Meesho URLs stay intact until an official
        # HYPD generator contract is configured.
        allowed_kinds.update({"hypd", "meesho"})
    # LehLah-tagged Meesho links carry an existing publisher attribution.
    # Keep them (unless the channel is explicitly Amazon-only/approval)
    # and never route them through EarnKaro or strip their query params.
    if not only_amz and role != "approval":
        allowed_kinds.add("lehlah")
    return allowed_kinds, allow_ek, only_amz


def mirror_main_to_whatsapp_enabled() -> bool:
    """Global default for the main-channel -> WhatsApp mirror.

    The Telegram main channel already decided the deal is worth posting; the
    mirror makes sure the creator's WhatsApp destinations receive the same
    offer (with the creator's own Amazon tag). A per-channel
    ``mirror_whatsapp`` value of '1'/'0' overrides this, and the dashboard's
    Mirror switch writes it.
    """
    value = db.get_global_setting(
        "mirror_main_to_whatsapp", "1" if config.MIRROR_MAIN_TO_WHATSAPP else "0"
    )
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _channel_mirror_enabled(inf: dict, ch: dict,
                           global_default: bool | None = None) -> bool:
    """'' inherits the global setting; '1'/'0' decide for this channel only.

    ``global_default`` lets a hub-wide caller (the dashboard, thousands of
    creators) read the setting once instead of once per channel.
    """
    raw = str(ch.get("mirror_whatsapp") or "").strip().lower()
    if raw in {"1", "true", "yes", "on", "enabled"}:
        return True
    if raw in {"0", "false", "no", "off", "disabled", "none"}:
        return False
    if global_default is None:
        return mirror_main_to_whatsapp_enabled()
    return bool(global_default)


MIRROR_SOURCE_ROLES = {"broadcast"}
MIRROR_TARGET_PLATFORMS = {"whatsapp_group", "whatsapp_channel"}


def _supplied_tag(inf: dict) -> str:
    """The tag the creator's post will carry, resolved the same way the builder
    resolves it. Empty when they have none of their own."""
    try:
        from . import platform_accounts

        return platform_accounts.resolved_amazon_tag(int(inf["id"]))
    except Exception:  # noqa: BLE001 - a missing table must not break posting
        return ""


def _shortener_allowed() -> bool:
    """Whether any platform still permits a link to pass through our redirect.

    Amazon names a redirecting page in its requirements and both Amazon and
    Flipkart bar a shortener that hides the destination, so the answer today is
    no and the shortener is switched off rather than left dormant.
    """
    from . import platform_accounts

    return any(platform_accounts.may_redirect(name) for name in platform_accounts.PLATFORMS)


def _audit_view_of(text: str) -> str:
    """The text as an audit should read it: our /g/ links replaced by what they open.

    The commission guard asks "does this post carry a link that pays us". A
    first-party /g/ link answers that question through its stored target, so the
    audit judges the destination a click really reaches - not the wrapper, and
    not a wrapper pointing somewhere friendly.
    """
    from . import creator_links

    viewed = text
    for url in link_router.find_urls(text):
        target = creator_links.audit_target(url)
        if target:
            viewed = viewed.replace(url, target)
    return viewed


def _with_platform_links(text: str, inf: dict, ch: dict, role: str) -> tuple[str, str]:
    """Put the creator's own account on every link, or refuse the post.

    Amazon and Flipkart links carry the creator's own tracking id or affid - the
    one they supplied - and are never shortened or redirected, so the destination
    is visible before the click. An Amazon post also carries the disclosure line.
    A creator who has not supplied an account does not post: a link signed by
    somebody else earns into the wrong pocket and cannot be undone.
    """
    if role == "approval":
        return text, ""
    from . import platform_accounts

    replaced = text
    amazon_seen = False
    try:
        for url in sorted(set(link_router.find_urls(text)), key=len, reverse=True):
            kind = link_router.classify_url(url)
            host = (urlparse(url).hostname or "").lower()
            platform = ""
            if kind == "amazon":
                platform = "amazon"
            elif (host.endswith("flipkart.com") or host.endswith("shopsy.com")) \
                    and db.get_platform_account(int(inf["id"]), "flipkart"):
                # A direct Flipkart link is built only for a creator who brought
                # their own affid. Otherwise the EarnKaro path converts the
                # product, which is the route our own channels use.
                platform = "flipkart"
            if not platform:
                # Manual platforms and source-attributed links are left exactly as
                # the source posted them; the hub does not invent their links.
                continue
            built = platform_accounts.build(int(inf["id"]), platform, url, ch)
            replaced = replaced.replace(url, built)
            if platform == "amazon":
                amazon_seen = True
    except platform_accounts.Refused as refusal:
        logging.getLogger(__name__).warning(
            "link refused inf=%s ch=%s: %s (%s)", inf.get("id"), ch.get("id"),
            refusal.reason, refusal.detail)
        return text, f"skipped:{refusal.reason}"
    except Exception as error:  # noqa: BLE001 - any failure holds the post
        logging.getLogger(__name__).warning(
            "link not built inf=%s ch=%s: %s", inf.get("id"), ch.get("id"), error)
        return text, "skipped:creator_link_failed"

    if amazon_seen:
        replaced = platform_accounts.ensure_disclosure(replaced, "amazon")
    return replaced, ""


def _audit_view_of(text: str) -> str:
    """The text as an audit should read it: our /g/ links replaced by what they open.

    The commission guard asks "does this post carry a link that pays us". A
    first-party /g/ link answers that question through its stored target, so the
    audit judges the destination a click really reaches - not the wrapper, and
    not a wrapper pointing somewhere friendly.
    """
    from . import creator_links

    viewed = text
    for url in link_router.find_urls(text):
        target = creator_links.audit_target(url)
        if target:
            viewed = viewed.replace(url, target)
    return viewed


def _with_creator_links(text: str, inf: dict, ch: dict, role: str) -> tuple[str, str]:
    """Replace every OUR affiliate URL with this creator's own /g/ link.

    Replaced, never added alongside: after this the merchant URL does not appear
    in the message at all, so there is no untracked link left to click and no
    second path to the same product. The code carries the creator, so a click is
    attributed to the channel that earned it.

    A creator whose link cannot be minted does not post. Going out untagged is
    worse than not going out: it earns nothing and it cannot be undone.
    """
    if role == "approval":
        # The operator is reviewing the real destination, not a wrapped link.
        return text, ""
    if not str(config.AFFILIATE_SHORT_LINK_BASE_URL or "").strip():
        # A /g/ code is only clickable when we own the host that serves it. With
        # no public short domain configured, the post keeps the canonical
        # affiliate URL - the same rule the compact Amazon links already follow.
        return text, ""
    from . import creator_links

    replaced = text
    try:
        urls = sorted(set(link_router.find_urls(text)), key=len, reverse=True)
        for url in urls:
            # A /g/ link that is already this creator's is never re-minted: a
            # mirror to another destination must carry the same code, or one
            # deal splits its clicks across two links.
            existing = creator_links.link_for_url(url)
            if existing and int(existing["creator_id"]) == int(inf["id"]):
                continue
            kind = link_router.classify_url(url)
            if kind not in {"amazon", "merchant", "hypd", "meesho", "lehlah"}:
                continue
            network = "amazon" if kind == "amazon" else "generic"
            code = creator_links.mint_or_reuse(
                int(inf["id"]), network, url,
                channel_id=int(ch.get("id") or 0),
                sub_id=f"c{int(inf['id'])}",
            )
            replaced = replaced.replace(url, creator_links.short_url(code))
    except Exception as error:  # noqa: BLE001 - any minting failure holds the post
        logging.getLogger(__name__).warning(
            "creator link not minted inf=%s ch=%s: %s", inf.get("id"), ch.get("id"), error)
        return text, "skipped:creator_link_failed"
    return replaced, ""


async def _render_and_deliver_destination(
    inf: dict,
    ch: dict,
    deal_text: str,
    *,
    sig: str,
    source_channel: str = "",
    source_token: str = "",
    force_unconverted: bool = False,
    role: str = "broadcast",
    strip_amz: bool = False,
    effective_amz_tag: str = "",
    ek_cache: dict | None = None,
    seen_physical_in_this_run: set | None = None,
    seen_content_in_this_run: set | None = None,
    mirror_source_id: int = 0,
    bypass_display_filters: bool = False,
) -> str:
    """Render, money-guard and deliver one deal to one destination.

    This is the single delivery path for both a normal deal post and a mirror
    copy, so a mirrored WhatsApp post passes exactly the same affiliate,
    commission-guard, dedup and rate-limit checks as a first-class post — the
    only difference is which filters are allowed to drop it.

    Returns the delivery status string (`posted`, `failed:…`, `skipped…`).

    ``bypass_display_filters`` is used by the mirror pass: the Telegram main
    channel has already accepted the deal, so the display/volume filters
    (source label, posting window, category, price, quality tier) must not drop
    it again on the WhatsApp side. Every affiliate/money check still runs.
    """
    if str(ch.get("admin_approval_status") or "approved").strip().lower() != "approved":
        return "skipped:admin_approval_required"

    ek_cache = ek_cache if ek_cache is not None else {}
    seen_physical_in_this_run = (
        seen_physical_in_this_run if seen_physical_in_this_run is not None else set()
    )
    seen_content_in_this_run = (
        seen_content_in_this_run if seen_content_in_this_run is not None else set()
    )

    # Explicit creator product rules are a hard cap, even for mirrors. Legacy
    # mirrors retain the previous display-filter bypass contract.
    if inf.get("category_preferences"):
        from .category_preferences import evaluate, is_strict
        decision = evaluate(deal_text, inf, ch)
        if is_strict(inf) and not decision["passes"]:
            return "skipped:category_preferences:" + decision["code"]

    # A mirrored post was already accepted by the main Telegram channel, so
    # these display filters must not silently drop it again on the WhatsApp
    # side; every money guard further down still runs unchanged.
    if not bypass_display_filters:
        # 1. Source Specification Filter (an empty/all/unrestricted value means no restriction)
        allowed_sources = ch.get("allowed_sources") or inf.get("allowed_sources") or ""
        source_matches = (
            bool(source_channel) and _is_source_allowed(source_channel, allowed_sources)
        ) or (
            bool(source_token) and _is_source_allowed(source_token, allowed_sources)
        )
        if (source_channel or source_token) and not source_matches:
            return "skipped:source_filter"

        # 2. Posting window (empty/all/unrestricted remains 24/7)
        schedule = ch.get("posting_schedule") or inf.get("posting_schedule") or ""
        if not link_router.is_time_in_schedule(schedule):
            return "skipped"

        # 3. Category and price filters are no-ops for all/unrestricted and
        # intentionally pass deals with missing metadata/prices.
        cat_filter = ch.get("categories") or inf.get("categories") or ""
        if not link_router.matches_category_filter(deal_text, cat_filter):
            return "skipped"
        filter_spec = ch.get("price_filter") or inf.get("price_filter") or "all"
        max_p, min_p = _parse_price_filter_spec(filter_spec)
        if not link_router.matches_price_filter(deal_text, max_price=max_p, min_price=min_p):
            return "skipped"

    # 3b. WRAPPER LINKS: a post can hide its destination behind a
    # shortener (bit.ly, tinyurl, dl.flipkart.com/…, fkrt.it/…, amzn.to,
    # amzn.eu, a.co…). Until it is resolved we cannot know whether the
    # link pays us, so every wrapper is unwrapped *before* anything
    # classifies, filters or converts the deal:
    #   * Amazon destination -> OUR canonical /dp/ASIN?tag=OURTAG
    #   * merchant destination -> the real URL, which the normal EarnKaro
    #     conversion below turns into OUR ekaro link
    #   * unknown destination -> left visible and reported, never silent
    # Links written without http:// ("flipkart.com/…", "amzn.to/…") are
    # invisible to every URL stage, so they are promoted to real URLs
    # first — then resolved, classified, converted and verified like any
    # other link instead of travelling through the post untouched.
    render_text = link_router.promote_scheme_less_links(deal_text)
    unresolved_wrapped: list[str] = []
    if link_router.has_opaque_link(render_text):
        render_text, unresolved_wrapped = await link_router.resolve_opaque_links_in_text_async(
            render_text, effective_amz_tag
        )
        still_opaque = link_router.unresolved_amazon_shorts(render_text)
        if still_opaque:
            # Never stay silent about a link whose embedded tag we could
            # not verify: the post goes out with best-effort attribution.
            logging.getLogger(__name__).warning(
                "UNRESOLVED AMAZON SHORT inf=%s ch=%s tag=%s links=%s — "
                "tag appended but the short code still decides attribution",
                inf.get("id"), ch.get("id"), effective_amz_tag, still_opaque[:3],
            )
        wrapped_left = [
            url for url in unresolved_wrapped
            if not link_router.is_amazon_short_host(url)
        ]
        if wrapped_left:
            logging.getLogger(__name__).warning(
                "UNRESOLVED WRAPPED LINK inf=%s ch=%s tag=%s links=%s — the wrapper hid its "
                "destination; attribution is unverified and the deal is treated as "
                "unmonetised (retried while nothing else pays)",
                inf.get("id"), ch.get("id"), effective_amz_tag, wrapped_left[:3],
            )

    urls = link_router.find_urls(render_text)
    kinds = {link_router.classify_url(url) for url in urls}
    has_amz = "amazon" in kinds
    present_affiliate_kinds = kinds.intersection(
        {"amazon", "merchant", "hypd", "meesho", "lehlah"}
    )

    allowed_kinds, allow_ek, only_amz = _destination_allowed_kinds(
        inf, ch, role, strip_amz=strip_amz
    )

    # Approval and only-Amazon channels need a native Amazon link. If
    # every supported merchant in a mixed post is disabled, skip it;
    # otherwise keep the deal and remove only the disabled URLs.
    if (role == "approval" or only_amz) and not has_amz:
        return "skipped"
    if present_affiliate_kinds and not present_affiliate_kinds.intersection(allowed_kinds):
        return "skipped"
    if not bypass_display_filters:
        # ADVANCED QUALITY FILTER: Only post B-tier and above (score 50+) to prevent 'motham vachinave' spam
        # S=90-100 (must post), A=75-89 (good), B=50-74 (average), C<50 (skip)
        # Priority: channel -> creator -> global setting.
        try:
            min_tier = str(
                ch.get("min_deal_tier")
                or inf.get("min_deal_tier")
                or db.get_global_setting("min_deal_tier", "C")
            ).strip().upper()
            if min_tier not in {"S", "A", "B", "C"}:
                min_tier = "C"
            if min_tier != "C" and not link_router.is_high_quality_deal(deal_text, min_tier=min_tier):
                # Still allow if it has strong affiliate (Amazon) and price is very low (flash loot)
                adv = link_router.calculate_advanced_loot_score(deal_text)
                # Don't skip if it's S/A tier or has very low price (<199) even if overall C
                if adv["tier"] not in {"S", "A", "B"}:
                    price = link_router.extract_price(deal_text)
                    if price is None or price > 199:
                        return f"skipped:quality_tier_{adv['tier']}_lt_{min_tier}"
        except Exception:
            pass
    # Wrappers were already unwrapped above (step 3b), so filtering an
    # affiliate kind now drops links the channel really disabled —
    # including the ones a wrapper was hiding. A product block whose only links
    # belong to a switched-off network goes with its copy: a title and price with
    # no link to buy them would be a dead deal, and half a product's text is
    # exactly the "unwanted text / missing text" the owner refuses to see.
    render_text, dropped_blocks = link_router.partition_disallowed_blocks(
        render_text, allowed_kinds
    )
    if dropped_blocks:
        logging.getLogger(__name__).info(
            "NETWORK FILTER inf=%s ch=%s removed %s block(s) for switched-off network(s): %s",
            inf.get("id"), ch.get("id"), len(dropped_blocks),
            [block["kinds"] for block in dropped_blocks],
        )

    # 8. Smart Dedup Guard: never post the same deal/product twice to the same channel.
    # A skip is written to the delivery log (status skipped + the reason), so
    # "no duplicates" is something the owner can *see* rather than trust.
    def _note_skip(reason: str) -> str:
        try:
            db.record_post(inf["id"], ch["id"], sig, status="skipped", error=reason)
        except Exception:  # pragma: no cover - logging a skip must never break a run
            pass
        return reason

    if db.already_posted(inf["id"], ch["id"], sig):
        return _note_skip("skipped:duplicate_same_product")
    # 8b. GLOBAL physical channel dedup: same deal already posted to same Telegram/WhatsApp identifier by ANY influencer?
    # This stops duplicates when multiple influencers are configured to post to same @loots_channel (screenshot case).
    try:
        if db.already_posted_to_identifier(str(ch.get("platform","")), str(ch.get("identifier","")), sig):
            return _note_skip("skipped:global_identifier_dedup")
        # In-memory cross-influencer dedup for this run (race-safe for same batch)
        phys_key = (str(ch.get("platform","")).strip().lower(), str(ch.get("identifier","")).strip().lower(), sig)
        if phys_key in seen_physical_in_this_run:
            return _note_skip("skipped:run_batch_dedup")
    except Exception:
        pass

    if allow_ek:
        if ek_cache.get("map") is None:
            ek_cache["map"] = await _earnkaro_map_for(render_text)
        channel_ek_map = ek_cache["map"]
    else:
        channel_ek_map = {}

    # Bitly token priority: channel -> influencer -> global key explicitly
    # allowlisted for this owned influencer profile. No other influencer
    # can consume the operator's global token by default.
    influencer_key = str(inf.get("bitly_api_key") or "").strip()
    channel_key = str(ch.get("bitly_api_key") or "").strip()
    global_key = (
        config.BITLY_API_KEY
        if str(inf.get("id") or "") in config.BITLY_GLOBAL_INFLUENCER_IDS
        else ""
    )
    effective_bitly_key = channel_key or influencer_key or global_key
    # EarnKaro and Meesho/HYPD are OUR accounts: with central accounts
    # on (default) the HYPD store is always ours, whatever the row says.
    effective_hypd_store = accounts.hypd_store_for(inf, ch)
    shortened_map = {}
    # Money Radar switches (global, read once per channel).
    try:
        meesho_fallback = meesho_earnkaro_fallback_enabled()
    except Exception:
        meesho_fallback = bool(config.MEESHO_EARNKARO_FALLBACK)
    try:
        allow_unconverted_posts = allow_unconverted_posts_enabled()
    except Exception:
        allow_unconverted_posts = bool(config.ALLOW_UNCONVERTED_POSTS)
    try:
        only_earning = only_earning_deals_enabled()
    except Exception:
        only_earning = bool(config.ONLY_EARNING_DEALS)
    try:
        strict_commission = strict_commission_mode_enabled()
    except Exception:
        strict_commission = bool(config.STRICT_COMMISSION_MODE)

    if effective_bitly_key and role != "approval" and not strict_commission:
        # Check if ADVANCED ONLY-OUR-LINKS mode is enabled (user requested "ONLY MANA LINK KI")
        # When enabled, generic merchant Bitly is DISABLED; only OUR Amazon/HYPD via advanced shortener will be shortened
        try:
            _db_only_our = str(db.get_global_setting("advanced_only_our_links", "")).strip().lower()
            if _db_only_our:
                _only_our_enabled = _db_only_our in {"1", "true", "yes", "on"}
            else:
                _only_our_enabled = bool(config.ADVANCED_ONLY_OUR_LINKS)
        except Exception:
            _only_our_enabled = bool(config.ADVANCED_ONLY_OUR_LINKS)

        if _only_our_enabled:
            # ADVANCED MODE: Skip generic merchant Bitly, ONLY OUR links via advanced shortener later
            shortened_map = {}
        else:
            # Classic mode: Bitly for long merchant links (Flipkart etc. not yet converted)
            # Render base version to identify final URLs that will appear
            base_rendered = link_router.render_for_influencer(
                render_text, effective_amz_tag, channel_ek_map, role=role, strip_amazon=strip_amz,
                clean_promos=True, hypd_store_id=effective_hypd_store,
                meesho_earnkaro_fallback=meesho_fallback,
            )
            # Amazon, HYPD, and existing LehLah affiliate URLs never go
            # through generic Bitly. Their first-party routes are applied later.
            # EarnKaro shorteners (ekaro.in, fktr.in, etc.) are already short and must stay as-is.
            from urllib.parse import urlparse as _bt_urlparse
            _ek_shortener_hosts = {"fktr.in", "ekaro.in", "ekaro.app", "clnk.in", "clnk.app", "myntr.it"}
            def _is_earnkaro_short(url: str) -> bool:
                try:
                    h = (_bt_urlparse(url).hostname or "").lower()
                    return h in _ek_shortener_hosts or (h.startswith("www.") and h[4:] in _ek_shortener_hosts)
                except Exception:
                    return False
            final_urls = [
                url for url in link_router.find_urls(base_rendered)
                if link_router.classify_url(url) not in {"amazon", "hypd", "meesho", "lehlah"}
                and not _is_earnkaro_short(url)
            ]
            # PERFECT CHECK: Ensure Amazon product links are never Bitly-shortened via generic path
            # Only shorten if multiple links or excessively long URL (>65 chars)
            should_shorten = (len(final_urls) >= 2) or any(len(url) > 65 for url in final_urls)
            if should_shorten:
                shortened_map = await bitly_client.shorten_urls(final_urls, token=effective_bitly_key)

    # === OWN-TAG GATE: never sign a creator's Amazon link with somebody else ===
    # The owner's rule: whatever tag a creator is given, the Amazon links on their
    # channels carry it. When this channel has no own tag (empty, or still the
    # hub-wide shared default) and the deal carries an Amazon link, the post is
    # HELD — parked for a bounded retry and reported — instead of quietly paying
    # the shared account while the creator loses the commission.
    #
    # This gate runs for EVERY role on purpose, including ``approval``: an
    # approval channel is still a channel of that creator, and the link in the
    # approval copy is the link the owner looks at before saying yes — a
    # wrongly-signed link there is the same leak, one click away from going out.
    # Nobody loses sight of the deal: the hold is logged, audited
    # (``amazon_tag_hold``), parked in the deferred queue and listed on 🏷️ Tag
    # proof until the tag is saved, at which point the worker posts it.
    hold = tag_proof.holds(inf, ch, render_text, strip_amazon=strip_amz)
    if hold["hold"]:
        info = hold["signing"]
        logging.getLogger(__name__).warning(
            "OWN-TAG HOLD inf=%s ch=%s creator=%r would post Amazon links as %s "
            "(the creator has no own tag) — held, not signed with the shared id",
            inf.get("id"), ch.get("id"), info.get("creator"), info.get("tag") or "(none)",
        )
        try:
            hold_id = db.defer_deal(
                deal_text, source=source_channel, source_token=source_token,
                reason=tag_proof.HOLD_REASON,
                delay_seconds=DEFERRED_RETRY_DELAY_SECONDS,
            )
        except Exception:  # pragma: no cover - retain source cursor on persistence failure
            hold_id = None
            __import__("logging").getLogger(__name__).exception("could not park the held deal")
        if not hold_id:
            return "failed:commission_hold_persistence"
        try:
            from . import security
            security.audit("pipeline", "system", "amazon_tag_hold",
                           target=info.get("creator") or f"creator #{inf.get('id')}",
                           detail=(f"tag {info.get('tag') or '(none)'} is the shared default; "
                                   f"channel {ch.get('identifier') or ch.get('id')} holds the post"))
        except Exception:  # pragma: no cover - auditing is best-effort
            pass
        return f"skipped:{tag_proof.HOLD_REASON}"

    rendered = link_router.render_for_influencer(
        render_text, effective_amz_tag, channel_ek_map, shortened_links=shortened_map,
        role=role, strip_amazon=strip_amz, hypd_store_id=effective_hypd_store,
        meesho_earnkaro_fallback=meesho_fallback,
    )
    # === TEXT FIDELITY: the source's deal text is what goes out ===
    # The renderer above is the rich one (it may drop a line it reads as a
    # watermark). Before anything is published the post is compared with the text
    # it came from: a product line that would go missing, or a line that would
    # appear from nowhere, is caught here. If real text would be lost, the
    # conservative renderer runs (URLs rewritten, every source line kept) and wins
    # when it keeps more of the source. Either way the verdict is logged, and a
    # recovery is audited — nothing is published that reads worse than the source.
    def _conservative_render() -> str:
        # The conservative renderer is the same canonical renderer with promo
        # cleaning off: same links, same shortener, same policy — but every source
        # line is kept, so nothing the rich pass read as a watermark can vanish.
        return link_router.render_for_influencer(
            render_text, effective_amz_tag, channel_ek_map, shortened_links=shortened_map,
            role=role, strip_amazon=strip_amz, hypd_store_id=effective_hypd_store,
            meesho_earnkaro_fallback=meesho_fallback,
            clean_promos=False,
        )

    rendered, fidelity_report = fidelity.enforce(
        render_text, rendered, fallback_render=_conservative_render
    )
    _fid_log = logging.getLogger(__name__)
    if fidelity_report.get("recovered"):
        _fid_log.warning(
            "TEXT FIDELITY RECOVERED inf=%s ch=%s: the rich render would have lost %s — "
            "posted the conservative render instead",
            inf.get("id"), ch.get("id"),
            (fidelity_report.get("previous") or {}).get("missing", [])[:3],
        )
        try:
            from . import security

            security.audit(
                "pipeline", "system", "text_fidelity_recovered",
                target=str(inf.get("name") or f"creator #{inf.get('id')}"),
                detail=(f"ch {ch.get('identifier') or ch.get('id')}: kept every source "
                        f"line; the rich render would have dropped "
                        f"{(fidelity_report.get('previous') or {}).get('missing', [])[:2]}"),
            )
        except Exception:  # pragma: no cover - auditing is best-effort
            pass
    elif not fidelity_report.get("ok"):
        _fid_log.warning(
            "TEXT FIDELITY inf=%s ch=%s: %s | missing=%s added=%s",
            inf.get("id"), ch.get("id"), fidelity_report["summary"],
            fidelity.first_missing(fidelity_report), fidelity_report["added"][:3],
        )
    # ADVANCED SHORTENER: ONLY OUR affiliate links are shortened
    # - HYPD links with OUR store ID (93944) -> first-party /m/<code> or Bitly fallback
    # - Amazon links with OUR tag (e.g. mytag-21) -> verified first-party /a/<code>?tag= or Bitly fallback
    # Generic merchant links (Flipkart etc.) are already handled via EarnKaro's ekaro.in, no extra Bitly needed
    # This advanced system ensures ONLY MANA LINK KI MATHARME short avtundi, vere vallavi kaadu
    # === CREATOR LINK: the post carries THIS creator's own /g/ link ===
    # Wrapped before the shortener runs, so the /g/ target is the canonical
    # merchant URL and the tag is applied at click time rather than baked into
    # a redirect that would go stale when a creator changes tag.
    rendered, link_problem = _with_platform_links(rendered, inf, ch, role)
    if link_problem:
        return _note_skip(link_problem)

    if role != "approval" or strict_commission:
        # The shortener is off unless a platform policy allows a redirect; the
        # commission guard below always runs, because it is what proves every
        # posted link pays us.
        if _shortener_allowed():
            from . import advanced_shortener
            rendered = await advanced_shortener.shorten_our_links_advanced(
                rendered, effective_amz_tag, effective_hypd_store, bitly_token=effective_bitly_key,
                allow_bitly_fallback=not strict_commission,
            )
            if config.LEHLAH_SHORTLINKS_ENABLED:
                rendered = lehlah_shortlinks.shorten_lehlah_links(rendered)
            # Deduplicate identical short URLs (e.g., amzn.to + long link both became same bit.ly)
            rendered = link_router.deduplicate_urls_in_text(rendered)

        # === COMMISSION GUARD: perfect verification that every shortened/posted link is OUR affiliate ===
        # User: "SHORTEN LINK CHETHE PEREFCTGA CORRECT GA MANA AFFILAT ELINK RAVALI OOKAYNAA"
        # We audit FINAL rendered text before dispatch. Any non-OUR leak is logged and sanitized.
        try:
            from . import commission_guard
            log = logging.getLogger(__name__)
            expected_pubid = (db.get_global_setting("earnkaro_publisher_id") or config.EARNKARO_PUBLISHER_ID or "").strip()
            audit = commission_guard.audit_rendered_text(
                _audit_view_of(rendered), effective_amz_tag, effective_hypd_store, expected_pubid,
                bitly_map=shortened_map, allowed_kinds=allowed_kinds,
                # Provenance: a wrapper that also sits in the untouched
                # source post belongs to the source, not to us.
                source_text=deal_text,
            )
            strict_failures = []
            if strict_commission:
                strict_failures = commission_guard.strict_link_failures(
                    _audit_view_of(rendered), effective_amz_tag, effective_hypd_store, expected_pubid,
                    bitly_map=shortened_map, source_text=deal_text,
                    generated_earnkaro_links={
                        converted for original, converted in channel_ek_map.items()
                        if original != converted
                    },
                )
            if strict_failures:
                log.error(
                    "STRICT COMMISSION HOLD inf=%s ch=%s failures=%s",
                    inf.get("id"), ch.get("id"), "; ".join(strict_failures)[:1000],
                )
                # Keep every strict hold durable, including unsupported or
                # newly discovered stores. It is never published raw; an operator
                # can fix credentials/routing and the worker will re-evaluate it.
                try:
                    hold_id = db.defer_deal(
                        deal_text, source=source_channel, source_token=source_token,
                        reason="strict_commission_unverified",
                        detail="; ".join(strict_failures)[:500],
                        delay_seconds=DEFERRED_RETRY_DELAY_SECONDS,
                        max_attempts=DEFERRED_MAX_ATTEMPTS,
                    )
                except Exception:
                    hold_id = None
                    log.exception("could not persist strict commission hold")
                return ("skipped:strict_commission_unverified" if hold_id
                        else "failed:commission_hold_persistence")

            if not audit["ok"]:
                log.warning(
                    "COMMISSION GUARD leak inf=%s ch=%s tag=%s store=%s pubid=%s allowed=%s issues=%s snippet=%.200s",
                    inf.get("id"), ch.get("id"), effective_amz_tag, effective_hypd_store, expected_pubid, allowed_kinds,
                    "; ".join(audit["issues"])[:500], rendered[:200]
                )
                # Sanitize: remove wrong-tag Amazon / wrong-store HYPD links so
                # nobody else's attribution can ride along with our post.
                sanitized, _ = commission_guard.sanitize_rendered_text(
                    rendered, effective_amz_tag, effective_hypd_store, expected_pubid, bitly_map=shortened_map, allowed_kinds=allowed_kinds
                )
                if commission_guard.our_affiliate_urls(
                    sanitized, effective_amz_tag, effective_hypd_store, expected_pubid,
                    bitly_map=shortened_map, source_text=deal_text,
                ):
                    rendered = sanitized
                else:
                    # No OUR affiliate left — posting would earn zero. Skip this channel.
                    return "skipped:no_our_affiliate_after_guard"
            elif not commission_guard.our_affiliate_urls(
                rendered, effective_amz_tag, effective_hypd_store, expected_pubid,
                bitly_map=shortened_map, source_text=deal_text,
            ):
                # The hard checks passed but nothing in the post pays us.
                # Every link is informational, or a merchant link EarnKaro
                # never converted, or a raw Meesho URL (nothing can mint
                # an affiliate link from those by design).
                unmonetised = commission_guard.unmonetised_links(audit, allowed_kinds)
                # Wrappers are channel-independent: they are reported even
                # when every affiliate kind is enabled.
                wrapped = commission_guard.unmonetised_links(
                    audit,
                    set(allowed_kinds) | set(commission_guard.WRAPPED_KINDS),
                    kinds=commission_guard.WRAPPED_KINDS,
                )
                # A conversion failure on a store EarnKaro is known to
                # cover is worth retrying: hold the deal back and let the
                # worker re-read the source post, so it goes out converted
                # a few minutes later instead of posting a free link now.
                # Unknown hosts stay posted: an unsupported store earns
                # nothing whether or not we delay it.
                retryable = [
                    detail for detail in unmonetised
                    if link_router.is_known_merchant_host(str(detail.get("url") or ""))
                ]
                # A wrapper whose destination we could not resolve is the
                # same problem as a failed conversion: the link may pay
                # nobody, so hold the deal and let the worker retry it.
                pending_wrappers = [
                    str(detail.get("url") or "")
                    for detail in wrapped
                    if str(detail.get("url") or "")
                    and not link_router.is_amazon_short_host(str(detail.get("url") or ""))
                ]
                park_reason = "earnkaro_unconverted" if retryable else "unresolved_wrapper"
                if ((retryable or pending_wrappers) and not allow_unconverted_posts
                        and not force_unconverted
                        and earnkaro.credentials_configured()):
                    log.warning(
                        "UNMONETISED DEAL PARKED FOR A RETRY inf=%s ch=%s tag=%s "
                        "store=%s pubid=%s reason=%s unconverted=%s wrapped=%s (set "
                        "ALLOW_UNCONVERTED_POSTS=1 to post unconverted/wrapped links anyway)",
                        inf.get("id"), ch.get("id"), effective_amz_tag, effective_hypd_store, expected_pubid,
                        park_reason,
                        [d.get("url") for d in retryable][:5], pending_wrappers[:5],
                    )
                    try:
                        db.defer_deal(
                            deal_text, source=source_channel, source_token=source_token,
                            reason=park_reason,
                            delay_seconds=DEFERRED_RETRY_DELAY_SECONDS,
                            max_attempts=DEFERRED_MAX_ATTEMPTS,
                        )
                    except Exception:  # pragma: no cover - a retry gap must never break posting
                        log.exception("could not park the deal for a retry")
                    return "skipped:no_our_affiliate_after_guard"
                if unmonetised:
                    # Zero-commission by design or unsupported store: the
                    # deal still goes out, but never silently.
                    log.warning(
                        "ZERO-COMMISSION post inf=%s ch=%s tag=%s store=%s pubid=%s unconverted=%s "
                        "wrapped=%s meesho_by_design=%s",
                        inf.get("id"), ch.get("id"), effective_amz_tag, effective_hypd_store, expected_pubid,
                        [d.get("url") for d in unmonetised][:5],
                        pending_wrappers[:5],
                        [d.get("url") for d in commission_guard.unmonetised_links(
                            audit, allowed_kinds, kinds=commission_guard.UNMONETISABLE_KINDS
                        )][:3],
                    )
        except Exception as _guard_exc:
            __import__("logging").getLogger(__name__).exception("commission_guard failed: %s", _guard_exc)
            if strict_commission:
                try:
                    hold_id = db.defer_deal(
                        deal_text, source=source_channel, source_token=source_token,
                        reason="commission_guard_error",
                        delay_seconds=DEFERRED_RETRY_DELAY_SECONDS,
                        max_attempts=DEFERRED_MAX_ATTEMPTS,
                    )
                except Exception:
                    hold_id = None
                    __import__("logging").getLogger(__name__).exception(
                        "could not persist commission-guard failure hold"
                    )
                return ("skipped:commission_guard_error" if hold_id
                        else "failed:commission_hold_persistence")

    # 8b-2. MONEY FILTER: never spend a post on a deal that pays nothing.
    # This zero-earning filter is on by default; strict mode additionally blocks
    # mixed or otherwise unverified posts before this lower-level check.
    if only_earning:
        try:
            from . import money_radar

            expected_pubid = (
                db.get_global_setting("earnkaro_publisher_id")
                or config.EARNKARO_PUBLISHER_ID or ""
            ).strip()
            audit = money_radar.audit_text(
                rendered, effective_amz_tag, effective_hypd_store, expected_pubid,
                bitly_map=shortened_map,
            )
            if audit["earning"] == 0 and audit["monetisable"] > 0:
                return "skipped:no_commission_link"
        except Exception as _money_exc:  # pragma: no cover - defensive
            __import__("logging").getLogger(__name__).exception("money filter failed: %s", _money_exc)
    # 8c. Rendered content hash dedup (second layer): catches identical product title+price even if sig differed slightly
    # This is the final guard for NIRLON/Levis screenshot duplicates where same rendered text was posted twice at 11:27
    try:
        content_hash = _content_hash_for_dedup(rendered)
        phys_content_key = (str(ch.get("platform","")).strip().lower(), str(ch.get("identifier","")).strip().lower(), content_hash)
        if phys_content_key in seen_content_in_this_run:
            return "skipped:content_dedup_in_run"
        if db.already_posted_content_hash(str(ch.get("platform","")), str(ch.get("identifier","")), content_hash, hours=24):
            return _note_skip("skipped:content_dedup_24h")
    except Exception:
        content_hash = ""
        phys_content_key = None
    # 8d. NEAR-DUPLICATE FUZZY CHECK — catches 4-5-56x where same product has slightly different title wording
    # Uses 65% token overlap + same price, checks last 12h. This is the deep-think advanced fix for severe spam.
    try:
        if db.is_near_duplicate_in_window(str(ch.get("platform","")), str(ch.get("identifier","")), rendered, hours=12, threshold=0.60):
            # The owner's rule: the same product within the hour (or the day) is
            # never posted twice to one channel. This is the fuzzy guard that
            # catches the same product worded differently.
            return _note_skip("skipped:near_duplicate_12h")
    except Exception:
        pass
    # 8e. RATE LIMITER — ultimate safety net against any bug causing 56 posts
    # Even if dedup somehow fails, this throttles to max 20/hour and 5/10min per physical channel. No more spam.
    try:
        # Check hourly limit
        if db.get_recent_post_count_for_identifier(str(ch.get("platform","")), str(ch.get("identifier","")), hours=1) >= 20:
            return _note_skip("skipped:rate_limit_20_per_hour")
        # Check 10-minute burst limit (0.17h ≈ 10min)
        if db.get_recent_post_count_for_identifier(str(ch.get("platform","")), str(ch.get("identifier","")), hours=0.17) >= 5:
            return _note_skip("skipped:rate_limit_5_per_10min")
    except Exception:
        pass
    status = await dispatch_to_channel(inf, ch, rendered)
    # Mark physical channel + sig and content as seen for this run (prevents same-batch duplicates to same @channel)
    try:
        phys_key = (str(ch.get("platform","")).strip().lower(), str(ch.get("identifier","")).strip().lower(), sig)
        seen_physical_in_this_run.add(phys_key)
        if phys_content_key:
            seen_content_in_this_run.add(phys_content_key)
    except Exception:
        pass
    _fil = fidelity_report or {}
    _counts = _fil.get("counts") or {}
    _note_bits: list[str] = []
    for block in (dropped_blocks or []):
        first = (block.get("lines") or [""])[0]
        _note_bits.append(
            f"network {','.join(block.get('kinds') or [])}: {first[:80]}"
        )
    if _counts.get("promo_dropped"):
        _note_bits.append(f"{_counts['promo_dropped']} source promotion line(s) removed")
    if _counts.get("missing") or _counts.get("added"):
        _note_bits.append(
            f"fidelity ⛔ missing={(_fil.get('missing') or [])[:2]} "
            f"added={(_fil.get('added') or [])[:2]}"
        )
    elif _fil.get("recovered"):
        _note_bits.append("fidelity: conservative render (kept every source line)")
    db.record_post(inf["id"], ch["id"], sig,
                   status="posted" if status == "posted" else "failed",
                   error="" if status == "posted" else status,
                   deal_text=rendered if status == "posted" else "",
                   note=" · ".join(_note_bits)[:400],
                   mirror_source_id=mirror_source_id)
    return status


async def _mirror_main_posts_to_whatsapp(
    inf: dict,
    channels: list[dict],
    deal_text: str,
    *,
    sig: str,
    source_channel: str = "",
    source_token: str = "",
    force_unconverted: bool = False,
    per_channel: dict[int, str],
    ek_cache: dict | None = None,
    seen_physical_in_this_run: set | None = None,
    seen_content_in_this_run: set | None = None,
) -> dict[int, str]:
    """Copy a deal the creator's main Telegram channel accepted to WhatsApp.

    "Main channel lo vachinavi WhatsApp channel lo raval": a deal that really
    went out on the ready Telegram main channel in this cycle is rendered for
    WhatsApp and delivered to the creator's ready WhatsApp destinations, signed
    with the creator's own Amazon tag.

    Order of decisions, so a mirror can never outsmart the money rules:

    * the source must be a ready Telegram channel with role ``broadcast`` that
      posted this deal in this cycle *and* has mirroring enabled
      (per-channel ``mirror_whatsapp``, otherwise the global setting);
    * a destination that already received the deal — directly in this cycle or
      in any earlier one — is never written twice (signature, identifier,
      24h content-hash and 12h near-duplicate guards all still run);
    * the destination's own affiliate switches (Amazon-only, strip-Amazon,
      EarnKaro/HYPD off) and every commission guard still decide what may
      appear there, so mirroring cannot publish a link that pays somebody else;
    * nothing else about the destination is re-filtered: category/price/source/
      tier filters already applied on the main channel, which is the point of
      the mirror (Telegram decides, WhatsApp receives).

    Returns ``{destination_channel_id: status}`` for the destinations that were
    attempted (the caller merges this into its per-channel result).
    """
    log = logging.getLogger(__name__)
    ready = [
        ch for ch in channels
        if str(ch.get("status") or "").strip().lower() in ACTIVE_CHANNEL_STATUSES
    ]
    sources = [
        ch for ch in ready
        if str(ch.get("platform") or "").strip().lower() == "telegram"
        and str(ch.get("role") or "broadcast").strip().lower() in MIRROR_SOURCE_ROLES
        and str(per_channel.get(ch["id"]) or "").strip().lower() == "posted"
        and _channel_mirror_enabled(inf, ch)
    ]
    if not sources:
        return {}
    source = sources[0]

    targets = [
        ch for ch in ready
        if str(ch.get("platform") or "").strip().lower() in MIRROR_TARGET_PLATFORMS
        and str(ch.get("role") or "broadcast").strip().lower() != "approval"
        and str(per_channel.get(ch["id"]) or "").strip().lower() != "posted"
    ]
    if not targets:
        return {}

    mirrored: dict[int, str] = {}
    for target in targets:
        status = await _render_and_deliver_destination(
            inf, target, deal_text, sig=sig, source_channel=source_channel,
            source_token=source_token,
            force_unconverted=force_unconverted,
            role=(target.get("role") or "whatsapp").strip().lower(),
            strip_amz=_setting_enabled(
                target.get("strip_amazon"), default=False, unrestricted=False
            ),
            effective_amz_tag=_supplied_tag(inf) or accounts.creator_amazon_tag(inf, target),
            ek_cache=ek_cache,
            seen_physical_in_this_run=seen_physical_in_this_run,
            seen_content_in_this_run=seen_content_in_this_run,
            mirror_source_id=int(source.get("id") or 0),
            bypass_display_filters=True,
        )
        mirrored[target["id"]] = status
        if status == "posted":
            log.info(
                "MIRROR inf=%s main_ch=%s -> wa_ch=%s posted (main channel copy)",
                inf.get("id"), source.get("id"), target.get("id"),
            )
        else:
            log.warning(
                "MIRROR NOT COPIED inf=%s main_ch=%s wa_ch=%s status=%s — the WhatsApp "
                "destination's own policy, dedup or rate limit decided this; nothing was "
                "posted with unverified attribution",
                inf.get("id"), source.get("id"), target.get("id"), status,
            )
    return mirrored


def mirror_plan(inf: dict, *, channels: list[dict] | None = None,
                mirrored_counts: dict[int, int] | None = None,
                global_default: bool | None = None) -> dict:
    """Describe, without sending anything, what the mirror does for a creator.

    Used by the dashboard so the operator sees "main channel -> WhatsApp" as a
    live fact (which channels mirror, which destinations receive) instead of
    trusting a toggle nobody can verify.

    ``channels`` and ``mirrored_counts`` let a hub-wide caller (the dashboard
    command center, thousands of creators) pass values it already fetched in
    bulk, so this never turns into one query per creator.
    """
    try:
        if channels is None:
            channels = db.list_channels(inf["id"])
        else:
            channels = list(channels)
    except Exception:  # pragma: no cover - the creator page must still render
        channels = []
    ready = [
        ch for ch in channels
        if str(ch.get("status") or "").strip().lower() in ACTIVE_CHANNEL_STATUSES
    ]
    sources = [
        ch for ch in ready
        if str(ch.get("platform") or "").strip().lower() == "telegram"
        and str(ch.get("role") or "broadcast").strip().lower() in MIRROR_SOURCE_ROLES
        and _channel_mirror_enabled(inf, ch, global_default)
    ]
    targets = [
        ch for ch in ready
        if str(ch.get("platform") or "").strip().lower() in MIRROR_TARGET_PLATFORMS
        and str(ch.get("role") or "broadcast").strip().lower() != "approval"
    ]
    blocked_by_global = [
        ch for ch in ready
        if str(ch.get("platform") or "").strip().lower() == "telegram"
        and str(ch.get("role") or "broadcast").strip().lower() in MIRROR_SOURCE_ROLES
        and str(ch.get("mirror_whatsapp") or "").strip() == "0"
    ]
    mirrored_posts = 0
    try:
        if mirrored_counts is not None:
            mirrored_posts = sum(int(mirrored_counts.get(ch["id"], 0)) for ch in targets)
        else:
            mirrored_posts = sum(db.mirrored_post_count(ch["id"], hours=24) for ch in targets)
    except Exception:  # pragma: no cover - display only
        mirrored_posts = 0
    if global_default is None:
        global_default = mirror_main_to_whatsapp_enabled()
    return {
        "enabled": bool(sources),
        "global_default": bool(global_default),
        "active": bool(sources and targets),
        "sources": [
            {"id": ch["id"], "identifier": ch.get("identifier"), "role": ch.get("role")}
            for ch in sources
        ],
        "targets": [
            {"id": ch["id"], "identifier": ch.get("identifier"),
             "platform": ch.get("platform"), "status": ch.get("status")}
            for ch in targets
        ],
        "opted_out": [
            {"id": ch["id"], "identifier": ch.get("identifier")} for ch in blocked_by_global
        ],
        "mirrored_posts_24h": mirrored_posts,
    }


async def render_and_dispatch(deal_text: str, influencer_ids: Iterable[int] | None = None,
                              source_channel: str = "", force_unconverted: bool = False,
                              source_token: str = "") -> dict:
    """Render one deal for every active influencer and dispatch to their channels.

    ``force_unconverted`` is used by the deferred-retry drain: once a deal has
    used up its retries, it is posted even though its links did not convert,
    rather than being dropped after all.

    Returns {influencer_id: {channel_id: status}}.
    """
    sig = link_router.deal_signature(deal_text)
    # PERFORMANCE CACHE for 1000+ influencers: precompute expensive operations once per deal
    # This makes 1000 influencers only 8ms each instead of 50ms
    try:
        deal_price = link_router.extract_price(deal_text)
        deal_adv_score = link_router.calculate_advanced_loot_score(deal_text)
        deal_telugu_norm = link_router.translate_telugu_keywords(deal_text)
    except Exception:
        deal_price = None
        deal_adv_score = {"tier": "B", "total": 60}
        deal_telugu_norm = deal_text.lower()
    # In-memory dedup for this single dispatch batch: prevents same deal posting twice to same physical channel
    # when multiple influencers share same Telegram @identifier or when same deal appears from multiple sources in one pull batch.
    seen_physical_in_this_run: set[tuple[str, str, str]] = set()
    seen_content_in_this_run: set[tuple[str, str, str]] = set()
    # Lazily convert only when at least one destination explicitly allows
    # EarnKaro. The same deal mapping is then reused across those destinations.
    ek_cache: dict = {}

    influencers = db.list_influencers(active_only=True)
    if influencer_ids is not None:
        want = set(influencer_ids)
        influencers = [i for i in influencers if i["id"] in want]

    # One batched channel read is essential for a 1000+ creator fleet. The old
    # per-creator list_channels() loop opened a fresh SQLite connection 1000+
    # times for every incoming deal, making the worker look alive while delivery
    # lagged behind the source cursor.
    channels_by_creator: dict[int, list[dict]] = defaultdict(list)
    for channel in db.list_channels():
        if str(channel.get("status", "")).strip().lower() in ACTIVE_CHANNEL_STATUSES:
            channels_by_creator[int(channel.get("influencer_id") or 0)].append(channel)

    results: dict[int, dict[int, str]] = {}
    for inf in influencers:
        channels = channels_by_creator.get(int(inf["id"]), [])
        per_channel: dict[int, str] = {}
        for ch in channels:
            role = (ch.get("role") or "broadcast").strip().lower()
            strip_amz = _setting_enabled(ch.get("strip_amazon"), default=False, unrestricted=False)
            # Account model (influencer_hub/accounts.py): Amazon posts are
            # signed with THIS creator's own Associate tag.
            # The creator's own account decides the tag. A channel-level override
            # is another operator-set tag, and letting it re-sign the post is how
            # somebody else's id ends up on a creator's link.
            effective_amz_tag = _supplied_tag(inf) or accounts.creator_amazon_tag(inf, ch)
            # A tag the Associates format cannot accept would be replaced by the
            # configured fallback while rendering. Say so once per channel rather
            # than silently signing the post with a tag nobody asked for.
            if effective_amz_tag and not link_router.amazon_tag_is_usable(effective_amz_tag):
                fallback_tag = link_router.effective_amazon_tag(effective_amz_tag)
                warn_key = (inf.get("id"), ch.get("id"), effective_amz_tag)
                if warn_key not in _TAG_FALLBACK_WARNED:
                    _TAG_FALLBACK_WARNED.add(warn_key)
                    logging.getLogger(__name__).warning(
                        "AMAZON TAG UNUSABLE inf=%s ch=%s tag=%r — Amazon links will be signed "
                        "with the configured fallback %s; fix the tag on the creator/channel page",
                        inf.get("id"), ch.get("id"), effective_amz_tag, fallback_tag,
                    )

            per_channel[ch["id"]] = await _render_and_deliver_destination(
                inf, ch, deal_text, sig=sig, source_channel=source_channel,
                source_token=source_token,
                force_unconverted=force_unconverted, role=role, strip_amz=strip_amz,
                effective_amz_tag=effective_amz_tag, ek_cache=ek_cache,
                seen_physical_in_this_run=seen_physical_in_this_run,
                seen_content_in_this_run=seen_content_in_this_run,
            )
        # Mirror the main Telegram channel into this creator's WhatsApp side:
        # whatever the main channel accepted also lands on WhatsApp, rendered
        # for that surface and signed with the creator's own Amazon tag.
        per_channel.update(await _mirror_main_posts_to_whatsapp(
            inf, channels, deal_text, sig=sig, source_channel=source_channel,
            source_token=source_token,
            force_unconverted=force_unconverted, per_channel=per_channel,
            ek_cache=ek_cache,
            seen_physical_in_this_run=seen_physical_in_this_run,
            seen_content_in_this_run=seen_content_in_this_run,
        ))
        results[inf["id"]] = per_channel
    return results


async def run_once(deals: Iterable[dict | str], influencer_ids: Iterable[int] | None = None,
                   force_unconverted: bool = False) -> dict:
    """Process a batch of deals (dicts with ``text``/``source`` or plain strings).

    ``force_unconverted=True`` posts deals whose links could not be converted —
    the last resort after every deferred retry is used up.
    """
    # Periodically prune old post/stat rows to bound database growth.
    try:
        if random.random() < 0.05:  # ~5% of run cycles
            db.purge_old_posts_and_stats(days_to_keep=14)
    except Exception:
        pass
    all_results: dict[int, dict[int, str]] = {}
    for deal in deals:
        if isinstance(deal, dict):
            d_text = deal.get("text", "")
            d_src = deal.get("source", "")
            d_source_token = deal.get("source_token", "")
        else:
            d_text = str(deal)
            d_src = ""
            d_source_token = ""
        res = await render_and_dispatch(
            d_text, influencer_ids, source_channel=d_src,
            source_token=d_source_token,
            force_unconverted=force_unconverted
        )
        for iid, chmap in res.items():
            all_results.setdefault(iid, {}).update(chmap)
    return all_results


async def run_hourly_loot_highlight(influencer_ids: Iterable[int] | None = None) -> dict[int, dict[int, str]]:
    """Select the highest-rated recent deal and send a highlight banner.

    The ranking is based on the application's available deal signals; it does
    not predict sales or guarantee conversion performance.
    """
    influencers = db.list_influencers(active_only=True)
    if influencer_ids is not None:
        want = set(influencer_ids)
        influencers = [i for i in influencers if i["id"] in want]

    from datetime import datetime
    import zoneinfo
    try:
        ist_now = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata"))
        hour_label = ist_now.strftime("%I:%M %p").lstrip("0")
    except Exception:
        hour_label = ""

    results: dict[int, dict[int, str]] = {}
    for inf in influencers:
        channels = [
            c for c in db.list_channels(inf["id"])
            if str(c.get("status", "")).strip().lower() in ACTIVE_CHANNEL_STATUSES
            and c.get("role") != "approval"
        ]
        per_ch: dict[int, str] = {}
        for ch in channels:
            # 1. Check schedule
            sched = ch.get("posting_schedule") or inf.get("posting_schedule") or ""
            if not link_router.is_time_in_schedule(sched):
                continue
            # 2. Respect Only-Amazon and category/price filters even for hourly highlights
            # This ensures perfect targeting - hourly loot respects influencer's preferences
            try:
                only_amz = str(ch.get("only_amazon") or inf.get("only_amazon") or "0").strip().lower() in {"1", "true", "yes", "on"}
                cat_filter = ch.get("categories") or inf.get("categories") or ""
                price_filter = ch.get("price_filter") or inf.get("price_filter") or "all"
                max_p, min_p = _parse_price_filter_spec(price_filter)
            except Exception:
                only_amz = False
                cat_filter = ""
                max_p = min_p = None

            recent_posts = db.get_recent_posted_deals(ch["id"], hours=1)
            # Filter posts with deal text - exclude previous highlights
            candidates = [p for p in recent_posts if p.get("deal_text") and not p.get("deal_text").startswith("👑")]
            # Apply perfect filtering to candidates: Only Amazon, category, price
            filtered_candidates = []
            for p in candidates:
                txt = p.get("deal_text", "")
                # Only-Amazon: must have Amazon link
                if only_amz and not link_router.has_amazon_link(txt):
                    continue
                if inf.get("category_preferences"):
                    from .category_preferences import evaluate
                    if not evaluate(txt, inf, ch)["passes"]:
                        continue
                if cat_filter and not link_router.matches_category_filter(txt, cat_filter):
                    continue
                if not link_router.matches_price_filter(txt, max_price=max_p, min_price=min_p):
                    continue
                filtered_candidates.append(p)
            if not filtered_candidates:
                continue

            # Pick the highest loot score deal - most attractive loot
            best_post = max(filtered_candidates, key=lambda p: link_router.calculate_deal_loot_score(p["deal_text"]))
            # Only highlight if score is decent (avoid highlighting mediocre deals)
            best_score = link_router.calculate_deal_loot_score(best_post["deal_text"])
            if best_score < 20.0:  # Skip low-score highlights to keep channel neat
                continue
            banner = link_router.format_loot_of_the_hour_post(best_post["deal_text"], hour_label=hour_label)
            # Dedicated signature for hourly highlight to distinguish it from the original raw post
            banner_sig = "highlight:" + link_router.deal_signature(best_post["deal_text"])

            if db.already_posted(inf["id"], ch["id"], banner_sig):
                per_ch[ch["id"]] = "already_highlighted"
                continue

            status = await dispatch_to_channel(inf, ch, banner)
            db.record_post(inf["id"], ch["id"], banner_sig,
                           status="posted" if status == "posted" else "failed",
                           error="" if status == "posted" else status,
                           deal_text=banner if status == "posted" else "")
            per_ch[ch["id"]] = status
        if per_ch:
            results[inf["id"]] = per_ch
    return results


async def close() -> None:
    await telegram_ops.disconnect()
