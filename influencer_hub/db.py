"""SQLite persistence for the influencer hub.

Schema is intentionally small and explicit (no ORM) so it can be inspected and
backed up trivially on the VM. All write helpers are idempotent where it makes
sense (e.g. upsert by natural key).
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import parse_qs, parse_qsl, urlparse

from . import config

Schema = """
CREATE TABLE IF NOT EXISTS delivery_failures (
 channel_id INTEGER PRIMARY KEY REFERENCES channels(id) ON DELETE CASCADE,
 consecutive INTEGER NOT NULL DEFAULT 0,
 reason TEXT NOT NULL DEFAULT '',
 updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_delivery_failures_updated ON delivery_failures(updated_at);

CREATE TABLE IF NOT EXISTS influencers (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    handle            TEXT NOT NULL DEFAULT '',
    amazon_tag        TEXT NOT NULL,
    notes             TEXT NOT NULL DEFAULT '',
    active            INTEGER NOT NULL DEFAULT 1,
    use_dummy_sources INTEGER NOT NULL DEFAULT 0,
    telegram_enabled  INTEGER NOT NULL DEFAULT 1,
    whatsapp_enabled  INTEGER NOT NULL DEFAULT 1,
    added_by          TEXT NOT NULL DEFAULT '',   -- team member name / 'admin'
    -- Whether the hub posts curated deals into this creator's own Telegram
    -- channel. Off until the operator turns it on for that creator.
    autopost_enabled  INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS channels (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    influencer_id INTEGER NOT NULL REFERENCES influencers(id) ON DELETE CASCADE,
    platform      TEXT NOT NULL,   -- 'telegram' | 'whatsapp_group' | 'whatsapp_channel'
    identifier    TEXT NOT NULL,   -- tg @username / wa group jid / newsletter jid
    role          TEXT NOT NULL DEFAULT 'broadcast',  -- 'approval' | 'broadcast' | 'whatsapp'
    invite_link   TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending|ready|error
    wa_session_key TEXT NOT NULL DEFAULT '',        -- custom WA session for multi-account isolation
    bitly_api_key  TEXT NOT NULL DEFAULT '',        -- per-channel custom Bitly token
    categories    TEXT NOT NULL DEFAULT '',        -- e.g. 'clothing,electronics,home' (empty = all)
    posting_schedule TEXT NOT NULL DEFAULT '',     -- e.g. '06:00-09:00,18:00-23:00' (empty = 24/7)
    mirror_whatsapp TEXT NOT NULL DEFAULT '',      -- '' inherit | '1' mirror main posts to this creator's WhatsApp | '0' never
    title         TEXT NOT NULL DEFAULT '',        -- the channel's own name, as WhatsApp/Telegram shows it
    admin_approval_status TEXT NOT NULL DEFAULT 'approved', -- pending|approved|rejected
    approval_requested_by TEXT NOT NULL DEFAULT '',
    approval_reviewed_by TEXT NOT NULL DEFAULT '',
    approval_reviewed_at TEXT NOT NULL DEFAULT '',
    member_count INTEGER,
    member_count_checked_at TEXT NOT NULL DEFAULT '',
    member_count_error TEXT NOT NULL DEFAULT '',
    -- What Telegram last said about OUR bot in this channel: linked (admin,
    -- may post), not_admin, no_bot, error, or empty (never asked).
    bot_state     TEXT NOT NULL DEFAULT '',
    bot_note      TEXT NOT NULL DEFAULT '',
    bot_checked_at TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS wa_sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    influencer_id INTEGER NOT NULL REFERENCES influencers(id) ON DELETE CASCADE,
    phone         TEXT NOT NULL DEFAULT '',
    session_key   TEXT NOT NULL,   -- key used by wa_hub
    status        TEXT NOT NULL DEFAULT 'offline', -- offline|qr|pairing|connected|error
    pairing_phone TEXT NOT NULL DEFAULT '',        -- number being linked by code (empty = none)
    pairing_code  TEXT NOT NULL DEFAULT '',        -- live one-time code, cleared once linked
    pairing_error TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sources (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name    TEXT NOT NULL,
    kind    TEXT NOT NULL DEFAULT 'production', -- 'production' | 'dummy'
    spec    TEXT NOT NULL,
    active  INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS posts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    influencer_id INTEGER NOT NULL REFERENCES influencers(id) ON DELETE CASCADE,
    channel_id    INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    deal_sig      TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'queued', -- queued|posted|failed|skipped
    error         TEXT NOT NULL DEFAULT '',
    posted_at     TEXT,
    -- Set on every attempt, including failed/skipped ones (posted_at stays NULL
    -- unless the post succeeded), so "what happened in the last 24h" can count
    -- failures too.
    created_at    TEXT NOT NULL DEFAULT '',
    -- 0 = posted by the normal deal flow; otherwise the id of the Telegram
    -- channel whose successful post this WhatsApp destination mirrored.
    mirror_source_id INTEGER NOT NULL DEFAULT 0,
    -- Why this post differs from its source, when it does: the product blocks a
    -- switched-off network removed, promo lines dropped, or a text-fidelity
    -- warning. Empty for a clean copy, so an operator reads "unchanged".
    note          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS vm_stats (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL DEFAULT (datetime('now')),
    cpu_pct   REAL NOT NULL DEFAULT 0,
    mem_pct   REAL NOT NULL DEFAULT 0,
    disk_pct  REAL NOT NULL DEFAULT 0,
    bot_running INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS global_settings (
    key   TEXT PRIMARY KEY,
    val   TEXT NOT NULL DEFAULT ''
);

-- Durable, cross-process WhatsApp send reservations. The worker and dashboard
-- share one SQLite row per WhatsApp session so restarts and parallel send paths
-- cannot independently reset the conservative pacing schedule.
CREATE TABLE IF NOT EXISTS wa_pacing_state (
    session_key       TEXT PRIMARY KEY,
    window_started_at REAL NOT NULL,
    next_allowed_at   REAL NOT NULL,
    posts_in_window   INTEGER NOT NULL DEFAULT 0,
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

-- A small heartbeat lets the dashboard distinguish a configured worker from
-- a live worker. The singleton row is refreshed by the worker's own event loop.
CREATE TABLE IF NOT EXISTS worker_heartbeat (
    singleton        INTEGER PRIMARY KEY CHECK (singleton = 1),
    pid              INTEGER NOT NULL,
    state            TEXT NOT NULL,
    started_at       REAL NOT NULL,
    heartbeat_at     REAL NOT NULL,
    last_poll_at     REAL NOT NULL DEFAULT 0,
    last_error_code  TEXT NOT NULL DEFAULT ''
);

-- Durable per-dialog cursor for the continuous worker. A cursor advances only
-- after a message has been successfully handled (or intentionally filtered).
CREATE TABLE IF NOT EXISTS worker_offsets (
    source_key       TEXT PRIMARY KEY,
    last_message_id  INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Deals whose only link was a merchant URL EarnKaro had not converted yet.
-- Instead of spending a post on a link that pays nothing, the pipeline parks the
-- deal here and the worker retries it (bounded) — so a converter outage delays
-- the deal, it never drops it and never posts it for free.
CREATE TABLE IF NOT EXISTS deferred_deals (
    deal_hash     TEXT PRIMARY KEY,
    text          TEXT NOT NULL,
    source        TEXT NOT NULL DEFAULT '',
    source_token  TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    attempts      INTEGER NOT NULL DEFAULT 0,
    max_attempts  INTEGER NOT NULL DEFAULT 6,
    created_at    REAL NOT NULL DEFAULT 0,
    not_before    REAL NOT NULL DEFAULT 0,
    -- The provider's own words when a network refused the link, so the operator
    -- can act on it instead of guessing what "held" meant.
    detail        TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-source deal flow: when a source last produced a deal, how many were
-- dispatched, and how many failed. This is what makes "is posting still
-- flowing?" answerable per source instead of guessing from logs.
CREATE TABLE IF NOT EXISTS source_activity (
    source_key        TEXT PRIMARY KEY,
    source_name       TEXT NOT NULL DEFAULT '',
    last_seen_at      REAL NOT NULL DEFAULT 0,
    last_message_at   REAL NOT NULL DEFAULT 0,
    last_message_id   INTEGER NOT NULL DEFAULT 0,
    deals_seen        INTEGER NOT NULL DEFAULT 0,
    posts_dispatched  INTEGER NOT NULL DEFAULT 0,
    failures          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

-- First-party, auditable Amazon redirects. The short public URL still carries
-- the creator's Associates tag; targets are restricted in the redirect route.
CREATE TABLE IF NOT EXISTS amazon_short_links (
    code          TEXT PRIMARY KEY,
    target_url    TEXT NOT NULL UNIQUE,
    associate_tag TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- First-party vanity redirects for valid HYPD affiliate URLs. The stored
-- destination is restricted to hypd.store and revalidated before redirect.
CREATE TABLE IF NOT EXISTS hypd_short_links (
    code          TEXT PRIMARY KEY,
    target_url    TEXT NOT NULL UNIQUE,
    store_id      TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Preserve existing LehLah/AppsFlyer attribution on Meesho product URLs.
CREATE TABLE IF NOT EXISTS lehlah_short_links (
    code          TEXT PRIMARY KEY,
    target_url    TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Successful EarnKaro conversions whose publisher ID and final supported
-- destination were verified at conversion time. This durable provenance lets
-- later Money Radar audits verify opaque provider short links without
-- assuming that every ekaro.in/fktr.in URL belongs to this account.
CREATE TABLE IF NOT EXISTS verified_earnkaro_links (
    url           TEXT PRIMARY KEY,
    publisher_id  TEXT NOT NULL,
    destination_url TEXT NOT NULL,
    verified_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_verified_earnkaro_publisher_time
    ON verified_earnkaro_links(publisher_id, verified_at);

-- Engagement polls are manually created and globally de-duplicated by a
-- normalized question. The creator id intentionally has no FK so deleting an
-- influencer cannot erase question history and permit a repeated poll later.
CREATE TABLE IF NOT EXISTS polls (
    id                         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_by_influencer_id   INTEGER NOT NULL,
    question                   TEXT NOT NULL,
    normalized_question        TEXT NOT NULL UNIQUE,
    options_json               TEXT NOT NULL,
    allow_multiple             INTEGER NOT NULL DEFAULT 0,
    created_at                 TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One durable queued/send record per poll/destination. Once claimed, a delivery
-- is never retried automatically: a timeout can happen after the platform
-- accepted a poll, so a retry could create a visible duplicate.
CREATE TABLE IF NOT EXISTS poll_deliveries (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    poll_id              INTEGER NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
    channel_id           INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    status               TEXT NOT NULL DEFAULT 'queued', -- queued|sending|posted|failed|skipped
    error                TEXT NOT NULL DEFAULT '',
    platform_message_id  TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at           TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(poll_id, channel_id)
);

-- Who did what: adds and edits (with the actor, their role and the IP). The
-- team can add and the admin can change, so this is the record of both.
CREATE TABLE IF NOT EXISTS team_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    actor      TEXT NOT NULL DEFAULT '',
    role       TEXT NOT NULL DEFAULT '',
    action     TEXT NOT NULL DEFAULT '',
    target     TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    ip         TEXT NOT NULL DEFAULT ''
);

-- Failed sign-ins, counted in the database so a restart does not hand an
-- attacker a fresh budget.
CREATE TABLE IF NOT EXISTS login_attempts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    scope      TEXT NOT NULL DEFAULT '',
    ip         TEXT NOT NULL DEFAULT '',
    at         REAL NOT NULL,
    ok         INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_login_attempts_scope ON login_attempts(scope, ip, at);
CREATE INDEX IF NOT EXISTS idx_team_audit_at ON team_audit(at);

-- One row per calendar day, written by `cli snapshot` (and by
-- `cli digest --send`). This is the hub's memory: without it the dashboard can
-- only ever show "right now", and nobody can tell whether delivery is getting
-- better or worse.
CREATE TABLE IF NOT EXISTS ops_snapshots (
    day            TEXT PRIMARY KEY,          -- YYYY-MM-DD (UTC)
    captured_at    TEXT NOT NULL,
    posted         INTEGER NOT NULL DEFAULT 0,
    failed         INTEGER NOT NULL DEFAULT 0,
    skipped        INTEGER NOT NULL DEFAULT 0,
    mirrored       INTEGER NOT NULL DEFAULT 0,
    attempts       INTEGER NOT NULL DEFAULT 0,
    ready          INTEGER NOT NULL DEFAULT 0,
    blocked        INTEGER NOT NULL DEFAULT 0,
    setup_percent  INTEGER NOT NULL DEFAULT 0,
    verdict        TEXT NOT NULL DEFAULT 'unknown',
    notes          TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_posts_retention ON posts(posted_at);
CREATE INDEX IF NOT EXISTS idx_channels_influencer ON channels(influencer_id);
CREATE INDEX IF NOT EXISTS idx_posts_sig ON posts(deal_sig, influencer_id);
CREATE INDEX IF NOT EXISTS idx_wa_influencer ON wa_sessions(influencer_id);
-- The dashboard reads mirror counts per channel for every creator; without
-- this, a hub with a few hundred channels scans the whole posts table each
-- time the command center refreshes.
CREATE INDEX IF NOT EXISTS idx_posts_channel_status ON posts(channel_id, status, posted_at);
CREATE INDEX IF NOT EXISTS idx_polls_creator_created ON polls(created_by_influencer_id, created_at);
CREATE INDEX IF NOT EXISTS idx_poll_deliveries_poll ON poll_deliveries(poll_id);

-- One row per creator and product: the link the creator's channel publishes.
-- The destination is stored UNTAGGED on purpose. The creator's tag (or sub-id)
-- is applied at click time, so a tag changed today still resolves correctly on
-- a link posted months ago, and no post can carry a stale attribution.
CREATE TABLE IF NOT EXISTS creator_links (
    code        TEXT PRIMARY KEY,
    network     TEXT NOT NULL,              -- amazon | generic
    creator_id  INTEGER NOT NULL,           -- no FK: earnings history outlives a creator
    channel_id  INTEGER NOT NULL DEFAULT 0,
    target_url  TEXT NOT NULL,              -- canonical, untagged destination
    merchant    TEXT NOT NULL,              -- host family checked again at click time
    sub_id      TEXT NOT NULL DEFAULT '',   -- per-creator attribution for non-Amazon networks
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    revoked_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_creator_links_creator ON creator_links(creator_id, created_at);

-- Every click, written before the redirect. Coarse on purpose: no IP address,
-- no cookie, no user agent stored - only what is needed to prove a channel
-- earns and to debug a bad link.
CREATE TABLE IF NOT EXISTS link_clicks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL,
    creator_id  INTEGER NOT NULL,
    channel_id  INTEGER NOT NULL DEFAULT 0,
    clicked_at  TEXT NOT NULL DEFAULT (datetime('now')),
    device      TEXT NOT NULL DEFAULT '',
    referrer    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_link_clicks_creator_time ON link_clicks(creator_id, clicked_at);
CREATE INDEX IF NOT EXISTS idx_link_clicks_code_time ON link_clicks(code, clicked_at);

-- What the network actually paid, per order. One row per network order id, so
-- importing the same report twice cannot pay a creator twice.
CREATE TABLE IF NOT EXISTS conversions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    network      TEXT NOT NULL,
    external_id  TEXT NOT NULL,             -- the network's order/transaction id
    creator_id   INTEGER NOT NULL,
    channel_id   INTEGER NOT NULL DEFAULT 0,
    link_code    TEXT NOT NULL DEFAULT '',
    order_value_paise  INTEGER NOT NULL DEFAULT 0,   -- money is integer paise, never a float
    commission_paise   INTEGER NOT NULL DEFAULT 0,
    currency     TEXT NOT NULL DEFAULT 'INR',
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending | approved | rejected
    occurred_at  TEXT NOT NULL DEFAULT '',
    imported_at  TEXT NOT NULL DEFAULT (datetime('now')),
    source       TEXT NOT NULL DEFAULT 'csv',      -- csv | api | manual
    UNIQUE(network, external_id)
);
CREATE INDEX IF NOT EXISTS idx_conversions_creator_time ON conversions(creator_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_conversions_status ON conversions(status, occurred_at);

-- A creator's own way in. The code is the credential, so it is minted at random
-- and can be revoked without touching their links or their earnings history.
CREATE TABLE IF NOT EXISTS creator_access (
    code        TEXT PRIMARY KEY,
    creator_id  INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    revoked_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_creator_access_creator ON creator_access(creator_id);

-- The deals the operator picked out of our own sources, in the order they were
-- added. One row per deal, so the same deal cannot be queued twice; where it
-- went is the posts table, which is also what stops a second post.
CREATE TABLE IF NOT EXISTS feed_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_sig    TEXT NOT NULL UNIQUE,        -- hash of the offer text
    deal_text   TEXT NOT NULL,               -- the offer as it will be posted, link untagged
    product_url TEXT NOT NULL DEFAULT '',
    network     TEXT NOT NULL DEFAULT '',    -- amazon | flipkart | other, as read when added
    source_ref  TEXT NOT NULL DEFAULT '',    -- which of our sources it came from
    created_by  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    archived_at TEXT
);

-- The code behind a creator's public QR. Separate from the sign-in code on
-- purpose: a printed QR is handed to an audience, and the sign-in code opens
-- the creator's own money page. Revoking this one leaves both untouched.
CREATE TABLE IF NOT EXISTS creator_share (
    code        TEXT PRIMARY KEY,
    creator_id  INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    revoked_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_creator_share_creator ON creator_share(creator_id);

-- What each creator brings to each platform. A creator's own Amazon tracking id
-- or Flipkart affid is THEIRS: Amazon forbids generating a tag under our account
-- for someone else, and Flipkart pays on their own affid. Nothing here falls back
-- to a shared account, and a platform that only makes links in its own portal is
-- recorded as manual rather than faked.
CREATE TABLE IF NOT EXISTS creator_platform_accounts (
    creator_id   INTEGER NOT NULL,
    platform     TEXT NOT NULL,            -- amazon | flipkart | meesho | earnkaro
    account_ref  TEXT NOT NULL DEFAULT '', -- their tag / affid
    extra_ref    TEXT NOT NULL DEFAULT '', -- affExtParam1/2 or a portal note
    verified_at  TEXT NOT NULL DEFAULT '',
    verified_note TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (creator_id, platform)
);

-- A flat fee per creator, never a share of commission: Amazon and Flipkart both
-- forbid offering consideration for using a Special Link, and a percentage is
-- the shape that comes closest to it.
CREATE TABLE IF NOT EXISTS creator_fees (
    creator_id   INTEGER PRIMARY KEY,
    flat_fee_paise INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _as_bool(value: Any, default: bool = False, unrestricted: bool = False) -> bool:
    """Normalize form/env/database boolean-like values without truthy-string bugs."""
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


def _connect() -> sqlite3.Connection:
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(config.DB_PATH), timeout=30.0)
    con.row_factory = sqlite3.Row
    # busy_timeout and synchronous are connection-local; WAL mode is enabled
    # once by init(), avoiding a journal-mode lock on every dashboard request.
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 30000")
    con.execute("PRAGMA synchronous = NORMAL")
    return con


# Path of the database whose schema this process has already ensured. Keyed by
# path (not just a flag) because the tests - and a fresh deploy - point
# config.DB_PATH at a different file within the same process.
_SCHEMA_READY_PATH: str | None = None


def ensure_schema() -> None:
    """Run :func:`init` once per database file, not once per insert.

    Importing an existing hub is a write-heavy path: without this, every
    ``add_influencer``/``add_channel`` replayed the full schema script and the
    whole migration list, which is the difference between a thousand-creator
    paste taking seconds and taking half a minute.
    """
    global _SCHEMA_READY_PATH
    resolved = str(config.DB_PATH)
    if _SCHEMA_READY_PATH == resolved:
        return
    init()
    _SCHEMA_READY_PATH = resolved


def init() -> None:
    """Create the schema (idempotent). Call once at startup."""
    global _SCHEMA_READY_PATH
    con = _connect()
    try:
        # WAL permits readers in the Flask UI while the worker records posts.
        # Apply it during initialization only, not on every short-lived connection.
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript(Schema)
        con.commit()
    finally:
        con.close()
    migrate()
    _SCHEMA_READY_PATH = str(config.DB_PATH)


def migrate() -> None:
    """Add columns introduced after the first deploy (safe to re-run)."""
    con = _connect()
    try:
        inf_cols = {r["name"] for r in con.execute("PRAGMA table_info(influencers)")}
        for col, ddl in (
            ("added_by", "TEXT NOT NULL DEFAULT ''"),
            ("telegram_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("whatsapp_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("insta_id", "TEXT NOT NULL DEFAULT ''"),
            ("phone_number", "TEXT NOT NULL DEFAULT ''"),
            ("price_filter", "TEXT NOT NULL DEFAULT 'all'"),
            ("allowed_sources", "TEXT NOT NULL DEFAULT ''"),
            ("bitly_api_key", "TEXT NOT NULL DEFAULT ''"),
            ("categories", "TEXT NOT NULL DEFAULT ''"),
            ("category_preferences", "TEXT NOT NULL DEFAULT ''"),
            ("posting_schedule", "TEXT NOT NULL DEFAULT ''"),
            ("only_amazon", "INTEGER NOT NULL DEFAULT 0"),
            ("allow_amazon", "INTEGER NOT NULL DEFAULT 1"),
            ("allow_earnkaro", "INTEGER NOT NULL DEFAULT 1"),
            ("allow_hypd", "INTEGER NOT NULL DEFAULT 1"),
            ("hypd_store_id", "TEXT NOT NULL DEFAULT '93944'"),
            ("custom_button_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("custom_button_text", "TEXT NOT NULL DEFAULT ''"),
            ("custom_button_url", "TEXT NOT NULL DEFAULT ''"),
            ("custom_button2_text", "TEXT NOT NULL DEFAULT ''"),
            ("custom_button2_url", "TEXT NOT NULL DEFAULT ''"),
            ("bot_state", "TEXT NOT NULL DEFAULT ''"),
            ("bot_note", "TEXT NOT NULL DEFAULT ''"),
            ("bot_checked_at", "TEXT NOT NULL DEFAULT ''"),
            ("min_deal_tier", "TEXT NOT NULL DEFAULT ''"),
            ("revenue_share_pct", "REAL NOT NULL DEFAULT 60"),
            ("autopost_enabled", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in inf_cols:
                try:
                    con.execute(f"ALTER TABLE influencers ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError as exc:
                    # Two app processes may initialize the same DB at once.
                    # Treat only the race where another process added this exact
                    # column as success; surface every other migration failure.
                    if "duplicate column name" not in str(exc).lower():
                        raise

        ch_cols = {r["name"] for r in con.execute("PRAGMA table_info(channels)")}
        for col, ddl in (
            ("role", "TEXT NOT NULL DEFAULT 'broadcast'"),
            ("amazon_override_tag", "TEXT NOT NULL DEFAULT ''"),
            ("strip_amazon", "INTEGER NOT NULL DEFAULT 0"),
            ("price_filter", "TEXT NOT NULL DEFAULT ''"),
            ("allowed_sources", "TEXT NOT NULL DEFAULT ''"),
            ("wa_session_key", "TEXT NOT NULL DEFAULT ''"),
            ("bitly_api_key", "TEXT NOT NULL DEFAULT ''"),
            ("categories", "TEXT NOT NULL DEFAULT ''"),
            ("posting_schedule", "TEXT NOT NULL DEFAULT ''"),
            ("only_amazon", "INTEGER NOT NULL DEFAULT 0"),
            ("allow_amazon", "INTEGER NOT NULL DEFAULT 1"),
            ("allow_earnkaro", "INTEGER NOT NULL DEFAULT 1"),
            ("allow_hypd", "INTEGER NOT NULL DEFAULT 1"),
            ("hypd_store_id", "TEXT NOT NULL DEFAULT '93944'"),
            ("custom_button_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("custom_button_text", "TEXT NOT NULL DEFAULT ''"),
            ("custom_button_url", "TEXT NOT NULL DEFAULT ''"),
            ("custom_button2_text", "TEXT NOT NULL DEFAULT ''"),
            ("custom_button2_url", "TEXT NOT NULL DEFAULT ''"),
            ("min_deal_tier", "TEXT NOT NULL DEFAULT ''"),
            # '' = inherit the global setting, '1' = mirror this channel's posts
            # into the creator's WhatsApp destinations, '0' = never mirror.
            ("mirror_whatsapp", "TEXT NOT NULL DEFAULT ''"),
            # The channel's own name ("LootZone Deals", "Ravi Loot Channel") as
            # WhatsApp/Telegram shows it. Stored when a chat is picked from the
            # paired phone's list, so every screen can show a name, not a JID.
            ("title", "TEXT NOT NULL DEFAULT ''"),
            ("admin_approval_status", "TEXT NOT NULL DEFAULT 'approved'"),
            ("approval_requested_by", "TEXT NOT NULL DEFAULT ''"),
            ("approval_reviewed_by", "TEXT NOT NULL DEFAULT ''"),
            ("approval_reviewed_at", "TEXT NOT NULL DEFAULT ''"),
            ("member_count", "INTEGER"),
            ("member_count_checked_at", "TEXT NOT NULL DEFAULT ''"),
            ("member_count_error", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in ch_cols:
                try:
                    con.execute(f"ALTER TABLE channels ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise

        posts_cols = {r["name"] for r in con.execute("PRAGMA table_info(posts)")}
        for col, ddl in (
            ("deal_text", "TEXT NOT NULL DEFAULT ''"),
            ("mirror_source_id", "INTEGER NOT NULL DEFAULT 0"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
            # Why a post differs from its source (dropped product blocks for a
            # switched-off network, promo lines removed, a fidelity warning).
            ("note", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in posts_cols:
                try:
                    con.execute(f"ALTER TABLE posts ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise

        wa_cols = {r["name"] for r in con.execute("PRAGMA table_info(wa_sessions)")}
        for col, ddl in (
            ("pairing_phone", "TEXT NOT NULL DEFAULT ''"),
            ("pairing_code", "TEXT NOT NULL DEFAULT ''"),
            ("pairing_error", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in wa_cols:
                try:
                    con.execute(f"ALTER TABLE wa_sessions ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise

        deferred_cols = {r["name"] for r in con.execute("PRAGMA table_info(deferred_deals)")}
        if deferred_cols and "source_token" not in deferred_cols:
            try:
                con.execute("ALTER TABLE deferred_deals ADD COLUMN source_token TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

        if deferred_cols and "detail" not in deferred_cols:
            try:
                con.execute("ALTER TABLE deferred_deals ADD COLUMN detail TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

        activity_cols = {r["name"] for r in con.execute("PRAGMA table_info(source_activity)")}
        if activity_cols and "source_name" not in activity_cols:
            try:
                con.execute("ALTER TABLE source_activity ADD COLUMN source_name TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

        # Same indexes for databases created before they existed in the schema.
        try:
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_posts_channel_status "
                "ON posts(channel_id, status, posted_at)"
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_channels_approval_status "
                "ON channels(admin_approval_status, id DESC)"
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_channels_platform_status "
                "ON channels(platform, status, id DESC)"
            )
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise

        con.commit()
    finally:
        con.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ----------------------------- influencers -----------------------------

DEAL_TIERS = {"S", "A", "B", "C"}


def _clean_deal_tier(value: str | None) -> str:
    """Normalise a quality tier; empty string means "use the global default"."""
    tier = str(value or "").strip().upper()
    return tier if tier in DEAL_TIERS else ""


def _clean_mirror_flag(value: Any) -> str:
    """Tri-state mirror switch: '' inherits the global setting, else '1'/'0'."""
    raw = str(value if value is not None else "").strip().lower()
    if raw in {"", "default", "inherit"}:
        return ""
    if raw in {"1", "true", "yes", "on", "enabled"}:
        return "1"
    if raw in {"0", "false", "no", "off", "disabled", "none"}:
        return "0"
    return ""


def add_influencer(name: str, amazon_tag: str = config.AMAZON_ASSOCIATE_TAG,
                   added_by: str = "",
                   handle: str = "", notes: str = "",
                   use_dummy_sources: bool = False,
                   telegram_enabled: bool = True, whatsapp_enabled: bool = True,
                   insta_id: str = "", phone_number: str = "",
                   price_filter: str = "all", allowed_sources: str = "",
                   bitly_api_key: str = "", categories: str = "",
                   posting_schedule: str = "", only_amazon: bool = False,
                   allow_amazon: bool = True, allow_earnkaro: bool = True,
                   allow_hypd: bool = True, hypd_store_id: str | None = None,
                   min_deal_tier: str = "", custom_button_enabled: bool = False,
                   custom_button_text: str = "", custom_button_url: str = "",
                   custom_button2_text: str = "", custom_button2_url: str = "") -> int:
    # Ensure schema exists for fresh DBs (pytest tmp_path without explicit init)
    try:
        ensure_schema()
    except Exception:
        pass
    con = _connect()
    try:
        try:
            global_hypd = con.execute(
                "SELECT val FROM global_settings WHERE key='hypd_store_id'"
            ).fetchone()
        except Exception:
            global_hypd = None
        effective_hypd_store_id = (
            str(hypd_store_id or "").strip()
            or (str(global_hypd["val"] or "").strip() if global_hypd else "")
            or config.HYPD_STORE_ID
        )
        cur = con.execute(
            "INSERT INTO influencers "
            "(name, handle, amazon_tag, notes, use_dummy_sources, telegram_enabled, whatsapp_enabled, insta_id, phone_number, price_filter, allowed_sources, bitly_api_key, categories, posting_schedule, only_amazon, allow_amazon, allow_earnkaro, allow_hypd, hypd_store_id, min_deal_tier, added_by, custom_button_enabled, custom_button_text, custom_button_url, custom_button2_text, custom_button2_url) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (name.strip(), handle.strip(), (amazon_tag or "").strip() or config.AMAZON_ASSOCIATE_TAG,
             notes.strip(), 1 if _as_bool(use_dummy_sources) else 0,
             1 if _as_bool(telegram_enabled, default=True) else 0,
             1 if _as_bool(whatsapp_enabled, default=True) else 0, insta_id.strip(),
             phone_number.strip(), price_filter.strip() or "all", allowed_sources.strip(), bitly_api_key.strip(),
             categories.strip(), posting_schedule.strip(), 1 if _as_bool(only_amazon) else 0,
             1 if _as_bool(allow_amazon, default=True, unrestricted=True) else 0,
             1 if _as_bool(allow_earnkaro, default=True, unrestricted=True) else 0,
             1 if _as_bool(allow_hypd, default=True, unrestricted=True) else 0,
             effective_hypd_store_id, _clean_deal_tier(min_deal_tier),
             str(added_by or "").strip()[:60],
             1 if _as_bool(custom_button_enabled) else 0, custom_button_text.strip(),
             custom_button_url.strip(), custom_button2_text.strip(), custom_button2_url.strip()),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def update_influencer(influencer_id: int, name: str | None = None,
                      amazon_tag: str | None = None, handle: str | None = None,
                      insta_id: str | None = None, phone_number: str | None = None,
                      price_filter: str | None = None, allowed_sources: str | None = None,
                      bitly_api_key: str | None = None, categories: str | None = None,
                      posting_schedule: str | None = None, only_amazon: bool | None = None,
                      allow_amazon: bool | None = None, allow_earnkaro: bool | None = None,
                      allow_hypd: bool | None = None, hypd_store_id: str | None = None,
                      custom_button_enabled: bool | None = None,
                      custom_button_text: str | None = None,
                      custom_button_url: str | None = None,
                      custom_button2_text: str | None = None,
                      custom_button2_url: str | None = None,
                      notes: str | None = None, active: bool | None = None,
                      min_deal_tier: str | None = None,
                      category_preferences: str | None = None) -> None:
    con = _connect()
    try:
        updates = []
        params = []
        if name is not None:
            updates.append("name=?")
            params.append(name.strip())
        if amazon_tag is not None:
            updates.append("amazon_tag=?")
            params.append(amazon_tag.strip() or config.AMAZON_ASSOCIATE_TAG)
        if handle is not None:
            updates.append("handle=?")
            params.append(handle.strip())
        if insta_id is not None:
            updates.append("insta_id=?")
            params.append(insta_id.strip())
        if phone_number is not None:
            updates.append("phone_number=?")
            params.append(phone_number.strip())
        if price_filter is not None:
            updates.append("price_filter=?")
            params.append(price_filter.strip())
        if allowed_sources is not None:
            updates.append("allowed_sources=?")
            params.append(allowed_sources.strip())
        if bitly_api_key is not None:
            updates.append("bitly_api_key=?")
            params.append(bitly_api_key.strip())
        if categories is not None:
            updates.append("categories=?")
            params.append(categories.strip())
        if category_preferences is not None:
            from .category_preferences import parse
            validated = parse(category_preferences)
            updates.append("category_preferences=?")
            params.append(json.dumps(validated, sort_keys=True))
        if posting_schedule is not None:
            updates.append("posting_schedule=?")
            params.append(posting_schedule.strip())
        if only_amazon is not None:
            updates.append("only_amazon=?")
            params.append(1 if _as_bool(only_amazon) else 0)
        if allow_amazon is not None:
            updates.append("allow_amazon=?")
            params.append(1 if _as_bool(allow_amazon, default=True, unrestricted=True) else 0)
        if allow_earnkaro is not None:
            updates.append("allow_earnkaro=?")
            params.append(1 if _as_bool(allow_earnkaro, default=True, unrestricted=True) else 0)
        if allow_hypd is not None:
            updates.append("allow_hypd=?")
            params.append(1 if _as_bool(allow_hypd, default=True, unrestricted=True) else 0)
        if hypd_store_id is not None:
            updates.append("hypd_store_id=?")
            params.append(hypd_store_id.strip())
        if custom_button_enabled is not None:
            updates.append("custom_button_enabled=?")
            params.append(1 if _as_bool(custom_button_enabled) else 0)
        if custom_button_text is not None:
            updates.append("custom_button_text=?")
            params.append(custom_button_text.strip())
        if custom_button_url is not None:
            updates.append("custom_button_url=?")
            params.append(custom_button_url.strip())
        if custom_button2_text is not None:
            updates.append("custom_button2_text=?")
            params.append(custom_button2_text.strip())
        if custom_button2_url is not None:
            updates.append("custom_button2_url=?")
            params.append(custom_button2_url.strip())
        if notes is not None:
            updates.append("notes=?")
            params.append(notes.strip())
        if min_deal_tier is not None:
            updates.append("min_deal_tier=?")
            params.append(_clean_deal_tier(min_deal_tier))
        if active is not None:
            updates.append("active=?")
            params.append(1 if _as_bool(active) else 0)
        if updates:
            params.append(influencer_id)
            con.execute(f"UPDATE influencers SET {', '.join(updates)} WHERE id=?", params)
            con.commit()
    finally:
        con.close()


def update_inherited_channel_hypd_store_ids(
    influencer_id: int, previous_store_id: str, new_store_id: str
) -> None:
    """Propagate a profile Store ID change to channels using the old profile value.

    Distinct channel-specific Store IDs are left intact. A channel whose ID
    matched the previous profile default is treated as inheriting that value.
    """
    previous = (previous_store_id or "").strip()
    new = (new_store_id or "").strip()
    if previous == new:
        return
    con = _connect()
    try:
        con.execute(
            "UPDATE channels SET hypd_store_id=? WHERE influencer_id=? "
            "AND (TRIM(COALESCE(hypd_store_id, ''))='' OR TRIM(hypd_store_id)=?)",
            (new, influencer_id, previous),
        )
        con.commit()
    finally:
        con.close()


def set_channel_flags(influencer_id: int, telegram_enabled: bool | None = None,
                      whatsapp_enabled: bool | None = None) -> None:
    con = _connect()
    try:
        if telegram_enabled is not None:
            con.execute("UPDATE influencers SET telegram_enabled=? WHERE id=?",
                        (1 if _as_bool(telegram_enabled, default=True) else 0, influencer_id))
        if whatsapp_enabled is not None:
            con.execute("UPDATE influencers SET whatsapp_enabled=? WHERE id=?",
                        (1 if _as_bool(whatsapp_enabled, default=True) else 0, influencer_id))
        con.commit()
    finally:
        con.close()


def get_influencer(influencer_id: int) -> Optional[dict]:
    con = _connect()
    try:
        row = con.execute("SELECT * FROM influencers WHERE id=?", (influencer_id,)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def list_influencers(active_only: bool = False, added_by: str = "") -> list[dict]:
    """All creators, or only the ones a given team member added.

    ``added_by`` is how the team page answers "what did I add?" without giving
    the team access to anything they did not create.
    """
    con = _connect()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("active=1")
        if str(added_by or "").strip():
            clauses.append("added_by=?")
            params.append(str(added_by).strip())
        sql = "SELECT * FROM influencers"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def set_influencer_active(influencer_id: int, active: bool) -> None:
    con = _connect()
    try:
        con.execute("UPDATE influencers SET active=? WHERE id=?",
                    (1 if _as_bool(active) else 0, influencer_id))
        con.commit()
    finally:
        con.close()


def set_allowed_sources_for_unset(token: str) -> int:
    """Point every creator with **no** source selection at ``token``.

    An empty ``allowed_sources`` has always meant "every source in the hub"; the
    operator's rule is that a creator with nothing chosen should read the hub
    default instead. Because that flips a long-standing meaning, it only ever
    happens through the one-click button on ``/setup`` — this function is that
    click, and it touches nothing but rows that are still blank. A creator whose
    value is ``all``/``any``/``*`` asked for every source on purpose and is left
    alone.
    """
    value = str(token or "").strip()
    if not value:
        return 0
    con = _connect()
    try:
        cursor = con.execute(
            "UPDATE influencers SET allowed_sources=? "
            "WHERE TRIM(COALESCE(allowed_sources, ''))=''",
            (value,),
        )
        con.commit()
        return int(cursor.rowcount or 0)
    finally:
        con.close()


def set_use_dummy_sources(influencer_id: int, use_dummy: bool) -> None:
    con = _connect()
    try:
        con.execute("UPDATE influencers SET use_dummy_sources=? WHERE id=?",
                    (1 if _as_bool(use_dummy) else 0, influencer_id))
        con.commit()
    finally:
        con.close()


# ------------------------------ channels -------------------------------

def add_channel(influencer_id: int, platform: str, identifier: str,
                invite_link: str = "", status: str = "pending",
                role: str = "broadcast",
                amazon_override_tag: str = "",
                strip_amazon: bool = False,
                price_filter: str = "",
                allowed_sources: str = "",
                wa_session_key: str = "",
                bitly_api_key: str = "",
                categories: str = "",
                posting_schedule: str = "",
                only_amazon: bool = False,
                allow_amazon: bool = True,
                allow_earnkaro: bool = True,
                allow_hypd: bool = True,
                hypd_store_id: str | None = None,
                custom_button_enabled: bool = False,
                custom_button_text: str = "",
                custom_button_url: str = "",
                custom_button2_text: str = "",
                custom_button2_url: str = "",
                min_deal_tier: str = "",
                mirror_whatsapp: str = "",
                title: str = "") -> int:
    con = _connect()
    try:
        profile = con.execute(
            "SELECT hypd_store_id FROM influencers WHERE id=?", (influencer_id,)
        ).fetchone()
        profile_store_id = (
            str(profile["hypd_store_id"] or "").strip() if profile else ""
        )
        effective_hypd_store_id = (
            str(hypd_store_id or "").strip()
            or profile_store_id
            or config.HYPD_STORE_ID
        )
        cur = con.execute(
            "INSERT INTO channels (influencer_id, platform, identifier, invite_link, status, role, amazon_override_tag, strip_amazon, price_filter, allowed_sources, wa_session_key, bitly_api_key, categories, posting_schedule, only_amazon, allow_amazon, allow_earnkaro, allow_hypd, hypd_store_id, custom_button_enabled, custom_button_text, custom_button_url, custom_button2_text, custom_button2_url, min_deal_tier, mirror_whatsapp, title) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (influencer_id, platform, identifier.strip(), invite_link.strip(), status, role,
             amazon_override_tag.strip(), 1 if _as_bool(strip_amazon, unrestricted=False) else 0, price_filter.strip(), allowed_sources.strip(),
             wa_session_key.strip(), bitly_api_key.strip(), categories.strip(), posting_schedule.strip(),
             1 if _as_bool(only_amazon) else 0,
             1 if _as_bool(allow_amazon, default=True, unrestricted=True) else 0,
             1 if _as_bool(allow_earnkaro, default=True, unrestricted=True) else 0,
             1 if _as_bool(allow_hypd, default=True, unrestricted=True) else 0,
             effective_hypd_store_id,
             1 if _as_bool(custom_button_enabled) else 0, custom_button_text.strip(), custom_button_url.strip(),
             custom_button2_text.strip(), custom_button2_url.strip(),
             _clean_deal_tier(min_deal_tier), _clean_mirror_flag(mirror_whatsapp),
             str(title or "").strip()[:120]),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def update_channel_details(channel_id: int, identifier: str | None = None,
                           role: str | None = None, invite_link: str | None = None,
                           status: str | None = None,
                           amazon_override_tag: str | None = None,
                           strip_amazon: bool | None = None,
                           price_filter: str | None = None,
                           allowed_sources: str | None = None,
                           wa_session_key: str | None = None,
                           bitly_api_key: str | None = None,
                           categories: str | None = None,
                           posting_schedule: str | None = None,
                           only_amazon: bool | None = None,
                           allow_amazon: bool | None = None,
                           allow_earnkaro: bool | None = None,
                           allow_hypd: bool | None = None,
                           hypd_store_id: str | None = None,
                           custom_button_enabled: bool | None = None,
                           custom_button_text: str | None = None,
                           custom_button_url: str | None = None,
                           custom_button2_text: str | None = None,
                           custom_button2_url: str | None = None,
                           min_deal_tier: str | None = None,
                           mirror_whatsapp: str | None = None,
                           title: str | None = None) -> None:
    con = _connect()
    try:
        updates = []
        params = []
        if identifier is not None:
            updates.append("identifier=?")
            params.append(identifier.strip())
        if role is not None:
            updates.append("role=?")
            params.append(role.strip())
        if invite_link is not None:
            updates.append("invite_link=?")
            params.append(invite_link.strip())
        if status is not None:
            updates.append("status=?")
            params.append(status.strip())
        if amazon_override_tag is not None:
            updates.append("amazon_override_tag=?")
            params.append(amazon_override_tag.strip())
        if strip_amazon is not None:
            updates.append("strip_amazon=?")
            params.append(1 if _as_bool(strip_amazon, unrestricted=False) else 0)
        if price_filter is not None:
            updates.append("price_filter=?")
            params.append(price_filter.strip())
        if allowed_sources is not None:
            updates.append("allowed_sources=?")
            params.append(allowed_sources.strip())
        if wa_session_key is not None:
            updates.append("wa_session_key=?")
            params.append(wa_session_key.strip())
        if bitly_api_key is not None:
            updates.append("bitly_api_key=?")
            params.append(bitly_api_key.strip())
        if categories is not None:
            updates.append("categories=?")
            params.append(categories.strip())
        if posting_schedule is not None:
            updates.append("posting_schedule=?")
            params.append(posting_schedule.strip())
        if only_amazon is not None:
            updates.append("only_amazon=?")
            params.append(1 if _as_bool(only_amazon) else 0)
        if allow_amazon is not None:
            updates.append("allow_amazon=?")
            params.append(1 if _as_bool(allow_amazon, default=True, unrestricted=True) else 0)
        if allow_earnkaro is not None:
            updates.append("allow_earnkaro=?")
            params.append(1 if _as_bool(allow_earnkaro, default=True, unrestricted=True) else 0)
        if allow_hypd is not None:
            updates.append("allow_hypd=?")
            params.append(1 if _as_bool(allow_hypd, default=True, unrestricted=True) else 0)
        if hypd_store_id is not None:
            updates.append("hypd_store_id=?")
            params.append(hypd_store_id.strip())
        if custom_button_enabled is not None:
            updates.append("custom_button_enabled=?")
            params.append(1 if _as_bool(custom_button_enabled) else 0)
        if custom_button_text is not None:
            updates.append("custom_button_text=?")
            params.append(custom_button_text.strip())
        if custom_button_url is not None:
            updates.append("custom_button_url=?")
            params.append(custom_button_url.strip())
        if custom_button2_text is not None:
            updates.append("custom_button2_text=?")
            params.append(custom_button2_text.strip())
        if custom_button2_url is not None:
            updates.append("custom_button2_url=?")
            params.append(custom_button2_url.strip())
        if min_deal_tier is not None:
            updates.append("min_deal_tier=?")
            params.append(_clean_deal_tier(min_deal_tier))
        if title is not None:
            updates.append("title=?")
            params.append(str(title).strip()[:120])
        if mirror_whatsapp is not None:
            updates.append("mirror_whatsapp=?")
            params.append(_clean_mirror_flag(mirror_whatsapp))
        if updates:
            params.append(channel_id)
            con.execute(f"UPDATE channels SET {', '.join(updates)} WHERE id=?", params)
            if status == "active":
                con.execute("DELETE FROM delivery_failures WHERE channel_id=?", (channel_id,))
            con.commit()
    finally:
        con.close()


def search_influencers(query: str = "") -> list[dict]:
    """Search influencers by ID, Phone Number, Name, Instagram ID, Amazon Tag, or Handle."""
    q = query.strip()
    if not q:
        return list_influencers()
    con = _connect()
    try:
        sql = """
        SELECT * FROM influencers
        WHERE id = ?
           OR phone_number LIKE ?
           OR name LIKE ?
           OR insta_id LIKE ?
           OR amazon_tag LIKE ?
           OR handle LIKE ?
        ORDER BY id
        """
        id_val = int(q) if q.isdigit() else -1
        like_val = f"%{q}%"
        rows = con.execute(sql, (id_val, like_val, like_val, like_val, like_val, like_val)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def get_channel(influencer_id: int, role: str, platform: str | None = None) -> dict | None:
    con = _connect()
    try:
        if platform:
            row = con.execute(
                "SELECT * FROM channels WHERE influencer_id=? AND role=? AND platform=? "
                "ORDER BY id DESC LIMIT 1",
                (influencer_id, role, platform)).fetchone()
        else:
            row = con.execute(
                "SELECT * FROM channels WHERE influencer_id=? AND role=? "
                "ORDER BY id DESC LIMIT 1",
                (influencer_id, role)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def get_channel_by_id(channel_id: int) -> dict | None:
    con = _connect()
    try:
        row = con.execute("SELECT * FROM channels WHERE id=?", (int(channel_id),)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def search_channel_manager(
    *, query: str = "", platform: str = "", status: str = "",
    approval: str = "", category: str = "", source: str = "",
    min_members: int | None = None, max_members: int | None = None,
    added_from: str = "", added_to: str = "", count_state: str = "",
    sort: str = "newest", limit: int = 50, offset: int = 0,
) -> tuple[list[dict], int]:
    """Filter/paginate channels in SQL, keeping large channel fleets bounded."""
    clauses: list[str] = []
    params: list[object] = []
    q = str(query or "").strip()[:120]
    if q:
        clauses.append("(c.identifier LIKE ? OR c.title LIKE ? OR i.name LIKE ? OR i.added_by LIKE ? OR c.approval_requested_by LIKE ?)")
        like = f"%{q}%"
        params.extend([like] * 5)
    platform = str(platform or "").strip().lower()
    if platform in {"telegram", "whatsapp_group", "whatsapp_channel"}:
        clauses.append("c.platform=?")
        params.append(platform)
    status = str(status or "").strip().lower()
    if status and status != "all":
        clauses.append("lower(c.status)=?")
        params.append(status[:40])
    approval = str(approval or "").strip().lower()
    if approval in {"pending", "approved", "rejected"}:
        clauses.append("lower(c.admin_approval_status)=?")
        params.append(approval)
    category = str(category or "").strip().lower()[:50]
    if category:
        clauses.append("lower(CASE WHEN trim(c.categories)='' THEN i.categories ELSE c.categories END) LIKE ?")
        params.append(f"%{category}%")
    source = str(source or "").strip().lower()[:120]
    if source:
        clauses.append("lower(CASE WHEN trim(c.allowed_sources)='' THEN i.allowed_sources ELSE c.allowed_sources END) LIKE ?")
        params.append(f"%{source}%")
    if min_members is not None:
        clauses.append("c.member_count >= ?")
        params.append(max(0, min(1_000_000_000, int(min_members))))
    if max_members is not None:
        clauses.append("c.member_count <= ?")
        params.append(max(0, min(1_000_000_000, int(max_members))))
    if added_from:
        clauses.append("date(c.created_at, '+5 hours', '+30 minutes') >= ?")
        params.append(str(added_from)[:10])
    if added_to:
        clauses.append("date(c.created_at, '+5 hours', '+30 minutes') <= ?")
        params.append(str(added_to)[:10])
    count_state = str(count_state or "").strip().lower()
    if count_state == "missing":
        clauses.append("c.member_count IS NULL")
    elif count_state == "stale":
        clauses.append("c.member_count IS NOT NULL AND (datetime(c.member_count_checked_at) IS NULL OR datetime(c.member_count_checked_at) < datetime('now', '-30 days'))")
    elif count_state == "fresh":
        clauses.append("c.member_count IS NOT NULL AND datetime(c.member_count_checked_at) >= datetime('now', '-30 days')")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    size = max(1, min(2000, int(limit or 50)))
    start = max(0, int(offset or 0))
    sort_order = {
        "newest": "c.created_at DESC, c.id DESC",
        "oldest": "CASE WHEN trim(c.created_at)='' THEN 1 ELSE 0 END, c.created_at ASC, c.id ASC",
        "members_desc": "c.member_count DESC, c.id DESC",
        "members_asc": "CASE WHEN c.member_count IS NULL THEN 1 ELSE 0 END, c.member_count ASC, c.id DESC",
        "creator": "lower(i.name) ASC, c.id DESC",
    }.get(str(sort or "newest").strip().lower(), "c.created_at DESC, c.id DESC")
    con = _connect()
    try:
        total = int(con.execute(
            f"SELECT COUNT(*) AS n FROM channels c JOIN influencers i ON i.id=c.influencer_id{where}",
            params,
        ).fetchone()["n"])
        rows = con.execute(
            "SELECT c.*, i.name AS influencer_name, i.added_by AS creator_added_by, "
            "i.created_at AS creator_created_at, "
            "COALESCE(NULLIF(c.categories,''), i.categories, '') AS effective_categories, "
            "COALESCE(NULLIF(c.allowed_sources,''), i.allowed_sources, '') AS effective_sources "
            "FROM channels c JOIN influencers i ON i.id=c.influencer_id"
            + where
            + " ORDER BY CASE lower(c.admin_approval_status) WHEN 'pending' THEN 0 "
              "WHEN 'rejected' THEN 1 ELSE 2 END, " + sort_order + " LIMIT ? OFFSET ?",
            [*params, size, start],
        ).fetchall()
        return [dict(row) for row in rows], total
    finally:
        con.close()


def request_channel_approval(channel_id: int, requester: str) -> None:
    """Mark a new team-submitted destination as blocked pending owner review."""
    con = _connect()
    try:
        con.execute(
            "UPDATE channels SET admin_approval_status='pending', "
            "status=CASE WHEN platform='telegram' THEN 'pending_approval' ELSE 'pending' END, "
            "approval_requested_by=?, approval_reviewed_by='', approval_reviewed_at='' WHERE id=?",
            (str(requester or "")[:60], int(channel_id)),
        )
        con.commit()
    finally:
        con.close()


def review_channel_approval(channel_id: int, decision: str, reviewer: str) -> dict | None:
    """Admin approval gate for team-submitted channels; never auto-activate WA."""
    choice = str(decision or "").strip().lower()
    if choice not in {"approved", "rejected"}:
        raise ValueError("decision must be approved or rejected")
    con = _connect()
    try:
        row = con.execute("SELECT * FROM channels WHERE id=?", (int(channel_id),)).fetchone()
        if not row:
            return None
        channel = dict(row)
        if choice == "approved":
            new_status = "pending" if channel["platform"] in {"whatsapp_group", "whatsapp_channel"} else "ready"
        else:
            new_status = "rejected"
        reviewed_at = _now()
        con.execute(
            "UPDATE channels SET admin_approval_status=?, approval_reviewed_by=?, "
            "approval_reviewed_at=?, status=? WHERE id=?",
            (choice, str(reviewer or "")[:60], reviewed_at, new_status, int(channel_id)),
        )
        con.commit()
        channel.update({
            "admin_approval_status": choice,
            "approval_reviewed_by": str(reviewer or "")[:60],
            "approval_reviewed_at": reviewed_at,
            "status": new_status,
        })
        return channel
    finally:
        con.close()


def record_channel_member_count(channel_id: int, count: int | None, error: str = "") -> None:
    """Cache a verified platform count and its refresh time/error."""
    clean_count = None if count is None else max(0, int(count))
    con = _connect()
    try:
        message = str(error or "")[:240]
        if message:
            # Keep the last known-good count/time visible when a transient
            # platform error prevents this refresh; never turn an outage into 0.
            con.execute(
                "UPDATE channels SET member_count_error=? WHERE id=?",
                (message, int(channel_id)),
            )
        elif clean_count is not None:
            con.execute(
                "UPDATE channels SET member_count=?, member_count_checked_at=?, "
                "member_count_error='' WHERE id=?",
                (clean_count, _now(), int(channel_id)),
            )
        else:
            con.execute(
                "UPDATE channels SET member_count=NULL, member_count_checked_at=?, "
                "member_count_error='' WHERE id=?",
                (_now(), int(channel_id)),
            )
        con.commit()
    finally:
        con.close()


def list_channels(influencer_id: Optional[int] = None) -> list[dict]:
    con = _connect()
    try:
        if influencer_id is None:
            return [dict(r) for r in con.execute("SELECT * FROM channels ORDER BY id").fetchall()]
        return [dict(r) for r in con.execute(
            "SELECT * FROM channels WHERE influencer_id=? ORDER BY id", (influencer_id,)).fetchall()]
    finally:
        con.close()


def delete_channel(channel_id: int) -> None:
    con = _connect()
    try:
        con.execute("DELETE FROM channels WHERE id=?", (channel_id,))
        con.commit()
    finally:
        con.close()


def delete_influencer(influencer_id: int) -> None:
    con = _connect()
    try:
        con.execute("DELETE FROM influencers WHERE id=?", (influencer_id,))
        con.commit()
    finally:
        con.close()


def _poll_questions_near_duplicate(existing: str, candidate: str) -> bool:
    """Catch high-confidence rewordings without blocking short/common prompts."""
    if not existing or not candidate:
        return False
    if existing == candidate:
        return True
    if min(len(existing), len(candidate)) < 28:
        return False
    existing_words = set(existing.split())
    candidate_words = set(candidate.split())
    if min(len(existing_words), len(candidate_words)) < 4:
        return False
    word_overlap = len(existing_words & candidate_words) / max(
        len(existing_words), len(candidate_words)
    )
    char_similarity = difflib.SequenceMatcher(
        None, existing, candidate, autojunk=False
    ).ratio()
    return word_overlap >= 0.78 and char_similarity >= 0.86


def create_poll_question(
    influencer_id: int,
    question: str,
    normalized_question: str,
    options: list[str],
    allow_multiple: bool = False,
    channel_ids: Iterable[int] = (),
) -> dict:
    """Atomically save a globally unique poll question.

    The normalized string is unique across all profiles and destinations. A
    conservative fuzzy check also blocks near-identical long prompts, while
    intentionally leaving short/common prompts alone to avoid false positives.
    """
    question = str(question or "").strip()
    normalized = str(normalized_question or "").strip()
    if not question or not normalized:
        raise ValueError("A poll question is required")
    if len(options) < 2:
        raise ValueError("A poll needs at least two answer options")

    options_json = json.dumps([str(option) for option in options], ensure_ascii=False)
    destination_ids = list(dict.fromkeys(int(channel_id) for channel_id in channel_ids))
    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        for channel_id in destination_ids:
            owner = con.execute(
                "SELECT influencer_id FROM channels WHERE id=?", (channel_id,)
            ).fetchone()
            if not owner or int(owner["influencer_id"]) != int(influencer_id):
                raise ValueError("Poll destinations must belong to the selected influencer")

        rows = con.execute(
            "SELECT id, question, normalized_question FROM polls ORDER BY id DESC"
        ).fetchall()
        for row in rows:
            prior_normalized = str(row["normalized_question"] or "")
            exact = prior_normalized == normalized
            near = not exact and _poll_questions_near_duplicate(prior_normalized, normalized)
            if exact or near:
                con.rollback()
                return {
                    "created": False,
                    "poll_id": int(row["id"]),
                    "existing_question": str(row["question"]),
                    "duplicate_kind": "exact" if exact else "similar",
                }

        created_at = _now()
        cur = con.execute(
            "INSERT INTO polls "
            "(created_by_influencer_id, question, normalized_question, options_json, allow_multiple, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                int(influencer_id), question, normalized, options_json,
                1 if _as_bool(allow_multiple, default=False) else 0, created_at,
            ),
        )
        poll_id = int(cur.lastrowid)
        con.executemany(
            "INSERT INTO poll_deliveries "
            "(poll_id, channel_id, status, created_at, updated_at) "
            "VALUES (?, ?, 'queued', ?, ?)",
            [(poll_id, channel_id, created_at, created_at) for channel_id in destination_ids],
        )
        con.commit()
        return {
            "created": True,
            "poll_id": poll_id,
            "destination_count": len(destination_ids),
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def claim_next_poll_delivery() -> dict | None:
    """Atomically move the oldest queued poll destination to ``sending``."""
    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT d.id AS delivery_id, d.poll_id, d.channel_id, "
            "p.question, p.options_json, p.allow_multiple, "
            "c.influencer_id AS channel_influencer_id, c.platform AS channel_platform, "
            "c.identifier AS channel_identifier, c.role AS channel_role, "
            "c.status AS channel_status, c.admin_approval_status AS channel_admin_approval_status, "
            "c.wa_session_key, c.posting_schedule AS channel_posting_schedule, "
            "i.active AS influencer_active, i.telegram_enabled AS influencer_telegram_enabled, "
            "i.whatsapp_enabled AS influencer_whatsapp_enabled, "
            "i.posting_schedule AS influencer_posting_schedule "
            "FROM poll_deliveries d "
            "JOIN polls p ON p.id=d.poll_id "
            "JOIN channels c ON c.id=d.channel_id "
            "JOIN influencers i ON i.id=c.influencer_id "
            "WHERE d.status='queued' ORDER BY d.id LIMIT 1"
        ).fetchone()
        if not row:
            con.commit()
            return None

        cur = con.execute(
            "UPDATE poll_deliveries SET status='sending', updated_at=? "
            "WHERE id=? AND status='queued'",
            (_now(), int(row["delivery_id"])),
        )
        if cur.rowcount != 1:
            con.rollback()
            return None
        con.commit()
        result = dict(row)
        try:
            result["options"] = json.loads(result.pop("options_json"))
        except (TypeError, json.JSONDecodeError):
            result["options"] = []
            result.pop("options_json", None)
        return result
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def finish_poll_delivery(
    poll_id: int,
    channel_id: int,
    status: str,
    *,
    error: str = "",
    platform_message_id: str = "",
) -> None:
    """Persist a final delivery result; failures are not blindly retried."""
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in {"posted", "failed", "skipped"}:
        raise ValueError("Poll delivery status must be posted, failed, or skipped")
    con = _connect()
    try:
        con.execute(
            "UPDATE poll_deliveries SET status=?, error=?, platform_message_id=?, updated_at=? "
            "WHERE poll_id=? AND channel_id=?",
            (
                normalized_status, str(error or "")[:500],
                str(platform_message_id or "")[:200], _now(),
                int(poll_id), int(channel_id),
            ),
        )
        con.commit()
    finally:
        con.close()


def list_recent_polls(influencer_id: int, limit: int = 8) -> list[dict]:
    """Return an influencer's newest poll records with aggregate send outcomes."""
    safe_limit = max(1, min(50, int(limit)))
    con = _connect()
    try:
        rows = con.execute(
            "SELECT p.id, p.question, p.options_json, p.allow_multiple, p.created_at, "
            "COUNT(d.id) AS destination_count, "
            "COALESCE(SUM(CASE WHEN d.status='posted' THEN 1 ELSE 0 END), 0) AS posted_count, "
            "COALESCE(SUM(CASE WHEN d.status='failed' THEN 1 ELSE 0 END), 0) AS failed_count, "
            "COALESCE(SUM(CASE WHEN d.status IN ('queued', 'sending') THEN 1 ELSE 0 END), 0) AS pending_count, "
            "COALESCE(SUM(CASE WHEN d.status='skipped' THEN 1 ELSE 0 END), 0) AS skipped_count, "
            "GROUP_CONCAT(CASE WHEN d.id IS NOT NULL THEN "
            "COALESCE(c.identifier, 'destination') || ': ' || d.status || "
            "CASE WHEN d.error!='' THEN ' (' || SUBSTR(d.error,1,160) || ')' ELSE '' END "
            "END, ' · ') AS destination_details "
            "FROM polls p LEFT JOIN poll_deliveries d ON d.poll_id=p.id "
            "LEFT JOIN channels c ON c.id=d.channel_id "
            "WHERE p.created_by_influencer_id=? "
            "GROUP BY p.id ORDER BY p.id DESC LIMIT ?",
            (int(influencer_id), safe_limit),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["options"] = json.loads(item.pop("options_json"))
            except (TypeError, json.JSONDecodeError):
                item["options"] = []
                item.pop("options_json", None)
            result.append(item)
        return result
    finally:
        con.close()


def update_channel(influencer_id: int, platform: str, identifier: str,
                   invite_link: str = "", status: str = "ready") -> None:
    con = _connect()
    try:
        con.execute(
            "UPDATE channels SET invite_link=?, status=? "
            "WHERE influencer_id=? AND platform=? AND identifier=?",
            (invite_link, status, influencer_id, platform, identifier),
        )
        con.commit()
    finally:
        con.close()


# ----------------------------- wa_sessions -----------------------------

def upsert_wa_session(influencer_id: int, session_key: str, phone: str = "") -> int:
    con = _connect()
    try:
        row = con.execute(
            "SELECT id FROM wa_sessions WHERE influencer_id=? AND session_key=?",
            (influencer_id, session_key)).fetchone()
        if row:
            con.execute("UPDATE wa_sessions SET phone=? WHERE id=?", (phone, row["id"]))
            con.commit()
            return int(row["id"])
        cur = con.execute(
            "INSERT INTO wa_sessions (influencer_id, session_key, phone) VALUES (?,?,?)",
            (influencer_id, session_key, phone))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def set_wa_session_status(session_key: str, status: str) -> None:
    """Record the live session state; linking a number ends the pairing attempt."""
    clean_status = str(status or "").strip() or "offline"
    con = _connect()
    try:
        if clean_status == "connected":
            # The one-time code is spent the moment the phone is linked.
            con.execute(
                "UPDATE wa_sessions SET status=?, pairing_code='', pairing_phone='', "
                "pairing_error='' WHERE session_key=?",
                (clean_status, session_key),
            )
        else:
            con.execute(
                "UPDATE wa_sessions SET status=? WHERE session_key=?", (clean_status, session_key)
            )
        con.commit()
    finally:
        con.close()


def set_wa_session_pairing(session_key: str, phone: str = "", code: str = "",
                           error: str = "") -> None:
    """Store the phone-link (OTP) attempt so the dashboard survives a reload.

    An empty code clears the attempt (finished, expired or failed). The code is
    a one-time login credential: it is only ever shown to the authenticated
    operator, and `set_wa_session_status(..., "connected")` clears it.
    """
    clean_code = str(code or "").strip().upper()
    con = _connect()
    try:
        con.execute(
            "UPDATE wa_sessions SET pairing_phone=?, pairing_code=?, pairing_error=?, "
            "status=CASE WHEN ? <> '' THEN 'pairing' WHEN status='pairing' THEN 'offline' ELSE status END "
            "WHERE session_key=?",
            (str(phone or "").strip(), clean_code, str(error or "").strip()[:300],
             clean_code, session_key),
        )
        con.commit()
    finally:
        con.close()


def list_wa_sessions(influencer_id: Optional[int] = None) -> list[dict]:
    con = _connect()
    try:
        if influencer_id is None:
            return [dict(r) for r in con.execute("SELECT * FROM wa_sessions ORDER BY id").fetchall()]
        return [dict(r) for r in con.execute(
            "SELECT * FROM wa_sessions WHERE influencer_id=? ORDER BY id",
            (influencer_id,)).fetchall()]
    finally:
        con.close()


# ------------------------------- sources -------------------------------

def add_bulk_influencers(records: list[dict], added_by: str = "") -> int:
    """Batch insert profiles and any supplied channels in one transaction.

    Optional affiliate columns are ``allow_amazon``, ``allow_earnkaro``,
    ``allow_hypd``, ``only_amazon``, and ``hypd_store_id``. The three network
    toggles are independent; ``only_amazon`` is the explicit exclusive-mode
    override. An omitted Store ID inherits the current global default.
    """
    # Ensure schema exists for fresh DBs
    try:
        ensure_schema()
    except Exception:
        pass
    con = _connect()
    count = 0
    try:
        try:
            global_hypd = con.execute(
                "SELECT val FROM global_settings WHERE key='hypd_store_id'"
            ).fetchone()
        except Exception:
            global_hypd = None
        default_hypd_store = (
            str(global_hypd["val"] or "").strip() if global_hypd else ""
        ) or config.HYPD_STORE_ID

        for r in records:
            name = str(r.get("name") or "").strip()
            if not name:
                continue
            tag = str(
                r.get("amazon_tag") or r.get("tag") or config.AMAZON_ASSOCIATE_TAG
            ).strip() or config.AMAZON_ASSOCIATE_TAG
            phone = str(r.get("phone_number") or r.get("phone") or "").strip()
            insta = str(r.get("insta_id") or r.get("insta") or "").strip()
            handle = str(r.get("handle") or "").strip()
            price_filt = str(r.get("price_filter") or "all").strip()
            sources = str(r.get("allowed_sources") or "").strip()
            strip_amz = _as_bool(r.get("strip_amazon"), default=False, unrestricted=False)
            only_amz = _as_bool(r.get("only_amazon"), default=False, unrestricted=False)
            allow_amz = _as_bool(
                r.get("allow_amazon"), default=not strip_amz, unrestricted=True
            )
            allow_ek = _as_bool(r.get("allow_earnkaro"), default=True, unrestricted=True)
            allow_hypd = _as_bool(r.get("allow_hypd"), default=True, unrestricted=True)
            hypd_store = (
                str(r.get("hypd_store_id") or "").strip() or default_hypd_store
            )
            bitly_key = str(r.get("bitly_api_key") or "").strip()
            categories = str(r.get("categories") or "").strip()
            schedule = str(r.get("posting_schedule") or "").strip()

            cur = con.execute(
                "INSERT INTO influencers "
                "(name, handle, amazon_tag, use_dummy_sources, telegram_enabled, whatsapp_enabled, "
                "insta_id, phone_number, price_filter, allowed_sources, bitly_api_key, categories, "
                "posting_schedule, only_amazon, allow_amazon, allow_earnkaro, allow_hypd, hypd_store_id, "
                "added_by) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, handle, tag, 0, 1, 1, insta, phone, price_filt, sources, bitly_key,
                 categories, schedule, int(only_amz), int(allow_amz), int(allow_ek),
                 int(allow_hypd), hypd_store, str(added_by or "").strip()[:60]),
            )
            iid = int(cur.lastrowid)

            # Approval channels remain explicitly Amazon-only.
            if r.get("approval_tg"):
                ident = str(r["approval_tg"]).strip()
                con.execute(
                    "INSERT INTO channels (influencer_id, platform, identifier, role, status, "
                    "allowed_sources, categories, posting_schedule, only_amazon, allow_amazon, "
                    "allow_earnkaro, allow_hypd, hypd_store_id) "
                    "VALUES (?,?,?,?,?,?,?,?,1,1,0,0,?)",
                    (iid, "telegram", ident, "approval", "ready", sources, categories,
                     schedule, hypd_store),
                )
            if r.get("broadcast_tg"):
                ident = str(r["broadcast_tg"]).strip()
                con.execute(
                    "INSERT INTO channels (influencer_id, platform, identifier, role, status, "
                    "strip_amazon, price_filter, allowed_sources, bitly_api_key, categories, "
                    "posting_schedule, only_amazon, allow_amazon, allow_earnkaro, allow_hypd, "
                    "hypd_store_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (iid, "telegram", ident, "broadcast", "ready", int(strip_amz),
                     price_filt if price_filt != "all" else "", sources, bitly_key,
                     categories, schedule, int(only_amz), int(allow_amz), int(allow_ek),
                     int(allow_hypd), hypd_store),
                )
            if r.get("whatsapp_id"):
                ident = str(r["whatsapp_id"]).strip()
                con.execute(
                    "INSERT INTO channels (influencer_id, platform, identifier, role, status, "
                    "strip_amazon, price_filter, allowed_sources, wa_session_key, bitly_api_key, "
                    "categories, posting_schedule, only_amazon, allow_amazon, allow_earnkaro, "
                    "allow_hypd, hypd_store_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (iid, "whatsapp_group", ident, "whatsapp", "pending", int(strip_amz),
                     price_filt if price_filt != "all" else "", sources,
                     str(r.get("wa_session_key") or "").strip(), bitly_key, categories,
                     schedule, int(only_amz), int(allow_amz), int(allow_ek),
                     int(allow_hypd), hypd_store),
                )
            count += 1
        con.commit()
        return count
    finally:
        con.close()


def add_source(name: str, spec: str, kind: str = "production", active: bool = True) -> int:
    """Add a deal source channel. Skips duplicate specs to avoid double polling."""
    con = _connect()
    try:
        clean_spec = spec.strip()
        existing = con.execute("SELECT id FROM sources WHERE spec=?", (clean_spec,)).fetchone()
        if existing:
            return int(existing["id"])
        cur = con.execute(
            "INSERT INTO sources (name, spec, kind, active) VALUES (?,?,?,?)",
            (name.strip(), clean_spec, kind.strip(), 1 if _as_bool(active) else 0))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def delete_source(source_id: int) -> None:
    con = _connect()
    try:
        con.execute("DELETE FROM sources WHERE id=?", (source_id,))
        con.commit()
    finally:
        con.close()


def toggle_source(source_id: int) -> None:
    con = _connect()
    try:
        con.execute("UPDATE sources SET active = CASE WHEN active=1 THEN 0 ELSE 1 END WHERE id=?", (source_id,))
        con.commit()
    finally:
        con.close()


def list_sources(kind: Optional[str] = None, active_only: bool = True) -> list[dict]:
    con = _connect()
    try:
        sql = "SELECT * FROM sources"
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if active_only:
            clauses.append("active=1")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def record_worker_heartbeat(
    state: str,
    *,
    poll_completed: bool = False,
    error_code: str = "",
) -> None:
    """Record worker lifecycle/health without persisting sensitive exception text."""
    normalized = str(state or "").strip().lower()
    if normalized not in {"starting", "running", "degraded", "stopping", "stopped"}:
        raise ValueError("Unsupported worker heartbeat state")
    pid = os.getpid()
    now = time.time()
    safe_error = str(error_code or "")[:80] if normalized == "degraded" else ""

    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT pid, started_at, last_poll_at FROM worker_heartbeat WHERE singleton=1"
        ).fetchone()
        new_instance = row is None or int(row["pid"]) != pid or normalized == "starting"
        started_at = now if new_instance else float(row["started_at"])
        last_poll_at = now if poll_completed else (float(row["last_poll_at"]) if row else 0.0)
        con.execute(
            "INSERT INTO worker_heartbeat "
            "(singleton, pid, state, started_at, heartbeat_at, last_poll_at, last_error_code) "
            "VALUES (1,?,?,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET "
            "pid=excluded.pid, state=excluded.state, started_at=excluded.started_at, "
            "heartbeat_at=excluded.heartbeat_at, last_poll_at=excluded.last_poll_at, "
            "last_error_code=excluded.last_error_code",
            (pid, normalized, started_at, now, last_poll_at, safe_error),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def touch_worker_heartbeat() -> bool:
    """Refresh liveness from the recorded worker process, preserving its state."""
    con = _connect()
    try:
        cur = con.execute(
            "UPDATE worker_heartbeat SET heartbeat_at=? WHERE singleton=1 AND pid=?",
            (time.time(), os.getpid()),
        )
        con.commit()
        return cur.rowcount == 1
    finally:
        con.close()


def get_worker_heartbeat() -> Optional[dict]:
    """Return the worker's most recent heartbeat, if it has ever started."""
    con = _connect()
    try:
        row = con.execute(
            "SELECT pid, state, started_at, heartbeat_at, last_poll_at, last_error_code "
            "FROM worker_heartbeat WHERE singleton=1"
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _deferred_hash(text: str, source: str = "") -> str:
    blob = f"{str(source or '').strip()}\n{str(text or '').strip()}".encode("utf-8", "replace")
    return hashlib.sha1(blob).hexdigest()


def defer_deal(text: str, source: str = "", reason: str = "", delay_seconds: int = 300,
               max_attempts: int = 6, source_token: str = "", detail: str = "") -> str | None:
    """Park a deal for a bounded retry instead of posting a free link.

    Idempotent per (source, text): re-rendering the same deal for several
    channels does not add duplicate rows. ``delay_seconds=0`` parks it as due
    immediately. Returns the deal hash, or None for an empty deal.
    """
    body = str(text or "").strip()
    if not body:
        return None
    now = time.time()
    deal_hash = _deferred_hash(body, source)
    attempts = max(1, int(max_attempts))
    con = _connect()
    try:
        con.execute(
            "INSERT INTO deferred_deals "
            "(deal_hash, text, source, source_token, reason, attempts, max_attempts, created_at, not_before, detail, updated_at) "
            "VALUES (?,?,?,?,?,0,?,?,?,?,datetime('now')) "
            "ON CONFLICT(deal_hash) DO UPDATE SET "
            "source_token=CASE WHEN excluded.source_token <> '' THEN excluded.source_token ELSE deferred_deals.source_token END, "
            "reason=excluded.reason, detail=excluded.detail, updated_at=excluded.updated_at",
            (deal_hash, body, str(source or "").strip(), str(source_token or "").strip(),
             str(reason or "").strip(), attempts, now, now + max(0, int(delay_seconds)),
             str(detail or "").strip()[:500]),
        )
        con.commit()
    finally:
        con.close()
    return deal_hash


def due_deferred_deals(limit: int = 5, now: float | None = None) -> list[dict]:
    """Deals whose retry delay has elapsed, oldest first."""
    moment = time.time() if now is None else float(now)
    con = _connect()
    try:
        rows = con.execute(
            "SELECT * FROM deferred_deals WHERE not_before <= ? ORDER BY not_before ASC LIMIT ?",
            (moment, max(1, int(limit))),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def deferred_deal_attempts(text: str, source: str = "") -> int:
    """How many retries a parked deal already used (0 when it is not parked)."""
    con = _connect()
    try:
        row = con.execute(
            "SELECT attempts FROM deferred_deals WHERE deal_hash=?",
            (_deferred_hash(text, source),),
        ).fetchone()
        return int(row["attempts"]) if row else 0
    finally:
        con.close()


def note_deferred_attempt(deal_hash: str, delay_seconds: int = 300, reason: str = "") -> None:
    """Record one failed retry and push the next attempt out."""
    now = time.time()
    con = _connect()
    try:
        con.execute(
            "UPDATE deferred_deals SET attempts=attempts+1, not_before=?, reason=?, "
            "updated_at=datetime('now') WHERE deal_hash=?",
            (now + max(0, int(delay_seconds)), str(reason or ""), str(deal_hash)),
        )
        con.commit()
    finally:
        con.close()


def delete_deferred_deal(deal_hash: str) -> None:
    con = _connect()
    try:
        con.execute("DELETE FROM deferred_deals WHERE deal_hash=?", (str(deal_hash),))
        con.commit()
    finally:
        con.close()


def list_deferred_deals(limit: int = 20) -> list[dict]:
    """The parked deals, soonest retry first — with the reason they were parked.

    Read-only and bounded: the dashboard shows *why* the channels are quiet
    (``no_own_amazon_tag`` means a creator is waiting for their own Amazon tag,
    not that the source is broken).
    """
    con = _connect()
    try:
        rows = con.execute(
            "SELECT * FROM deferred_deals ORDER BY not_before ASC, created_at ASC LIMIT ?",
            (max(1, min(500, int(limit or 20))),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def deferred_reasons() -> dict[str, int]:
    """``{reason: count}`` for the parked queue — one query, no rows shipped."""
    con = _connect()
    try:
        rows = con.execute(
            "SELECT reason, COUNT(*) AS n FROM deferred_deals GROUP BY reason ORDER BY n DESC"
        ).fetchall()
        return {str(row["reason"] or "unconverted"): int(row["n"]) for row in rows}
    finally:
        con.close()


def count_deferred_deals() -> int:
    con = _connect()
    try:
        row = con.execute("SELECT COUNT(*) AS n FROM deferred_deals").fetchone()
        return int(row["n"]) if row else 0
    finally:
        con.close()


def get_worker_offset(source_key: str) -> int:
    """Return the last fully handled Telegram message id for a joined dialog."""
    con = _connect()
    try:
        row = con.execute(
            "SELECT last_message_id FROM worker_offsets WHERE source_key=?",
            (str(source_key),),
        ).fetchone()
        return int(row["last_message_id"]) if row else 0
    finally:
        con.close()


def set_worker_offset(source_key: str, last_message_id: int) -> None:
    """Advance a worker cursor monotonically after successful/intentional handling."""
    key = str(source_key).strip()
    message_id = int(last_message_id)
    if not key or message_id <= 0:
        return
    con = _connect()
    try:
        con.execute(
            "INSERT INTO worker_offsets (source_key, last_message_id, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(source_key) DO UPDATE SET "
            "last_message_id=MAX(worker_offsets.last_message_id, excluded.last_message_id), "
            "updated_at=excluded.updated_at",
            (key, message_id, _now()),
        )
        con.commit()
    finally:
        con.close()


def record_source_activity(
    source_key: str,
    *,
    source_name: str = "",
    message_id: int = 0,
    posted: int = 0,
    failed: int = 0,
    error: str = "",
    now: float | None = None,
) -> None:
    """Record that one source produced a deal and what happened to it.

    Called by the worker for every handled message, so the dashboard can show a
    per-source flow instead of a single global heartbeat.
    """
    key = str(source_key or "").strip()
    if not key:
        return
    stamp = time.time() if now is None else float(now)
    message_id = int(message_id or 0)
    con = _connect()
    try:
        con.execute(
            "INSERT INTO source_activity (source_key, source_name, last_seen_at, last_message_at, "
            "last_message_id, deals_seen, posts_dispatched, failures, last_error, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source_key) DO UPDATE SET "
            "source_name=CASE WHEN excluded.source_name <> '' THEN excluded.source_name "
            "ELSE source_activity.source_name END, "
            "last_seen_at=excluded.last_seen_at, "
            "last_message_at=CASE WHEN excluded.last_message_id > source_activity.last_message_id "
            "THEN excluded.last_message_at ELSE source_activity.last_message_at END, "
            "last_message_id=MAX(source_activity.last_message_id, excluded.last_message_id), "
            "deals_seen=source_activity.deals_seen + excluded.deals_seen, "
            "posts_dispatched=source_activity.posts_dispatched + excluded.posts_dispatched, "
            "failures=source_activity.failures + excluded.failures, "
            "last_error=CASE WHEN excluded.last_message_id >= source_activity.last_message_id "
            "THEN excluded.last_error ELSE source_activity.last_error END, "
            "updated_at=excluded.updated_at",
            (key, str(source_name or "").strip()[:200], stamp, stamp if message_id else 0.0,
             message_id, 1, int(posted or 0), int(failed or 0), str(error or "")[:300], _now()),
        )
        con.commit()
    finally:
        con.close()


def list_source_activity() -> list[dict]:
    """Every source that has produced at least one deal, newest activity last."""
    con = _connect()
    try:
        rows = con.execute(
            "SELECT source_key, source_name, last_seen_at, last_message_at, last_message_id, "
            "deals_seen, posts_dispatched, failures, last_error, updated_at "
            "FROM source_activity ORDER BY last_seen_at ASC"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def channel_post_activity(hours: int = 24) -> list[dict]:
    """Per channel: the last successful post, posts in the window, failures.

    ``posts.posted_at`` is only stamped for successful posts, so failures are
    reported all-time (``failed_total``) rather than pretending they are dated.
    """
    try:
        window = max(1, int(hours))
    except (TypeError, ValueError):
        window = 24
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=window)).isoformat(
        timespec="seconds"
    )
    con = _connect()
    try:
        rows = con.execute(
            "SELECT c.id AS channel_id, c.influencer_id, c.platform, c.identifier, "
            "c.status, c.role, i.name AS influencer_name, "
            "MAX(p.posted_at) AS last_posted_at, "
            "COALESCE(SUM(CASE WHEN p.status='posted' AND p.posted_at >= ? THEN 1 ELSE 0 END), 0) "
            "AS posted_in_window, "
            "COALESCE(SUM(CASE WHEN p.status='failed' THEN 1 ELSE 0 END), 0) "
            "AS failed_total "
            "FROM channels c LEFT JOIN influencers i ON i.id = c.influencer_id "
            "LEFT JOIN posts p ON p.channel_id = c.id "
            "GROUP BY c.id ORDER BY c.influencer_id, c.id",
            (cutoff,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def reserve_whatsapp_send(
    session_key: str,
    gap_seconds: float,
    rest_seconds: float,
    window_seconds: float = 3600.0,
    now: float | None = None,
) -> float:
    """Atomically reserve a send slot and return seconds to wait before it.

    ``BEGIN IMMEDIATE`` serializes reservations from independent processes using
    the same SQLite database. Reservations are persisted before network I/O, so
    a crash/restart or a failed send consumes its slot conservatively rather
    than allowing another process to send immediately.
    """
    key = str(session_key or "").strip()
    if not key:
        raise ValueError("A WhatsApp session key is required for pacing")

    reserved_at = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
    gap = max(0.0, float(gap_seconds))
    rest = max(0.0, float(rest_seconds))
    window = max(1.0, float(window_seconds))
    con = _connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT window_started_at, next_allowed_at, posts_in_window "
            "FROM wa_pacing_state WHERE session_key=?",
            (key,),
        ).fetchone()

        if row is None:
            scheduled_at = reserved_at
            window_started_at = scheduled_at
            posts_in_window = 1
            con.execute(
                "INSERT INTO wa_pacing_state "
                "(session_key, window_started_at, next_allowed_at, posts_in_window, updated_at) "
                "VALUES (?,?,?,?,?)",
                (key, window_started_at, scheduled_at + gap, posts_in_window, _now()),
            )
        else:
            previous_window_start = float(row["window_started_at"])
            previous_next_allowed = float(row["next_allowed_at"])
            scheduled_at = max(reserved_at, previous_next_allowed)
            if scheduled_at >= previous_window_start + window:
                # Check the reserved send time, not just the current clock: a
                # busy queue must not schedule posts past the hourly boundary
                # without first reserving the break. Starting the new window
                # here prevents concurrent callers from taking the same break.
                scheduled_at += rest
                window_started_at = scheduled_at
                posts_in_window = 1
            else:
                window_started_at = previous_window_start
                posts_in_window = int(row["posts_in_window"]) + 1
            con.execute(
                "UPDATE wa_pacing_state SET window_started_at=?, next_allowed_at=?, "
                "posts_in_window=?, updated_at=? WHERE session_key=?",
                (window_started_at, scheduled_at + gap, posts_in_window, _now(), key),
            )

        con.commit()
        return max(0.0, scheduled_at - reserved_at)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _amazon_short_code(target_url: str, salt: int) -> str:
    raw = hashlib.blake2s(f"{target_url}\0{salt}".encode("utf-8"), digest_size=6).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def get_or_create_amazon_short_link(target_url: str, associate_tag: str) -> str:
    """Persist a stable first-party code for one canonical tagged Amazon item.

    This is deliberately more restrictive than "any Amazon URL": only the
    canonical ``/dp/<10-char-ASIN>`` path, a single Associates tag and harmless
    numeric variant selectors are stored.  The public redirect route validates
    the same invariant before every redirect, so this table never becomes a
    generic open-redirect list.
    """
    tag = str(associate_tag or "").strip()
    try:
        parsed = urlparse(str(target_url or ""))
        port = parsed.port
    except ValueError:
        parsed = urlparse("")
        port = -1
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query_tags = [value for key, value in query if key.casefold() == "tag"]
    selectors: set[str] = set()
    safe_query = True
    for key, value in query:
        lower = key.casefold()
        if lower == "tag":
            continue
        if lower not in {"th", "psc"} or not value.isdigit() or lower in selectors:
            safe_query = False
            break
        selectors.add(lower)
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in {"amazon.in", "www.amazon.in"}
        or parsed.username
        or parsed.password
        or port is not None
        or parsed.fragment
        or not re.fullmatch(r"/dp/[A-Za-z0-9]{10}", parsed.path, re.I)
        or not tag
        or query_tags != [tag]
        or not safe_query
    ):
        raise ValueError("Only canonical, tagged Amazon.in product URLs can be shortened")

    con = _connect()
    try:
        existing = con.execute(
            "SELECT code FROM amazon_short_links WHERE target_url=?", (target_url,)
        ).fetchone()
        if existing:
            return str(existing["code"])

        for salt in range(32):
            code = _amazon_short_code(target_url, salt)
            con.execute(
                "INSERT OR IGNORE INTO amazon_short_links (code, target_url, associate_tag) "
                "VALUES (?,?,?)",
                (code, target_url, tag),
            )
            existing = con.execute(
                "SELECT code FROM amazon_short_links WHERE target_url=?", (target_url,)
            ).fetchone()
            if existing:
                con.commit()
                return str(existing["code"])
            # A code collision with another target is extraordinarily unlikely;
            # try a different salted digest rather than returning a bad mapping.
        raise RuntimeError("Could not allocate a unique Amazon short-link code")
    finally:
        con.close()


def get_amazon_short_link(code: str) -> dict | None:
    """Return a stored Amazon short-link target for the public redirect route."""
    con = _connect()
    try:
        row = con.execute(
            "SELECT target_url, associate_tag FROM amazon_short_links WHERE code=?",
            (str(code or ""),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _hypd_short_code(target_url: str, salt: int) -> str:
    raw = hashlib.blake2s(
        f"hypd\0{target_url}\0{salt}".encode("utf-8"), digest_size=6
    ).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def get_or_create_hypd_short_link(target_url: str) -> str:
    """Return a stable code for a valid HYPD store/afflink URL.

    Only HTTPS URLs of the form ``hypd.store/<store-id>/afflink/<token>`` are
    accepted. This cannot mint a HYPD affiliate token from a raw Meesho URL; it
    only wraps an affiliate URL already generated by HYPD.
    """
    target = str(target_url or "").strip()
    parsed = urlparse(target)
    try:
        port = parsed.port
    except ValueError:
        port = -1
    match = re.fullmatch(r"/(\d+)/afflink/([A-Za-z0-9_-]+)", parsed.path)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host not in {"hypd.store", "www.hypd.store"}
        or parsed.username
        or parsed.password
        or port is not None
        or parsed.query
        or parsed.fragment
        or not match
    ):
        raise ValueError("Only clean HTTPS HYPD store afflink URLs can be shortened")
    store_id = match.group(1)

    con = _connect()
    try:
        existing = con.execute(
            "SELECT code FROM hypd_short_links WHERE target_url=?", (target,)
        ).fetchone()
        if existing:
            return str(existing["code"])

        for salt in range(32):
            code = _hypd_short_code(target, salt)
            con.execute(
                "INSERT OR IGNORE INTO hypd_short_links (code, target_url, store_id) "
                "VALUES (?,?,?)",
                (code, target, store_id),
            )
            existing = con.execute(
                "SELECT code FROM hypd_short_links WHERE target_url=?", (target,)
            ).fetchone()
            if existing:
                con.commit()
                return str(existing["code"])
        raise RuntimeError("Could not allocate a unique HYPD short-link code")
    finally:
        con.close()


def get_hypd_short_link(code: str) -> dict | None:
    """Return a stored HYPD affiliate target for the public redirect route."""
    con = _connect()
    try:
        row = con.execute(
            "SELECT target_url, store_id FROM hypd_short_links WHERE code=?",
            (str(code or ""),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _lehlah_affiliate_meesho_url_is_valid(target_url: str) -> bool:
    """Validate a Meesho product link with explicit LehLah/AppsFlyer markers."""
    try:
        parsed = urlparse(str(target_url or ""))
        port = parsed.port
    except (TypeError, ValueError):
        return False
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host not in {"meesho.com", "www.meesho.com"}
        or parsed.username
        or parsed.password
        or port is not None
        or not re.fullmatch(r"/s/p/[A-Za-z0-9_-]+", parsed.path)
    ):
        return False
    params = {
        key.lower(): value
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
    }
    return (
        params.get("af_siteid", "").lower() == "lehlah"
        or params.get("mcn", "").lower() == "lehlah"
        or "lehlah" in params.get("pid", "").lower()
    )


def _lehlah_short_code(target_url: str, salt: int) -> str:
    raw = hashlib.blake2s(
        f"lehlah\0{target_url}\0{salt}".encode("utf-8"), digest_size=6
    ).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def get_or_create_lehlah_short_link(target_url: str) -> str:
    """Persist a stable first-party code for a LehLah-attributed Meesho URL.

    The original destination, including every AppsFlyer attribution parameter,
    is stored and redirected to verbatim; this never rewrites the publisher ID.
    """
    target = str(target_url or "").strip()
    if not _lehlah_affiliate_meesho_url_is_valid(target):
        raise ValueError("Only LehLah-attributed HTTPS Meesho product URLs can be shortened")

    con = _connect()
    try:
        existing = con.execute(
            "SELECT code FROM lehlah_short_links WHERE target_url=?", (target,)
        ).fetchone()
        if existing:
            return str(existing["code"])

        for salt in range(32):
            code = _lehlah_short_code(target, salt)
            con.execute(
                "INSERT OR IGNORE INTO lehlah_short_links (code, target_url) VALUES (?,?)",
                (code, target),
            )
            existing = con.execute(
                "SELECT code FROM lehlah_short_links WHERE target_url=?", (target,)
            ).fetchone()
            if existing:
                con.commit()
                return str(existing["code"])
        raise RuntimeError("Could not allocate a unique LehLah short-link code")
    finally:
        con.close()


def get_lehlah_short_link(code: str) -> dict | None:
    """Return a stored LehLah/Meesho destination for the redirect route."""
    con = _connect()
    try:
        row = con.execute(
            "SELECT target_url FROM lehlah_short_links WHERE code=?",
            (str(code or ""),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


# -------------------------------- posts --------------------------------


def record_verified_earnkaro_link(url: str, publisher_id: str, destination_url: str) -> bool:
    """Persist a conversion only after redirect destination and publisher match."""
    link = str(url or "").strip()
    pubid = str(publisher_id or "").strip()
    destination = str(destination_url or "").strip()
    if not link or not pubid or not destination:
        return False
    con = _connect()
    try:
        con.execute(
            "INSERT INTO verified_earnkaro_links(url, publisher_id, destination_url, verified_at) "
            "VALUES(?,?,?,datetime('now')) ON CONFLICT(url) DO UPDATE SET "
            "publisher_id=excluded.publisher_id, destination_url=excluded.destination_url, "
            "verified_at=excluded.verified_at",
            (link, pubid, destination),
        )
        # Keep enough history for the 90-day Money Radar while bounding storage.
        con.execute(
            "DELETE FROM verified_earnkaro_links "
            "WHERE verified_at < datetime('now', '-180 days')"
        )
        con.commit()
        return True
    finally:
        con.close()


def verified_earnkaro_link(url: str, publisher_id: str) -> dict | None:
    """Return durable attribution proof only for the configured publisher."""
    link = str(url or "").strip()
    pubid = str(publisher_id or "").strip()
    if not link or not pubid:
        return None
    con = _connect()
    try:
        row = con.execute(
            "SELECT url, publisher_id, destination_url, verified_at "
            "FROM verified_earnkaro_links WHERE url=? AND publisher_id=? "
            "AND verified_at >= datetime('now', '-90 days')",
            (link, pubid),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()

def record_post(influencer_id: int, channel_id: int, deal_sig: str,
                status: str = "queued", error: str = "", deal_text: str = "",
                mirror_source_id: int = 0, note: str = "") -> int:
    """Record one delivery attempt.

    ``mirror_source_id`` is 0 for a normal deal post and otherwise the Telegram
    channel id whose successful post this WhatsApp destination mirrored, so the
    dashboard can show that a mirror happened instead of guessing.
    """
    con = _connect()
    try:
        now = _now()
        cur = con.execute(
            "INSERT INTO posts (influencer_id, channel_id, deal_sig, status, error, "
            "posted_at, created_at, deal_text, mirror_source_id, note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (influencer_id, channel_id, deal_sig, status, error,
             now if status == "posted" else None, now, deal_text,
             int(mirror_source_id or 0), str(note or "")[:400]))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def mirrored_post_count(channel_id: int, hours: int = 24) -> int:
    """How many of this channel's posts came from mirroring a main channel."""
    from datetime import datetime, timedelta, timezone

    try:
        window = max(1, int(hours))
    except (TypeError, ValueError):
        window = 24
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=window)
    ).isoformat(timespec="seconds")
    con = _connect()
    try:
        row = con.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE channel_id=? AND status='posted' "
            "AND COALESCE(mirror_source_id,0) <> 0 AND posted_at >= ?",
            (channel_id, cutoff)).fetchone()
        return int(row["n"] if row else 0)
    finally:
        con.close()


def mirrored_post_counts(hours: int = 24) -> dict[int, int]:
    """Posted mirror counts for *every* channel, in one query.

    The dashboard needs this for a hub with thousands of creators, so it must
    not become one query per channel (see :func:`mirrored_post_count` for the
    single-channel version used on a creator page).
    """
    from datetime import datetime, timedelta, timezone

    try:
        window = max(1, int(hours))
    except (TypeError, ValueError):
        window = 24
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=window)
    ).isoformat(timespec="seconds")
    con = _connect()
    try:
        rows = con.execute(
            "SELECT channel_id, COUNT(*) AS n FROM posts "
            "WHERE status='posted' AND COALESCE(mirror_source_id,0) <> 0 "
            "AND posted_at >= ? GROUP BY channel_id",
            (cutoff,)).fetchall()
        return {int(row["channel_id"]): int(row["n"]) for row in rows}
    finally:
        con.close()


def get_recent_posted_deals(channel_id: int, hours: int = 1) -> list[dict]:
    """Retrieve all deals posted to channel_id within the last N hours."""
    con = _connect()
    try:
        from datetime import datetime, timezone, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        rows = con.execute(
            "SELECT * FROM posts WHERE channel_id=? AND status='posted' AND posted_at >= ? "
            "ORDER BY id DESC",
            (channel_id, cutoff)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def recent_posted_texts(days: int = 7, limit: int = 2000) -> list[dict]:
    """Return the rendered text of recent posted deals for commission auditing."""
    from datetime import datetime, timedelta, timezone

    try:
        window = max(1, int(days))
    except (TypeError, ValueError):
        window = 7
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=window)
    ).isoformat(timespec="seconds")
    con = _connect()
    try:
        rows = con.execute(
            "SELECT influencer_id, channel_id, deal_text FROM posts "
            "WHERE status='posted' AND COALESCE(deal_text,'') <> '' AND posted_at >= ? "
            "ORDER BY id DESC LIMIT ?",
            (cutoff, int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def already_posted(influencer_id: int, channel_id: int, deal_sig: str) -> bool:
    con = _connect()
    try:
        row = con.execute(
            "SELECT 1 FROM posts WHERE influencer_id=? AND channel_id=? AND deal_sig=? "
            "AND status='posted'",
            (influencer_id, channel_id, deal_sig)).fetchone()
        return row is not None
    finally:
        con.close()


def already_posted_to_identifier(platform: str, identifier: str, deal_sig: str) -> bool:
    """Global dedup: has this deal_sig already been posted to same physical channel (platform+identifier) by ANY influencer?
    Prevents duplicates when multiple influencers are configured to post to same Telegram channel (e.g. @loots_channel).
    Screenshot showed same NIRLON / Levis product posted twice at 11:27 to same loots channel = this case.
    """
    plat = str(platform or "").strip().lower()
    ident = str(identifier or "").strip().lower()
    if not ident or not deal_sig:
        return False
    con = _connect()
    try:
        row = con.execute(
            "SELECT 1 FROM posts p JOIN channels c ON p.channel_id=c.id " "WHERE lower(trim(c.platform))= ? AND lower(trim(c.identifier))= ? AND p.deal_sig=? AND p.status='posted' LIMIT 1",

            (plat, ident, deal_sig)).fetchone()
        return row is not None
    finally:
        con.close()


def already_posted_content_hash(platform: str, identifier: str, content_hash: str, hours: int = 24) -> bool:
    """Check if same rendered content hash was posted to same physical channel recently (24h).
    Catches duplicates where sig differs slightly but final rendered product title+price is identical.
    """
    plat = str(platform or "").strip().lower()
    ident = str(identifier or "").strip().lower()
    if not ident or not content_hash:
        return False
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    con = _connect()
    try:
        # Use deal_text hash stored implicitly via deal_sig? We store deal_text, so check posts with same hash of deal_text title+price
        # For efficiency, check posts where deal_text contains same hash substring? Instead check posts with same content_hash stored as deal_sig prefix?
        # We use a LIKE on deal_sig for content hash? Better: compute hash from posts.deal_text on fly for recent posts only (24h = few rows)
        rows = con.execute(
            "SELECT p.deal_text FROM posts p JOIN channels c ON p.channel_id=c.id " "WHERE lower(trim(c.platform))=? AND lower(trim(c.identifier))=? AND p.status='posted' AND p.posted_at >= ?",

            (plat, ident, cutoff)).fetchall()
        for r in rows:
            txt = str(r["deal_text"] or "")
            if not txt:
                continue
            # Compute content hash same way as pipeline does for current rendered text
            import hashlib, re as _re
            # Normalize: clean, lower, remove urls, keep title+price
            try:
                from .link_router import clean_source_post as _clean
                cleaned = _clean(txt)
            except Exception:
                cleaned = txt
            cleaned_norm = _re.sub(r"https?://\S+", "", cleaned).lower()
            cleaned_norm = _re.sub(r"\s+", " ", cleaned_norm).strip()
            # Take title + price for hash
            h = hashlib.sha1(cleaned_norm.encode("utf-8")).hexdigest()[:16]
            if h == content_hash:
                return True
        return False
    finally:
        con.close()


def is_near_duplicate_in_window(platform: str, identifier: str, deal_text: str, hours: int = 12, threshold: float = 0.60) -> bool:
    """Advanced near-duplicate check for 56x spam prevention.
    Checks if same product (65% title word overlap + same price) was posted to same physical channel in last N hours.
    """
    plat = str(platform or "").strip().lower()
    ident = str(identifier or "").strip().lower()
    if not ident or not deal_text:
        return False
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    con = _connect()
    try:
        rows = con.execute(
            "SELECT p.deal_text FROM posts p JOIN channels c ON p.channel_id=c.id " "WHERE lower(trim(c.platform))=? AND lower(trim(c.identifier))=? AND p.status='posted' AND p.posted_at >= ?",
            (plat, ident, cutoff)).fetchall()
        try:
            from .link_router import titles_are_near_duplicate
        except Exception:
            return False
        for r in rows:
            prev = str(r["deal_text"] or "")
            if not prev:
                continue
            if titles_are_near_duplicate(prev, deal_text, threshold=threshold):
                return True
        return False
    finally:
        con.close()


def get_recent_post_count_for_identifier(platform: str, identifier: str, hours: int = 1) -> int:
    """Rate limit helper: count posts to same physical channel in last N hours."""
    plat = str(platform or "").strip().lower()
    ident = str(identifier or "").strip().lower()
    if not ident:
        return 0
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    con = _connect()
    try:
        row = con.execute(
            "SELECT COUNT(*) as c FROM posts p JOIN channels c2 ON p.channel_id=c2.id " "WHERE lower(trim(c2.platform))=? AND lower(trim(c2.identifier))=? AND p.status='posted' AND p.posted_at >= ?",
            (plat, ident, cutoff)).fetchone()
        return int(row["c"]) if row else 0
    finally:
        con.close()


def skip_reasons(hours: int = 24, limit: int = 8) -> list[dict]:
    """Why posts were skipped recently: ``[{status, count}]``, biggest first.

    The duplicate guards report themselves here (``skipped``,
    ``skipped:content_dedup_24h``, ``skipped:near_duplicate_12h``), so an
    operator can see the "no duplicates" rule working instead of trusting it.
    """
    cutoff = (datetime.now(timezone.utc)
              - timedelta(hours=max(1, int(hours)))).isoformat(timespec="seconds")
    con = _connect()
    try:
        rows = con.execute(
            "SELECT COALESCE(NULLIF(TRIM(error), ''), status) AS reason, "
            "COUNT(*) AS n FROM posts "
            "WHERE (status LIKE 'skipped%' OR status='skipped') "
            "AND COALESCE(NULLIF(posted_at, ''), created_at, '') >= ? "
            "GROUP BY reason ORDER BY n DESC LIMIT ?",
            (cutoff, max(1, min(50, int(limit or 8)))),
        ).fetchall()
        return [{"status": str(row["reason"]), "count": int(row["n"])} for row in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def posts_with_fidelity_notes(hours: int = 24, limit: int = 10) -> list[dict]:
    """Posts whose recorded note mentions text the hub changed or nearly lost."""
    cutoff = (datetime.now(timezone.utc)
              - timedelta(hours=max(1, int(hours)))).isoformat(timespec="seconds")
    con = _connect()
    try:
        rows = con.execute(
            "SELECT p.id AS id, i.name AS creator, c.identifier AS identifier, "
            "COALESCE(p.note, '') AS note FROM posts p "
            "LEFT JOIN influencers i ON i.id = p.influencer_id "
            "LEFT JOIN channels c ON c.id = p.channel_id "
            "WHERE COALESCE(p.note, '') <> '' "
            "AND COALESCE(NULLIF(p.posted_at, ''), p.created_at, '') >= ? "
            "ORDER BY p.id DESC LIMIT ?",
            (cutoff, max(1, min(200, int(limit or 10)))),
        ).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def post_stats(influencer_id: Optional[int] = None) -> dict:
    con = _connect()
    try:
        base = "SELECT status, COUNT(*) c FROM posts"
        params: list[Any] = []
        if influencer_id is not None:
            base += " WHERE influencer_id=?"
            params.append(influencer_id)
        base += " GROUP BY status"
        rows = con.execute(base, params).fetchall()
        stats = {"queued": 0, "posted": 0, "failed": 0, "skipped": 0}
        for r in rows:
            stats[r["status"]] = r["c"]
        return stats
    finally:
        con.close()


# ------------------------------- vm_stats ------------------------------

def record_vm(cpu_pct: float, mem_pct: float, disk_pct: float, bot_running: bool) -> None:
    con = _connect()
    try:
        con.execute(
            "INSERT INTO vm_stats (cpu_pct, mem_pct, disk_pct, bot_running) VALUES (?,?,?,?)",
            (cpu_pct, mem_pct, disk_pct, 1 if _as_bool(bot_running) else 0))
        con.commit()
    finally:
        con.close()


def latest_vm() -> Optional[dict]:
    con = _connect()
    try:
        row = con.execute("SELECT * FROM vm_stats ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None
    finally:
        con.close()


# --------------------------- global settings ---------------------------

# --------------------------------------------------------------------------
# Audit log and sign-in throttling (access control lives in security.py)
# --------------------------------------------------------------------------
def record_audit(*, actor: str, role: str, action: str, target: str = "",
                 detail: str = "", ip: str = "") -> int:
    """Append one line of the who-did-what log."""
    ensure_schema()
    con = _connect()
    try:
        cur = con.execute(
            "INSERT INTO team_audit (at, actor, role, action, target, detail, ip) "
            "VALUES (?,?,?,?,?,?,?)",
            (_now(), str(actor or "")[:60], str(role or "")[:20], str(action or "")[:60],
             str(target or "")[:120], str(detail or "")[:400], str(ip or "")[:60]),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def list_audit(limit: int = 100, actor: str = "", action: str = "") -> list[dict]:
    """Newest first; ``actor``/``action`` narrow it (e.g. one team member)."""
    con = _connect()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if str(actor or "").strip():
            clauses.append("actor=?")
            params.append(str(actor).strip())
        if str(action or "").strip():
            clauses.append("action=?")
            params.append(str(action).strip())
        sql = "SELECT * FROM team_audit"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(2000, int(limit or 100))))
        return [dict(row) for row in con.execute(sql, params).fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def count_audit_since(action: str, *, actor: str = "", hours: int = 1) -> int:
    """How many times ``action`` happened recently (the team's hourly quota)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).isoformat(
        timespec="seconds")
    con = _connect()
    try:
        clauses = ["action=?", "at >= ?"]
        params: list[Any] = [str(action), cutoff]
        if str(actor or "").strip():
            clauses.append("actor=?")
            params.append(str(actor).strip())
        row = con.execute(
            "SELECT COUNT(*) AS n FROM team_audit WHERE " + " AND ".join(clauses), params
        ).fetchone()
        return int(row["n"] if row else 0)
    except sqlite3.OperationalError:
        return 0
    finally:
        con.close()


def note_login_attempt(scope: str, ip: str, ok: bool) -> None:
    con = _connect()
    try:
        con.execute("INSERT INTO login_attempts (scope, ip, at, ok) VALUES (?,?,?,?)",
                    (str(scope or "")[:20], str(ip or "")[:60], time.time(), 1 if ok else 0))
        con.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        con.close()


def count_login_failures(scope: str, ip: str, *, window_seconds: int = 900) -> int:
    cutoff = time.time() - max(30, int(window_seconds))
    con = _connect()
    try:
        row = con.execute(
            "SELECT COUNT(*) AS n FROM login_attempts "
            "WHERE scope=? AND ip=? AND ok=0 AND at >= ?",
            (str(scope or "")[:20], str(ip or "")[:60], cutoff),
        ).fetchone()
        return int(row["n"] if row else 0)
    except sqlite3.OperationalError:
        return 0
    finally:
        con.close()


def clear_login_failures(scope: str, ip: str) -> None:
    con = _connect()
    try:
        con.execute("DELETE FROM login_attempts WHERE scope=? AND ip=?",
                    (str(scope or "")[:20], str(ip or "")[:60]))
        con.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        con.close()


def prune_login_attempts(days: int = 7) -> int:
    cutoff = time.time() - max(1, int(days)) * 86400
    con = _connect()
    try:
        cur = con.execute("DELETE FROM login_attempts WHERE at < ?", (cutoff,))
        con.commit()
        return int(cur.rowcount or 0)
    except sqlite3.OperationalError:
        return 0
    finally:
        con.close()


def get_global_setting(key: str, default: str = "") -> str:
    con = _connect()
    try:
        row = con.execute("SELECT val FROM global_settings WHERE key=?", (key,)).fetchone()
        return row["val"] if row else default
    finally:
        con.close()


def set_global_setting(key: str, val: str) -> None:
    con = _connect()
    try:
        con.execute(
            "INSERT INTO global_settings (key, val) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET val=excluded.val",
            (key, val),
        )
        con.commit()
    finally:
        con.close()


def get_all_global_settings() -> dict[str, str]:
    con = _connect()
    try:
        rows = con.execute("SELECT key, val FROM global_settings").fetchall()
        return {r["key"]: r["val"] for r in rows}
    finally:
        con.close()


def close() -> None:  # pragma: no cover - placeholder for future pooling
    pass


def purge_old_posts_and_stats(days_to_keep: int = 14) -> int:
    """Prune posted records and vm_stats older than N days to keep SQLite light, fast, and resilient."""
    from datetime import datetime, timezone, timedelta
    con = _connect()
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days_to_keep)).isoformat(timespec="seconds")
        # Keep distinct signatures safe in dedup while trimming bulky raw text/errors
        cur = con.execute("DELETE FROM posts WHERE posted_at < ? AND status IN ('posted', 'failed', 'skipped')", (cutoff,))
        deleted = cur.rowcount
        con.execute("DELETE FROM vm_stats WHERE ts < ?", (cutoff,))
        con.commit()
        return deleted
    finally:
        con.close()


# --------------------------------------------------------------------------
# Ops history: the daily snapshot, rankings and the raw audit log
# --------------------------------------------------------------------------
def record_ops_snapshot(day: str, *, captured_at: str = "", posted: int = 0,
                        failed: int = 0, skipped: int = 0, mirrored: int = 0,
                        attempts: int = 0, ready: int = 0, blocked: int = 0,
                        setup_percent: int = 0, verdict: str = "unknown",
                        notes: str = "") -> str:
    """Write (or refresh) one day's numbers. Same day twice = latest wins."""
    ensure_schema()
    day = str(day or "")[:10]
    if not day:
        raise ValueError("day must be YYYY-MM-DD")
    con = _connect()
    try:
        con.execute(
            "INSERT INTO ops_snapshots (day, captured_at, posted, failed, skipped, "
            "mirrored, attempts, ready, blocked, setup_percent, verdict, notes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(day) DO UPDATE SET captured_at=excluded.captured_at, "
            "posted=excluded.posted, failed=excluded.failed, skipped=excluded.skipped, "
            "mirrored=excluded.mirrored, attempts=excluded.attempts, "
            "ready=excluded.ready, blocked=excluded.blocked, "
            "setup_percent=excluded.setup_percent, verdict=excluded.verdict, "
            "notes=excluded.notes",
            (day, captured_at or _now(), int(posted), int(failed), int(skipped),
             int(mirrored), int(attempts), int(ready), int(blocked),
             int(setup_percent), str(verdict or "unknown"), str(notes or "")[:400]),
        )
        con.commit()
        return day
    finally:
        con.close()


def list_ops_snapshots(days: int = 30) -> list[dict]:
    """The most recent snapshots, oldest first (so a chart reads left→right)."""
    con = _connect()
    try:
        rows = con.execute(
            "SELECT * FROM ops_snapshots ORDER BY day DESC LIMIT ?",
            (max(1, min(400, int(days or 30))),),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()
    return [dict(row) for row in reversed(rows)]


def prune_ops_snapshots(keep_days: int = 400) -> int:
    """Drop snapshots older than ``keep_days``; returns how many were removed."""
    con = _connect()
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(7, int(keep_days)))).strftime("%Y-%m-%d")
        cur = con.execute("DELETE FROM ops_snapshots WHERE day < ?", (cutoff,))
        con.commit()
        return int(cur.rowcount or 0)
    except sqlite3.OperationalError:
        return 0
    finally:
        con.close()


def top_posting_creators(hours: int = 24, limit: int = 5) -> list[dict]:
    """Who actually delivered in the window — the leaderboard for the digest."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).isoformat(timespec="seconds")
    con = _connect()
    try:
        rows = con.execute(
            "SELECT i.name AS name, COUNT(*) AS posted, "
            "SUM(CASE WHEN COALESCE(p.mirror_source_id, 0) <> 0 THEN 1 ELSE 0 END) AS mirrored "
            "FROM posts p JOIN influencers i ON i.id = p.influencer_id "
            "WHERE p.status='posted' "
            "AND COALESCE(NULLIF(p.posted_at, ''), p.created_at, '') >= ? "
            "GROUP BY p.influencer_id ORDER BY posted DESC, i.name LIMIT ?",
            (cutoff, max(1, min(50, int(limit or 5)))),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()
    return [{"name": str(row["name"]), "posted": int(row["posted"] or 0),
             "mirrored": int(row["mirrored"] or 0)} for row in rows]


def list_recent_posts(hours: int = 24, limit: int = 2000) -> list[dict]:
    """Every attempt in the window, newest first — the audit log behind the CSVs."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).isoformat(timespec="seconds")
    con = _connect()
    try:
        rows = con.execute(
            "SELECT p.id AS id, p.created_at AS created_at, p.posted_at AS posted_at, "
            "i.name AS creator, c.platform AS platform, c.identifier AS identifier, "
            "p.status AS status, p.deal_sig AS deal_sig, p.error AS error, "
            "COALESCE(p.note, '') AS note, "
            "COALESCE(p.mirror_source_id, 0) AS mirror_source_id "
            "FROM posts p LEFT JOIN influencers i ON i.id = p.influencer_id "
            "LEFT JOIN channels c ON c.id = p.channel_id "
            "WHERE COALESCE(NULLIF(p.posted_at, ''), p.created_at, '') >= ? "
            "ORDER BY p.id DESC LIMIT ?",
            (cutoff, max(1, min(20000, int(limit or 2000)))),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()
    return [dict(row) for row in rows]


def snapshot_table_exists() -> bool:
    """True when the ops history table is present (used by the self-check)."""
    con = _connect()
    try:
        row = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ops_snapshots'"
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()
    return bool(row)


def get_live_deal_insights() -> dict:
    """Return 24h operational performance metrics for mobile & desktop analytics."""
    from datetime import datetime, timezone, timedelta
    con = _connect()
    try:
        cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
        total_24h = con.execute("SELECT COUNT(*) FROM posts WHERE posted_at >= ?", (cutoff_24h,)).fetchone()[0]
        posted_24h = con.execute("SELECT COUNT(*) FROM posts WHERE posted_at >= ? AND status='posted'", (cutoff_24h,)).fetchone()[0]
        failed_24h = con.execute("SELECT COUNT(*) FROM posts WHERE posted_at >= ? AND status='failed'", (cutoff_24h,)).fetchone()[0]
        active_influencers = con.execute("SELECT COUNT(*) FROM influencers WHERE active=1").fetchone()[0]
        active_channels = con.execute(
            "SELECT COUNT(*) FROM channels WHERE lower(trim(status)) IN ('ready', 'active')"
        ).fetchone()[0]
        return {
            "total_24h": total_24h,
            "posted_24h": posted_24h,
            "failed_24h": failed_24h,
            "active_influencers": active_influencers,
            "active_channels": active_channels,
            "delivery_rate_pct": round((posted_24h / total_24h * 100), 1) if total_24h > 0 else None
        }
    finally:
        con.close()


def record_delivery_result(channel_id: int, result: str) -> None:
    """Atomic per-destination watchdog. Unknown/transient errors break the streak."""
    from .channel_health import permanent_failure
    if result != "posted" and not result.startswith("failed:"):
        return
    con = _connect()
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            if result == "posted" or not permanent_failure(result):
                con.execute("DELETE FROM delivery_failures WHERE channel_id=?", (channel_id,))
                return
            con.execute(
                "INSERT INTO delivery_failures(channel_id, consecutive, reason) VALUES (?,1,?) "
                "ON CONFLICT(channel_id) DO UPDATE SET consecutive=consecutive+1, "
                "reason=excluded.reason, updated_at=datetime('now')", (channel_id, result[:300]))
            count = con.execute("SELECT consecutive FROM delivery_failures WHERE channel_id=?",
                                (channel_id,)).fetchone()[0]
            if count >= 3:
                changed = con.execute("UPDATE channels SET status='paused' WHERE id=? AND status='active'",
                                      (channel_id,)).rowcount
                if changed:
                    con.execute("INSERT INTO team_audit(at,actor,role,action,target,detail,ip) "
                                "VALUES (datetime('now'),'watchdog','system','channel_auto_paused',?,?, '')",
                                (str(channel_id), f"3 consecutive permanent failures: {result[:300]}"))
    finally:
        con.close()


# --------------------------------------------------------------------------
# Creator links: one row per creator and product, with the click that proves it
# --------------------------------------------------------------------------

def add_creator_link(code: str, network: str, creator_id: int, channel_id: int,
                     target_url: str, merchant: str, sub_id: str = "") -> None:
    """Store one minted link. Raises sqlite3.IntegrityError on a taken code."""
    ensure_schema()
    con = _connect()
    try:
        con.execute(
            "INSERT INTO creator_links (code, network, creator_id, channel_id, target_url, merchant, sub_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (code, network, int(creator_id), int(channel_id or 0), target_url, merchant, sub_id or ""),
        )
        con.commit()
    finally:
        con.close()


def get_creator_link(code: str) -> Optional[dict]:
    """The stored link for a code, revoked ones included (the caller decides)."""
    ensure_schema()
    con = _connect()
    try:
        row = con.execute(
            "SELECT code, network, creator_id, channel_id, target_url, merchant, sub_id, created_at, revoked_at "
            "FROM creator_links WHERE code=?",
            (str(code or ""),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def revoke_creator_link(code: str) -> bool:
    """Stop a code resolving, without deleting its history."""
    ensure_schema()
    con = _connect()
    try:
        cur = con.execute(
            "UPDATE creator_links SET revoked_at=datetime('now') WHERE code=? AND revoked_at IS NULL",
            (str(code or ""),),
        )
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def record_link_click(code: str, creator_id: int, channel_id: int = 0,
                      device: str = "", referrer: str = "") -> int:
    """Write the click row. Called before the redirect, never after."""
    ensure_schema()
    con = _connect()
    try:
        cur = con.execute(
            "INSERT INTO link_clicks (code, creator_id, channel_id, device, referrer) VALUES (?, ?, ?, ?, ?)",
            (code, int(creator_id), int(channel_id or 0), (device or "")[:32], (referrer or "")[:200]),
        )
        con.commit()
        return int(cur.lastrowid or 0)
    finally:
        con.close()


def creator_link_stats(creator_id: int) -> dict:
    """Links and clicks for one creator: the first number a creator asks for."""
    ensure_schema()
    con = _connect()
    try:
        links = con.execute(
            "SELECT COUNT(*) AS n FROM creator_links WHERE creator_id=?", (int(creator_id),)
        ).fetchone()["n"]
        row = con.execute(
            "SELECT COUNT(*) AS clicks, MAX(clicked_at) AS last_click_at "
            "FROM link_clicks WHERE creator_id=?",
            (int(creator_id),),
        ).fetchone()
        return {"links": int(links), "clicks": int(row["clicks"] or 0),
                "last_click_at": row["last_click_at"] or ""}
    finally:
        con.close()


def creator_amazon_tag(creator_id: int) -> str:
    """The creator's own tag, read at click time (never cached in a link)."""
    row = get_influencer(int(creator_id)) or {}
    return str(row.get("amazon_tag") or "").strip()


# --------------------------------------------------------------------------
# Conversions and earnings: what the network paid, and what the creator gets
# --------------------------------------------------------------------------

def upsert_conversion(network: str, external_id: str, creator_id: int, *,
                      channel_id: int = 0, link_code: str = "",
                      order_value_paise: int = 0, commission_paise: int = 0,
                      status: str = "pending", occurred_at: str = "",
                      source: str = "csv") -> str:
    """Store one network order once. Returns 'imported' or 'duplicate'."""
    ensure_schema()
    con = _connect()
    try:
        cur = con.execute(
            "INSERT OR IGNORE INTO conversions (network, external_id, creator_id, channel_id, "
            "link_code, order_value_paise, commission_paise, status, occurred_at, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(network), str(external_id), int(creator_id), int(channel_id or 0), link_code or "",
             int(order_value_paise), int(commission_paise), str(status), str(occurred_at), str(source)),
        )
        con.commit()
        return "imported" if cur.rowcount else "duplicate"
    finally:
        con.close()


def creator_earnings(creator_id: int) -> dict:
    """Exactly what one creator has earned, in paise, and the flat fee on it.

    The commission is the creator's own: it was earned under their own tag or
    affid. The hub charges a flat fee, never a percentage - Amazon and Flipkart
    both bar offering consideration for using a Special Link, and a share of
    commission is the shape that comes closest to it.
    """
    ensure_schema()
    con = _connect()
    try:
        rows = con.execute(
            "SELECT status, SUM(commission_paise) AS total, COUNT(*) AS orders "
            "FROM conversions WHERE creator_id=? GROUP BY status",
            (int(creator_id),),
        ).fetchall()
    finally:
        con.close()

    totals = {row["status"]: int(row["total"] or 0) for row in rows}
    orders = {row["status"]: int(row["orders"] or 0) for row in rows}
    approved = totals.get("approved", 0)
    fee = flat_fee_for(int(creator_id))
    return {
        "approved_paise": approved,
        "pending_paise": totals.get("pending", 0),
        "rejected_paise": totals.get("rejected", 0),
        "fee_paise": fee,
        "payable_paise": max(0, approved - fee),
        "orders": sum(orders.values()),
    }


def earnings_summary() -> list[dict]:
    """One row per creator, for the operator and for the creator's own page."""
    rows = []
    for creator in list_influencers(active_only=False):
        numbers = creator_earnings(int(creator["id"]))
        rows.append({"id": creator["id"], "name": creator["name"], **numbers})
    return rows


def creator_id_for_name(name: str) -> Optional[int]:
    """Match a report's creator column to a creator, case-insensitively."""
    wanted = str(name or "").strip().casefold()
    if not wanted:
        return None
    for creator in list_influencers(active_only=False):
        if str(creator["name"]).strip().casefold() == wanted:
            return int(creator["id"])
        handle = str(creator.get("handle") or "").strip().lstrip("@").casefold()
        if handle and handle == wanted.lstrip("@"):
            return int(creator["id"])
    return None


def add_creator_access(code: str, creator_id: int) -> None:
    """Store one creator sign-in code."""
    ensure_schema()
    con = _connect()
    try:
        con.execute("INSERT INTO creator_access (code, creator_id) VALUES (?, ?)",
                    (code, int(creator_id)))
        con.commit()
    finally:
        con.close()


def creator_for_access(code: str) -> Optional[dict]:
    """The creator a live sign-in code belongs to, or None."""
    ensure_schema()
    con = _connect()
    try:
        row = con.execute(
            "SELECT a.creator_id, i.name, i.handle, i.amazon_tag, i.revenue_share_pct "
            "FROM creator_access a JOIN influencers i ON i.id = a.creator_id "
            "WHERE a.code=? AND a.revoked_at IS NULL",
            (str(code or ""),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


# ------------------------- curated feed / autopost -------------------------

def get_channel_by_id(channel_id: int) -> Optional[dict]:
    """One destination by its own id, whatever creator it belongs to."""
    con = _connect()
    try:
        row = con.execute("SELECT * FROM channels WHERE id=?", (int(channel_id),)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def set_channel_bot_state(channel_id: int, state: str, note: str = "") -> None:
    """Record what Telegram last said about our bot in this channel."""
    con = _connect()
    try:
        con.execute(
            "UPDATE channels SET bot_state=?, bot_note=?, bot_checked_at=datetime('now') WHERE id=?",
            (str(state or ""), str(note or "")[:300], int(channel_id)),
        )
        con.commit()
    finally:
        con.close()


def set_autopost_enabled(influencer_id: int, enabled: bool) -> None:
    """The per-creator switch: does the hub post into their channel at all."""
    con = _connect()
    try:
        con.execute("UPDATE influencers SET autopost_enabled=? WHERE id=?",
                    (1 if enabled else 0, int(influencer_id)))
        con.commit()
    finally:
        con.close()


def add_feed_item(deal_sig: str, deal_text: str, product_url: str = "", network: str = "",
                  source_ref: str = "", created_by: str = "") -> Optional[int]:
    """Queue one curated deal. Returns None when that deal is already queued."""
    ensure_schema()
    con = _connect()
    try:
        try:
            cur = con.execute(
                "INSERT INTO feed_items (deal_sig, deal_text, product_url, network, source_ref, created_by) "
                "VALUES (?,?,?,?,?,?)",
                (str(deal_sig), str(deal_text), str(product_url or ""), str(network or ""),
                 str(source_ref or ""), str(created_by or "")),
            )
        except sqlite3.IntegrityError:
            return None
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def list_feed_items(limit: int = 50) -> list[dict]:
    """The queue, oldest first: the order a creator's channel receives it in."""
    ensure_schema()
    con = _connect()
    try:
        rows = con.execute(
            "SELECT id, deal_sig, deal_text, product_url, network, source_ref, created_by, created_at "
            "FROM feed_items WHERE archived_at IS NULL ORDER BY id LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def get_feed_item(item_id: int) -> Optional[dict]:
    ensure_schema()
    con = _connect()
    try:
        row = con.execute("SELECT * FROM feed_items WHERE id=?", (int(item_id),)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def archive_feed_item(item_id: int) -> bool:
    """Take a deal out of the queue. What was already posted stays in the record."""
    ensure_schema()
    con = _connect()
    try:
        cur = con.execute(
            "UPDATE feed_items SET archived_at=datetime('now') WHERE id=? AND archived_at IS NULL",
            (int(item_id),))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def last_post_for_channel(channel_id: int) -> Optional[dict]:
    """The newest successful post in this channel, for the operator's screen."""
    con = _connect()
    try:
        row = con.execute(
            "SELECT deal_sig, posted_at FROM posts WHERE channel_id=? AND status='posted' "
            "ORDER BY posted_at DESC LIMIT 1",
            (int(channel_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def add_creator_share(code: str, creator_id: int) -> None:
    """Store one public share code for a creator."""
    ensure_schema()
    con = _connect()
    try:
        con.execute("INSERT INTO creator_share (code, creator_id) VALUES (?, ?)",
                    (str(code), int(creator_id)))
        con.commit()
    finally:
        con.close()


def get_creator_share(code: str) -> Optional[dict]:
    """The creator a live share code belongs to, with the name their page shows."""
    ensure_schema()
    con = _connect()
    try:
        row = con.execute(
            "SELECT s.creator_id, s.created_at, i.name, i.handle "
            "FROM creator_share s JOIN influencers i ON i.id = s.creator_id "
            "WHERE s.code=? AND s.revoked_at IS NULL",
            (str(code or ""),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def live_creator_share(creator_id: int) -> Optional[dict]:
    """This creator's one live share code, if they already have one."""
    ensure_schema()
    con = _connect()
    try:
        row = con.execute(
            "SELECT code, creator_id, created_at FROM creator_share "
            "WHERE creator_id=? AND revoked_at IS NULL ORDER BY created_at, rowid LIMIT 1",
            (int(creator_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def revoke_creator_share(code: str) -> bool:
    """Stop a printed share code resolving; the creator and their links stay."""
    ensure_schema()
    con = _connect()
    try:
        cur = con.execute(
            "UPDATE creator_share SET revoked_at=datetime('now') WHERE code=? AND revoked_at IS NULL",
            (str(code or ""),))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def revoke_creator_access(code: str) -> bool:
    ensure_schema()
    con = _connect()
    try:
        cur = con.execute(
            "UPDATE creator_access SET revoked_at=datetime('now') WHERE code=? AND revoked_at IS NULL",
            (str(code or ""),))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def recent_conversions(creator_id: int, limit: int = 5) -> list[dict]:
    """The creator's own last orders, newest first."""
    ensure_schema()
    con = _connect()
    try:
        rows = con.execute(
            "SELECT network, external_id, commission_paise, status, occurred_at "
            "FROM conversions WHERE creator_id=? ORDER BY occurred_at DESC, id DESC LIMIT ?",
            (int(creator_id), int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def creator_links_list(creator_id: int, limit: int = 5) -> list[dict]:
    """The creator's own live links, newest first."""
    ensure_schema()
    con = _connect()
    try:
        rows = con.execute(
            "SELECT code, network, target_url, created_at FROM creator_links "
            "WHERE creator_id=? AND revoked_at IS NULL ORDER BY created_at DESC LIMIT ?",
            (int(creator_id), int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def creator_for_access_by_id(creator_id: int) -> Optional[dict]:
    """The same shape as creator_for_access, for a session that already signed in."""
    ensure_schema()
    con = _connect()
    try:
        row = con.execute(
            "SELECT i.id AS creator_id, i.name, i.handle, i.amazon_tag, i.revenue_share_pct "
            "FROM influencers i WHERE i.id=?",
            (int(creator_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def find_creator_link(creator_id: int, channel_id: int, target_url: str) -> Optional[dict]:
    """An existing live link for this creator, channel and target, if any.

    Reusing it keeps one code per product per channel: clicks stay consolidated
    and a retried post does not mint a second code for the same deal.
    """
    ensure_schema()
    con = _connect()
    try:
        row = con.execute(
            "SELECT code, network FROM creator_links WHERE creator_id=? AND channel_id=? "
            "AND target_url=? AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1",
            (int(creator_id), int(channel_id or 0), str(target_url)),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def retry_deferred(deal_hash: str) -> bool:
    """Make a parked deal due now, with a fresh attempt budget."""
    con = _connect()
    try:
        cur = con.execute(
            "UPDATE deferred_deals SET not_before=0, attempts=0, updated_at=datetime('now') "
            "WHERE deal_hash=?",
            (str(deal_hash or ""),),
        )
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def recent_skipped_posts(limit: int = 50) -> list[dict]:
    """Posts that were skipped or failed outright - the ones nobody can see.

    A skipped post is not parked, so it never appears in the held queue; without
    this list the only evidence is a quiet channel.
    """
    ensure_schema()
    con = _connect()
    try:
        rows = con.execute(
            "SELECT p.id, p.status, p.error, p.created_at, p.note, "
            "       i.name AS creator, c.identifier AS channel, c.platform AS platform "
            "FROM posts p JOIN influencers i ON i.id = p.influencer_id "
            "JOIN channels c ON c.id = p.channel_id "
            "WHERE p.status <> 'posted' ORDER BY p.id DESC LIMIT ?",
            (max(1, min(200, int(limit or 50))),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def earnings_overview() -> list[dict]:
    """Every creator's links, clicks, approved money and payable, in one pass.

    Includes the quiet ones on purpose: a creator with links and no clicks is the
    signal an operator needs, and it is invisible in a list of earners.
    """
    rows = []
    for creator in list_influencers(active_only=False):
        stats = creator_link_stats(int(creator["id"]))
        money = creator_earnings(int(creator["id"]))
        rows.append({
            "id": creator["id"],
            "name": creator["name"],
            "active": bool(creator.get("active")),
            "links": stats["links"],
            "clicks": stats["clicks"],
            "last_click_at": stats["last_click_at"],
            "approved_paise": money["approved_paise"],
            "payable_paise": money["payable_paise"],
            "fee_paise": money["fee_paise"],
            "orders": money["orders"],
        })
    return rows


def set_platform_account(creator_id: int, platform: str, account_ref: str = "",
                         extra_ref: str = "") -> None:
    ensure_schema()
    con = _connect()
    try:
        con.execute(
            "INSERT INTO creator_platform_accounts (creator_id, platform, account_ref, extra_ref) "
            "VALUES (?,?,?,?) ON CONFLICT(creator_id, platform) DO UPDATE SET "
            "account_ref=excluded.account_ref, extra_ref=excluded.extra_ref, "
            "updated_at=datetime('now')",
            (int(creator_id), str(platform), str(account_ref or "").strip(),
             str(extra_ref or "").strip()),
        )
        con.commit()
    finally:
        con.close()


def get_platform_account(creator_id: int, platform: str) -> Optional[dict]:
    ensure_schema()
    con = _connect()
    try:
        row = con.execute(
            "SELECT creator_id, platform, account_ref, extra_ref, verified_at, verified_note "
            "FROM creator_platform_accounts WHERE creator_id=? AND platform=?",
            (int(creator_id), str(platform)),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def list_platform_accounts(creator_id: int) -> list[dict]:
    ensure_schema()
    con = _connect()
    try:
        rows = con.execute(
            "SELECT creator_id, platform, account_ref, extra_ref, verified_at, verified_note "
            "FROM creator_platform_accounts WHERE creator_id=? ORDER BY platform",
            (int(creator_id),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def mark_platform_verified(creator_id: int, platform: str, ok: bool, note: str = "") -> None:
    ensure_schema()
    con = _connect()
    try:
        con.execute(
            "UPDATE creator_platform_accounts SET verified_at=CASE WHEN ? THEN datetime('now') ELSE '' END, "
            "verified_note=?, updated_at=datetime('now') WHERE creator_id=? AND platform=?",
            (1 if ok else 0, str(note or "")[:300], int(creator_id), str(platform)),
        )
        con.commit()
    finally:
        con.close()


def set_flat_fee(creator_id: int, flat_fee_paise: int) -> None:
    ensure_schema()
    con = _connect()
    try:
        con.execute(
            "INSERT INTO creator_fees (creator_id, flat_fee_paise) VALUES (?,?) "
            "ON CONFLICT(creator_id) DO UPDATE SET flat_fee_paise=excluded.flat_fee_paise, "
            "updated_at=datetime('now')",
            (int(creator_id), max(0, int(flat_fee_paise))),
        )
        con.commit()
    finally:
        con.close()


def flat_fee_for(creator_id: int) -> int:
    ensure_schema()
    con = _connect()
    try:
        row = con.execute("SELECT flat_fee_paise FROM creator_fees WHERE creator_id=?",
                          (int(creator_id),)).fetchone()
        return int(row["flat_fee_paise"]) if row else 0
    finally:
        con.close()
