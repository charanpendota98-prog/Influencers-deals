"""The Telegram auto-post lane: link, queue, post with their own tag, never twice.

The bot is faked at the HTTP edge - ``poster(url, payload)`` - so every test
states exactly what Telegram answered, and nothing here opens a socket.
"""

from __future__ import annotations

import pytest

from influencer_hub import autopost, config, db, link_router, platform_accounts

DEAL = "NIRLON Shirt at ₹399 — Sizes: M, L, XL https://www.amazon.in/dp/B0D9P2M1PB"
OTHER_DEAL = "Roadster Jeans at ₹899 https://www.amazon.in/dp/B0C7X1QQ2Z"


class FakeBot:
    """A Bot API that answers what the test says it answers."""

    def __init__(self, member=None, me=None, send=None):
        self.calls: list[tuple[str, dict]] = []
        self.member = member if member is not None else {
            "ok": True, "result": {"status": "administrator", "can_post_messages": True}}
        self.me = me if me is not None else {"ok": True, "result": {"id": 4242, "username": "hub_bot"}}
        self.send = send

    def __call__(self, url, payload):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, dict(payload)))
        if method == "getMe":
            return self.me
        if method == "getChatMember":
            return self.member
        if method == "sendMessage":
            return self.send(payload) if self.send else {"ok": True, "result": {"message_id": 11}}
        raise AssertionError(f"unexpected bot method {method}")

    def sent(self) -> list[dict]:
        return [payload for method, payload in self.calls if method == "sendMessage"]


@pytest.fixture()
def hub(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "autopost.sqlite3")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_PASSWORD", "owner-password-16chars")
    monkeypatch.setattr(config, "ADMIN_TOTP_SECRET", "")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setattr(config, "AMAZON_ASSOCIATE_TAG", "ourhub-21")
    monkeypatch.setattr(config, "BOT_TOKEN", "4242:test-token")
    monkeypatch.setattr(config, "BOT_USERNAME", "hub_bot")
    db.init()
    import dashboard.app as dashboard_module

    monkeypatch.setattr(dashboard_module.app, "testing", True)
    return dashboard_module


def a_linked_creator(name="Ravi Loots", tag="ravi-21", channel="@raviloots",
                     linked=True, enabled=True):
    creator_id = db.add_influencer(name, tag)
    if tag:
        db.set_platform_account(creator_id, "amazon", tag)
    channel_id = db.add_channel(creator_id, "telegram", channel, status="ready")
    if linked:
        db.set_channel_bot_state(channel_id, "linked", "bot is administrator")
    db.set_autopost_enabled(creator_id, enabled)
    return creator_id, channel_id


# --------------------------------------------------------------------------
# what Telegram says about our bot
# --------------------------------------------------------------------------

def test_an_admin_that_may_post_is_linked(hub):
    bot = FakeBot()
    answer = autopost.check_channel("@raviloots", poster=bot)
    assert answer["state"] == "linked"
    assert answer["ok"] is True
    assert [method for method, _ in bot.calls] == ["getMe", "getChatMember"]


def test_an_admin_without_the_post_permission_is_not_linked(hub):
    bot = FakeBot(member={"ok": True, "result": {"status": "administrator",
                                                 "can_post_messages": False}})
    assert autopost.check_channel("@raviloots", poster=bot)["state"] == "not_admin"


def test_a_plain_member_is_not_an_admin(hub):
    bot = FakeBot(member={"ok": True, "result": {"status": "member"}})
    assert autopost.check_channel("@raviloots", poster=bot)["state"] == "not_admin"


def test_a_channel_telegram_does_not_know_is_not_linked(hub):
    bot = FakeBot(member={"ok": False, "description": "Bad Request: chat not found"})
    answer = autopost.check_channel("@nowhere", poster=bot)
    assert answer["state"] == "not_linked"
    assert "chat not found" in answer["note"]


def test_no_bot_token_is_named_not_guessed(hub, monkeypatch):
    monkeypatch.setattr(config, "BOT_TOKEN", "")
    assert autopost.check_channel("@raviloots", poster=FakeBot())["state"] == "no_bot"


def test_a_network_failure_is_an_error_not_a_pass(hub):
    def explode(url, payload):
        raise OSError("connection reset")

    answer = autopost.check_channel("@raviloots", poster=explode)
    assert answer["state"] == "error"
    assert "test-token" not in answer["note"]


def test_linking_records_what_telegram_said(hub):
    creator_id, channel_id = a_linked_creator(linked=False)
    answer = autopost.link_channel(creator_id, channel_id, poster=FakeBot())
    assert answer["state"] == "linked"
    assert db.get_channel_by_id(channel_id)["bot_state"] == "linked"
    assert db.get_channel_by_id(channel_id)["bot_checked_at"]


def test_a_channel_of_another_creator_cannot_be_linked(hub):
    _, channel_id = a_linked_creator()
    other, _ = a_linked_creator(name="Sita Deals", tag="sita-21", channel="@sitadeals")
    with pytest.raises(ValueError):
        autopost.link_channel(other, channel_id, poster=FakeBot())


# --------------------------------------------------------------------------
# the curated feed
# --------------------------------------------------------------------------

def test_a_deal_is_queued_once_with_its_network(hub):
    first = autopost.add_deal(DEAL, source_ref="Loot Deals TG")
    again = autopost.add_deal(DEAL, source_ref="Loot Deals TG")

    assert first["queued"] is True
    assert first["network"] == "amazon"
    assert first["product_url"] == "https://www.amazon.in/dp/B0D9P2M1PB"
    assert again == {"queued": False, "reason": "already_queued"}
    assert len(db.list_feed_items()) == 1


def test_an_empty_deal_is_not_queued(hub):
    assert autopost.add_deal("   ")["reason"] == "empty"
    assert db.list_feed_items() == []


def test_an_archived_deal_leaves_the_queue(hub):
    item = autopost.add_deal(DEAL)
    assert db.archive_feed_item(item["id"]) is True
    assert db.list_feed_items() == []


# --------------------------------------------------------------------------
# posting
# --------------------------------------------------------------------------

def test_a_post_carries_the_creators_own_tag_and_the_disclosure(hub):
    creator_id, _ = a_linked_creator()
    autopost.add_deal(DEAL)
    bot = FakeBot()

    summary = autopost.run(1, poster=bot)

    assert summary["posted"] == 1
    text = bot.sent()[0]["text"]
    assert "https://www.amazon.in/dp/B0D9P2M1PB?tag=ravi-21" in text
    assert platform_accounts.AMAZON_DISCLOSURE in text
    assert "ourhub-21" not in text
    assert bot.sent()[0]["chat_id"] == "@raviloots"


def test_the_post_is_written_to_the_record(hub):
    creator_id, channel_id = a_linked_creator()
    item = autopost.add_deal(DEAL)

    autopost.run(1, poster=FakeBot())

    assert db.already_posted(creator_id, channel_id, db.get_feed_item(item["id"])["deal_sig"])


def test_the_same_deal_never_goes_into_the_same_channel_twice(hub):
    a_linked_creator()
    autopost.add_deal(DEAL)
    bot = FakeBot()

    assert autopost.run(1, poster=bot)["posted"] == 1
    second = autopost.run(1, poster=bot)

    assert second["posted"] == 0
    assert len(bot.sent()) == 1


def test_two_creators_each_get_their_own_tag(hub):
    a_linked_creator()
    a_linked_creator(name="Sita Deals", tag="sita-21", channel="@sitadeals")
    autopost.add_deal(DEAL)
    bot = FakeBot()

    assert autopost.run(1, poster=bot)["posted"] == 2

    texts = [payload["text"] for payload in bot.sent()]
    assert any("tag=ravi-21" in text for text in texts)
    assert any("tag=sita-21" in text for text in texts)
    assert all("ourhub-21" not in text for text in texts)


def test_one_tick_posts_one_deal_per_channel(hub):
    a_linked_creator()
    autopost.add_deal(DEAL)
    autopost.add_deal(OTHER_DEAL)
    bot = FakeBot()

    assert autopost.run(1, poster=bot)["posted"] == 1
    assert len(bot.sent()) == 1


def test_a_creator_without_their_own_tag_is_skipped_by_name(hub):
    creator_id = db.add_influencer("New Creator", "")
    db.add_channel(creator_id, "telegram", "@newcreator", status="ready")
    db.set_channel_bot_state(db.list_channels(creator_id)[0]["id"], "linked")
    db.set_autopost_enabled(creator_id, True)
    autopost.add_deal(DEAL)
    bot = FakeBot()

    summary = autopost.run(1, poster=bot)

    assert summary["posted"] == 0
    assert bot.sent() == []
    assert summary["detail"][0]["state"] == "no_tag"


def test_a_paused_creator_is_not_posted(hub):
    a_linked_creator(enabled=False)
    autopost.add_deal(DEAL)
    bot = FakeBot()

    summary = autopost.run(1, poster=bot)

    assert summary["posted"] == 0
    assert bot.sent() == []
    assert summary["detail"][0]["state"] == "paused"


def test_a_channel_where_the_bot_is_not_admin_is_not_posted(hub):
    creator_id, channel_id = a_linked_creator(linked=False)
    db.set_channel_bot_state(channel_id, "not_admin", "the bot is a member")
    autopost.add_deal(DEAL)
    bot = FakeBot()

    summary = autopost.run(1, poster=bot)

    assert summary["posted"] == 0
    assert bot.sent() == []
    assert summary["detail"][0]["state"] == "not_admin"


def test_telegram_refusing_the_send_marks_the_channel(hub):
    creator_id, channel_id = a_linked_creator()
    autopost.add_deal(DEAL)
    bot = FakeBot(send=lambda payload: {
        "ok": False, "error_code": 400,
        "description": "Bad Request: not enough rights to send text messages to the chat"})

    summary = autopost.run(1, poster=bot)

    assert summary["failed"] == 1
    assert db.get_channel_by_id(channel_id)["bot_state"] == "not_admin"


def test_outside_the_posting_window_nothing_goes_out(hub):
    creator_id, channel_id = a_creator_in_window("00:00-00:01")
    autopost.add_deal(DEAL)
    bot = FakeBot()

    summary = autopost.run(1, poster=bot)

    assert summary["posted"] == 0
    assert summary["detail"][0]["state"] == "outside_window"


def a_creator_in_window(window: str):
    creator_id, channel_id = a_linked_creator()
    con = db._connect()
    try:
        con.execute("UPDATE channels SET posting_schedule=? WHERE id=?", (window, channel_id))
        con.commit()
    finally:
        con.close()
    return creator_id, channel_id


def test_without_a_bot_token_nothing_posts(hub, monkeypatch):
    monkeypatch.setattr(config, "BOT_TOKEN", "")
    a_linked_creator()
    autopost.add_deal(DEAL)

    summary = autopost.run(1, poster=FakeBot())

    assert summary["reason"] == "no_bot_token"
    assert summary["posted"] == 0


def test_an_empty_queue_is_not_an_error(hub):
    a_linked_creator()
    assert autopost.run(1, poster=FakeBot())["reason"] == "empty_feed"


# --------------------------------------------------------------------------
# the named state
# --------------------------------------------------------------------------

def test_each_missing_piece_has_its_own_name(hub):
    creator_id = db.add_influencer("No Channel", "nc-21")
    db.set_platform_account(creator_id, "amazon", "nc-21")
    assert autopost.state_for(creator_id)["state"] == "not_linked"

    channel_id = db.add_channel(creator_id, "telegram", "@nc", status="ready")
    assert autopost.state_for(creator_id)["state"] == "unchecked"

    db.set_channel_bot_state(channel_id, "linked")
    assert autopost.state_for(creator_id)["state"] == "paused"

    db.set_autopost_enabled(creator_id, True)
    assert autopost.state_for(creator_id)["state"] == "ready"

    db.set_platform_account(creator_id, "amazon", "")
    db.update_influencer(creator_id, amazon_tag="")
    assert autopost.state_for(creator_id)["state"] == "no_tag"


def test_the_creator_page_names_the_state_instead_of_dropping_it(hub):
    from influencer_hub import creator_links

    creator_id = db.add_influencer("No Channel", "nc-21")
    db.set_platform_account(creator_id, "amazon", "nc-21")
    code = creator_links.mint_access(creator_id)

    with hub.app.test_client() as client:
        page = client.get(f"/c/{code}").get_data(as_text=True)

    assert "No Telegram channel connected yet" in page
    assert "@hub_bot" in page
    assert "₹" in page  # the creator's own numbers stay theirs


def test_the_operator_screen_lists_the_state_and_the_queue(hub):
    a_linked_creator()
    autopost.add_deal(DEAL, source_ref="Loot Deals TG")

    with hub.app.test_client() as client:
        page = client.get("/autopost")

    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "Ravi Loots" in body
    assert "ready" in body
    assert "NIRLON Shirt" in body
    assert "Loot Deals TG" in body


def test_the_operator_can_queue_a_deal_from_the_screen(hub):
    with hub.app.test_client() as client:
        client.post("/autopost/feed/add", data={"deal_text": DEAL, "source_ref": "TG"})

    items = db.list_feed_items()
    assert len(items) == 1
    assert items[0]["network"] == "amazon"


def test_the_switch_turns_the_lane_on_and_off(hub):
    creator_id, _ = a_linked_creator(enabled=False)

    with hub.app.test_client() as client:
        client.post(f"/autopost/toggle/{creator_id}")

    assert db.get_influencer(creator_id)["autopost_enabled"] == 1


def test_the_share_page_is_public_without_a_login(hub, monkeypatch):
    """A printed QR must open for somebody who is not signed in."""
    from influencer_hub import creator_links, share_kit

    creator_id, _ = a_linked_creator()
    code = share_kit.ensure_code(creator_id)
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://hub.example")
    monkeypatch.setattr(hub.app, "testing", False)

    with hub.app.test_client() as client:
        response = client.get(f"/s/{code}")

    assert response.status_code == 200


def test_the_amazon_link_in_a_post_is_never_shortened(hub):
    a_linked_creator()
    autopost.add_deal(DEAL)
    bot = FakeBot()

    autopost.run(1, poster=bot)

    text = bot.sent()[0]["text"]
    assert "/g/" not in text
    assert link_router.classify_url(
        "https://www.amazon.in/dp/B0D9P2M1PB?tag=ravi-21") == "amazon"
