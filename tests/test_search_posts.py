"""The searching stage of match posts: from the queue to the match card."""

import asyncio

import pytest
from conftest import FakeScanner, drain, make_lobby, queue_session, view_text

import aoe_matchbot
from aoe_matchbot import AnalysisState
from matchbot.queue import LadderStats, QueueMode

ME, FRIEND, OTHER = 1, 2, 3
EMPIRE_WARS_1V1, DEATHMATCH = 26, 2


@pytest.fixture
def state():
    return AnalysisState()


@pytest.fixture(autouse=True)
def tracked(bot, rlink_client, ladder_stats, monkeypatch):
    rlink_client.add_player(ME, steam_id=71, solo=1000)
    rlink_client.add_player(FRIEND, steam_id=72, solo=1000)
    rlink_client.add_player(OTHER, solo=1010)
    for profile_id, name in ((ME, "Me"), (FRIEND, "Friend"), (OTHER, "Other")):
        ladder_stats[profile_id] = LadderStats(name, {QueueMode.RANKED_SOLO: 1000})
    bot.database.steam_ids = [71, 72]
    bot.database.channel_ids = [1, 2]
    # Every scan may refresh the posts.
    monkeypatch.setattr(bot, "SEARCH_REFRESH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "_schedule_live_updates", lambda announcement: None)


async def scan(bot, state, *lobbies):
    bot.lobby_scanner.lobbies = list(lobbies)
    bot.rlink_client.lobbies = {lobby.match_id: lobby for lobby in lobbies}
    await bot._analyse_lobbies(state)
    await drain(bot)


def messages(bot, channel_id=1):
    return [m for m in bot.channels[channel_id].messages if not m.deleted]


def match(match_id=20, players=(ME, OTHER), **kwargs):
    return make_lobby(match_id, [(p, i) for i, p in enumerate(players)], **kwargs)


async def test_search_is_posted_and_refreshed(bot, state):
    await scan(bot, state, queue_session(10, ME))
    for channel_id in (1, 2):
        (message,) = messages(bot, channel_id)
        assert "**Searching**" in view_text(message.view)
        assert "Nobody with a similar Elo" in view_text(message.view)
    await scan(bot, state, queue_session(10, ME), queue_session(11, OTHER))
    (message,) = messages(bot)
    assert "[Other]" in view_text(message.view)


async def test_other_players_searches_are_not_posted(bot, state):
    await scan(bot, state, queue_session(10, OTHER))
    assert messages(bot) == []


async def test_search_post_becomes_the_match_post(bot, state):
    await scan(bot, state, queue_session(10, ME))
    (message,) = messages(bot)
    # The map is not settled yet: the search post stays as it is.
    unsettled = match(settled=False)
    await scan(bot, state, queue_session(10, ME), unsettled)
    assert "**Searching**" in view_text(message.view)
    await scan(bot, state, queue_session(10, ME), match())
    assert messages(bot) == [message]
    assert "**Matched**" in view_text(message.view)
    assert bot.searches == {}
    assert bot.active_posts[20].messages[0] is message
    # The session stays open through the game, without a new search post.
    await scan(bot, state, queue_session(10, ME, delay=480), match(start=5))
    assert messages(bot) == [message]
    assert "**Live**" in view_text(message.view)


async def test_cancelled_search_is_deleted(bot, state):
    await scan(bot, state, queue_session(10, ME))
    (message,) = messages(bot)
    await scan(bot, state)
    assert not message.deleted  # could be a hiccup
    await scan(bot, state)
    assert message.deleted
    assert bot.searches == {}
    assert messages(bot) == []


async def test_party_has_one_post(bot, state):
    await scan(bot, state, queue_session(10, ME, FRIEND))
    (message,) = messages(bot)
    assert "party of 2" in view_text(message.view)


async def test_searches_that_meet_leave_one_post(bot, state):
    await scan(bot, state, queue_session(10, ME), queue_session(11, FRIEND))
    assert len(messages(bot)) == 2
    await scan(
        bot,
        state,
        queue_session(10, ME),
        queue_session(11, FRIEND),
        match(players=(ME, FRIEND)),
    )
    for channel_id in (1, 2):
        (message,) = messages(bot, channel_id)
        assert "**Matched**" in view_text(message.view)


async def test_dodged_match_opens_a_new_search_post(bot, state):
    search = queue_session(10, ME)
    await scan(bot, state, search)
    await scan(bot, state, search, match())
    await scan(bot, state, search, match(players=(ME,)))
    await scan(bot, state, search, match(players=(ME,)))
    first, second = messages(bot)
    assert 20 not in bot.active_posts
    assert "Cancelled" in view_text(first.view)
    assert "**Searching**" in view_text(second.view)


async def test_match_in_an_untracked_mode_deletes_the_post(bot, state):
    await scan(bot, state, queue_session(10, ME))
    await scan(bot, state, queue_session(10, ME), match(game_mode_id=EMPIRE_WARS_1V1))
    assert messages(bot) == []


async def test_untracked_mode_is_not_posted(bot, state, ladder_stats):
    ladder_stats[ME] = LadderStats("Me", {}, {QueueMode.EMPIRE_WARS_SOLO: 5})
    await scan(bot, state, queue_session(10, ME))
    assert messages(bot) == []
    assert bot.searches[10].ignored
    # The match itself decides again.
    await scan(bot, state, queue_session(10, ME), match())
    assert "**Matched**" in view_text(messages(bot)[0].view)


async def test_failing_stats_are_tried_again(bot, state, monkeypatch, ladder_stats):
    async def fail(session):
        raise RuntimeError("offline")

    with monkeypatch.context() as m:
        m.setattr(bot.queue_tracker, "search_summary", fail)
        await scan(bot, state, queue_session(10, ME))
    assert messages(bot) == []
    await scan(bot, state, queue_session(10, ME))
    assert len(messages(bot)) == 1


async def test_match_found_while_the_search_is_being_posted(bot, state, monkeypatch):
    gate = asyncio.Event()
    summary = bot.queue_tracker.search_summary

    async def slow(session):
        await gate.wait()
        return await summary(session)

    monkeypatch.setattr(bot.queue_tracker, "search_summary", slow)
    bot.lobby_scanner.lobbies = [queue_session(10, ME)]
    await bot._analyse_lobbies(state)
    await asyncio.sleep(0)
    bot.lobby_scanner.lobbies.append(match())
    publishing = asyncio.create_task(bot._analyse_lobbies(state))
    await asyncio.sleep(0.01)
    gate.set()
    await publishing
    await drain(bot)
    (message,) = messages(bot)
    assert "**Matched**" in view_text(message.view)


async def test_deleted_search_message_is_posted_again_as_match(bot, state):
    import discord

    await scan(bot, state, queue_session(10, ME))
    (message,) = messages(bot)

    async def edit(view=None):
        raise discord.NotFound(
            type("R", (), {"status": 404, "reason": "Not Found"})(), "gone"
        )

    message.edit = edit
    await scan(bot, state, queue_session(10, ME), match())
    assert "**Matched**" in view_text(messages(bot)[-1].view)


async def restarted(bot, tmp_path):
    new = aoe_matchbot.AoeMatchBot(
        rlink_client=bot.rlink_client,
        db_file=bot.database_file,
        config=bot.config,
    )
    new.database = bot.database
    new.lobby_scanner = FakeScanner()
    new.aoe2companion = bot.aoe2companion
    new.get_channel = new_channels = bot.get_channel
    assert new_channels
    new.channels = bot.channels
    new.SEARCH_REFRESH_INTERVAL_SECONDS = 0
    new._schedule_live_updates = lambda announcement: None
    new._restore_searches()
    return new


async def test_search_is_followed_after_a_restart(bot, state, tmp_path):
    await scan(bot, state, queue_session(10, ME))
    (message,) = messages(bot)
    new = await restarted(bot, tmp_path)
    await scan(new, AnalysisState(), queue_session(10, ME))
    assert messages(bot) == [message]
    assert new.lobby_scanner.extra_ids_calls == [[10]]
    await scan(new, AnalysisState(), queue_session(10, ME), match())
    assert "**Matched**" in view_text(message.view)


async def test_search_that_ended_during_a_restart_is_deleted(bot, state, tmp_path):
    await scan(bot, state, queue_session(10, ME))
    new = await restarted(bot, tmp_path)
    new_state = AnalysisState()
    await scan(new, new_state)
    await scan(new, new_state)
    assert messages(bot) == []
    assert (await restarted(new, tmp_path)).searches == {}


async def test_removing_the_last_player_deletes_the_post(bot, state):
    await scan(bot, state, queue_session(10, ME))
    bot.database.steam_ids = []
    await scan(bot, state, queue_session(10, ME))
    assert messages(bot) == []
