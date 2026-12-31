"""What actually gets posted: the creator's own tagged URL, or nothing.

The model is two tracks. A creator's link is built with the account they
supplied and posted in full, so the destination is visible before the click. A
creator who has not supplied an account does not post, and nothing is ever
signed with the hub's shared tag.

Nothing is sent: the channel post is faked and the composed text is inspected.
"""

from __future__ import annotations

import asyncio

import pytest

from influencer_hub import config, db, pipeline, platform_accounts

DEAL = "NIRLON Shirt at ₹399 — Sizes: M, L, XL https://www.amazon.in/dp/B0D9P2M1PB"


@pytest.fixture()
def capture(monkeypatch):
    sent = []

    async def post(identifier, text, **kwargs):
        sent.append({"identifier": identifier, "text": text})

    monkeypatch.setattr(pipeline.telegram_ops, "post_to_channel", post)
    monkeypatch.setattr(config, "AMAZON_ASSOCIATE_TAG", "ourhub-21")
    monkeypatch.setattr(config, "AFFILIATE_SHORT_LINK_BASE_URL", "https://go.example.in")
    return sent


def creator_with_channel(name: str, tag: str) -> int:
    creator = db.add_influencer(name, tag)
    db.add_channel(creator, "telegram", f"@{name.lower().replace(' ', '')}", status="ready")
    db.set_platform_account(creator, "amazon", tag)
    return creator


def test_the_posted_text_carries_the_creators_own_tagged_url(capture):
    creator = creator_with_channel("Ravi Loots", "ravi-21")
    result = asyncio.run(pipeline.render_and_dispatch(DEAL, [creator]))

    assert list(result[creator].values()) == ["posted"]
    posted = capture[0]["text"]
    assert "https://www.amazon.in/dp/B0D9P2M1PB?tag=ravi-21" in posted
    assert "/a/" not in posted
    assert "/g/" not in posted
    assert platform_accounts.AMAZON_DISCLOSURE in posted


def test_five_creators_get_five_posts_with_their_own_tags(capture):
    creators = [creator_with_channel(f"Creator {n}", f"creator{n}-21") for n in range(1, 6)]
    result = asyncio.run(pipeline.render_and_dispatch(DEAL, creators))

    assert len(capture) == 5
    assert all(list(result[c].values()) == ["posted"] for c in creators)
    for post in capture:
        handle = post["identifier"].lstrip("@").replace("creator", "")
        assert f"tag=creator{handle}-21" in post["text"]


def test_a_creator_without_an_account_does_not_post(capture):
    creator = db.add_influencer("No Account", "")
    db.add_channel(creator, "telegram", "@noaccount", status="ready")

    result = asyncio.run(pipeline.render_and_dispatch(DEAL, [creator]))

    assert list(result[creator].values())[0].startswith("skipped:")
    assert capture == []


def test_the_shared_hub_tag_is_never_used(capture):
    creator = db.add_influencer("Borrowed Tag", "ourhub-21")
    db.add_channel(creator, "telegram", "@borrowed", status="ready")

    result = asyncio.run(pipeline.render_and_dispatch(DEAL, [creator]))

    assert list(result[creator].values())[0].startswith("skipped:")
    assert capture == []


def test_a_retried_post_carries_the_same_url(capture):
    creator = creator_with_channel("Ravi Loots", "ravi-21")
    asyncio.run(pipeline.render_and_dispatch(DEAL, [creator]))
    first = capture[0]["text"]

    with db._connect() as conn:
        conn.execute("DELETE FROM posts")
    asyncio.run(pipeline.render_and_dispatch(DEAL, [creator]))
    second = capture[-1]["text"]

    assert first == second


def test_an_approval_post_is_not_retagged_or_disclosed(capture):
    creator = creator_with_channel("Ravi Loots", "ravi-21")
    channel = db.list_channels(creator)[0]
    inf = db.get_influencer(creator)
    text, problem = pipeline._with_platform_links(
        "deal https://www.amazon.in/dp/B0D9P2M1PB?tag=source-21", inf, channel, "approval")
    assert problem == ""
    assert "tag=source-21" in text
    assert platform_accounts.AMAZON_DISCLOSURE not in text
