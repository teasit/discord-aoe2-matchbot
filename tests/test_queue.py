"""`/queue`: searching and playing players, their modes and the Discord post."""

import asyncio
from types import SimpleNamespace

import discord
import pytest
from conftest import (
    FakeAoe2Companion,
    FakeChannel,
    FakeInteraction,
    make_lobby,
    queue_session,
    view_text,
)
from discord.components import _component_factory

from matchbot import queue, rlink
from matchbot.queue import (
    LadderStats,
    LadderStatsCache,
    Party,
    QueueMode,
    QueueMonitor,
    QueuePlayer,
    QueueSummary,
    QueueTracker,
    guess_mode,
    mode_of_match_type,
    parse_personal_stats,
    split_players,
    summarize_search,
)
from matchbot.ui import (
    QueueModeButton,
    build_queue_view,
    build_search_view,
    elo_histogram,
    queue_player_messages,
)

RM_1V1, RM_2V2, QP_1V1, EW_1V1 = 6, 7, 18, 26


def game(match_id, *profile_ids, mode=RM_1V1, start=None):
    players = [(p, i % 2) for i, p in enumerate(profile_ids)]
    return make_lobby(match_id, players, game_mode_id=mode, start=start)


def ids(players):
    return sorted(p.profile_id for p in players)


def test_unmatched_session_is_searching():
    searching, playing = split_players([queue_session(1, 10), queue_session(2, 11)])
    assert ids(searching) == [10, 11]
    assert playing == []
    assert searching[0].mode is None


def test_matched_players_are_playing_in_the_mode_of_the_game():
    lobbies = [queue_session(1, 10), queue_session(2, 11), game(3, 10, 11, mode=EW_1V1)]
    searching, playing = split_players(lobbies)
    assert searching == []
    assert {p.mode for p in playing} == {QueueMode.EMPIRE_WARS_SOLO}


def test_requeued_player_is_searching_despite_the_old_game():
    lobbies = [queue_session(1, 10, delay=480), game(2, 10, 11), queue_session(5, 10)]
    searching, playing = split_players(lobbies)
    assert ids(searching) == [10]
    assert playing == []


def test_launched_session_without_known_game_is_ignored():
    assert split_players([queue_session(1, 10, delay=480)]) == ([], [])


def test_custom_lobbies_are_ignored():
    lobbies = [queue_session(1, 10), make_lobby(2, [(10, 0)], game_mode_id=0)]
    assert ids(split_players(lobbies)[0]) == [10]


def test_quickplay_session_and_party_size():
    searching, _ = split_players([queue_session(1, 10, 11, quickplay=True)])
    assert [(p.quickplay, p.party_size) for p in searching] == [(True, 2)] * 2


def test_searching_time_from_the_id_rate():
    # 400 ids in 100 s; the session is 240 ids old.
    lobbies = [
        game(100, 1, start=1000),
        game(500, 2, start=1100),
        queue_session(260, 10),
    ]
    assert split_players(lobbies)[0][0].searching_seconds == 60


def test_mode_of_match_type():
    assert mode_of_match_type(RM_1V1) == QueueMode.RANKED_SOLO
    assert mode_of_match_type(69) == QueueMode.RANKED_TEAM
    assert mode_of_match_type(QP_1V1) == QueueMode.QUICKPLAY_SOLO
    assert mode_of_match_type(21) == QueueMode.QUICKPLAY_TEAM
    assert mode_of_match_type(28) == QueueMode.EMPIRE_WARS_TEAM
    assert mode_of_match_type(2) is None


SOLO, TEAM = QueueMode.RANKED_SOLO, QueueMode.RANKED_TEAM
EW_SOLO, EW_TEAM = QueueMode.EMPIRE_WARS_SOLO, QueueMode.EMPIRE_WARS_TEAM
QP_SOLO, QP_TEAM = QueueMode.QUICKPLAY_SOLO, QueueMode.QUICKPLAY_TEAM


@pytest.mark.parametrize(
    "last_match, party_size, quickplay, expected",
    [
        ({SOLO: 200, TEAM: 100}, 1, False, SOLO),
        ({SOLO: 100, TEAM: 200}, 1, False, TEAM),
        ({SOLO: 200, TEAM: 100}, 2, False, TEAM),
        ({EW_SOLO: 5}, 1, False, EW_SOLO),
        ({EW_SOLO: 5}, 3, False, EW_TEAM),
        ({}, 1, False, SOLO),
        # Only ladders of the searched kind count.
        ({SOLO: 100, QP_TEAM: 200}, 1, False, SOLO),
        ({SOLO: 200, QP_TEAM: 100}, 1, True, QP_TEAM),
        ({SOLO: 200}, 1, True, QP_SOLO),
        ({QP_SOLO: 200}, 2, True, QP_TEAM),
    ],
)
def test_guess_mode(last_match, party_size, quickplay, expected):
    player = QueuePlayer(1, party_size=party_size, quickplay=quickplay)
    assert guess_mode(player, LadderStats(last_match=last_match)) == expected


def test_parse_personal_stats():
    def row(group, leaderboard, rating, date):
        return {
            "statgroup_id": group,
            "leaderboard_id": leaderboard,
            "rating": rating,
            "lastmatchdate": date,
        }

    data = {
        "statGroups": [
            {"id": 7, "members": [{"profile_id": 1, "alias": "Bob"}]},
            {
                "id": 8,
                "members": [{"profile_id": 1, "alias": "Bob"}, {"profile_id": 2}],
            },
        ],
        "leaderboardStats": [
            row(7, 3, 1200, 50),
            row(7, 4, -1, -1),
            row(7, 1, 900, 60),
            row(8, 3, 1500, 70),
        ],
    }
    assert parse_personal_stats(data) == {
        1: LadderStats(name="Bob", ratings={SOLO: 1200}, last_match={SOLO: 50})
    }


class FakeClient:
    def __init__(self, lobbies):
        self.lobbies = lobbies
        self.scans = 0

    async def get_newest_lobby_id(self):
        return max(lobby.match_id for lobby in self.lobbies)

    async def get_lobbies_by_match_ids(self, match_ids):
        self.scans += 1
        return [lobby for lobby in self.lobbies if lobby.match_id in match_ids]


async def test_summary_filters_by_mode_and_reuses_the_scan(ladder_stats):
    ladder_stats[10] = LadderStats("Solo", {SOLO: 1100, TEAM: 900}, {SOLO: 2, TEAM: 1})
    ladder_stats[11] = LadderStats("Team", {SOLO: 1000, TEAM: 1300}, {SOLO: 1, TEAM: 2})
    ladder_stats[20] = LadderStats("InGame", {SOLO: 1500})
    client = FakeClient(
        [queue_session(1, 10), queue_session(2, 11), queue_session(3, 20), game(4, 20)]
        + [queue_session(5, 30), game(6, 30, mode=RM_2V2)]
    )
    monitor = QueueMonitor(client, LadderStatsCache(FakeAoe2Companion()))

    solo = await monitor.summary(QueueMode.RANKED_SOLO)
    assert [(p.name, p.rating) for p in solo.searching] == [("Solo", 1100)]
    assert [(p.name, p.rating) for p in solo.playing] == [("InGame", 1500)]
    # Players in games of other modes are not looked up.
    assert ladder_stats.requested == [[10, 11, 20]]

    team = await monitor.summary(QueueMode.RANKED_TEAM)
    assert [(p.name, p.rating) for p in team.searching] == [("Team", 1300)]
    # Without stats the player still counts.
    assert [(p.name, p.rating) for p in team.playing] == [(None, None)]

    everyone = await monitor.summary(QueueMode.ALL)
    assert [p.rating for p in everyone.searching] == [1100, 1000]
    assert client.scans == 1


async def test_snapshot_expires(ladder_stats, monkeypatch):
    client = FakeClient([queue_session(1, 10)])
    monitor = QueueMonitor(client, LadderStatsCache(FakeAoe2Companion()))
    await monitor.summary(QueueMode.ALL)
    monitor._snapshot.taken_at -= queue.SNAPSHOT_CACHE_SECONDS + 1
    await monitor.summary(QueueMode.ALL)
    assert client.scans == 2


async def test_summary_uses_the_quickplay_ladders(ladder_stats):
    ladder_stats[10] = LadderStats("Bob", {SOLO: 1500}, {SOLO: 9})
    companion = FakeAoe2Companion()
    companion.ladders = {"qp_rm_1v1": {10: (900, 1)}, "qp_rm_team": {10: (800, 2)}}
    client = FakeClient([queue_session(1, 10, quickplay=True)])
    monitor = QueueMonitor(client, LadderStatsCache(companion))
    team = await monitor.summary(QP_TEAM)
    assert [(p.name, p.rating) for p in team.searching] == [("Bob", 800)]
    assert (await monitor.summary(QP_SOLO)).searching == []


# --- Likely opponents ---------------------------------------------------------


def party(rating, size=1, mode=SOLO, first_id=100):
    players = [
        QueuePlayer(first_id + i, party_size=size, name=f"P{first_id + i}")
        for i in range(size)
    ]
    for player in players:
        player.rating = rating
    return Party(players, mode)


def test_opponents_are_grouped_by_the_usual_gap():
    own = party(1000)
    near, far, out = party(1020, first_id=1), party(950, first_id=2), party(1100)
    out.players[0].profile_id = 3
    result = summarize_search(own, [own, far, out, near, party(1000, mode=TEAM)])
    assert result.very_likely == [near]
    assert result.likely == [far]
    assert result.searching_count == 4
    assert sorted(result.ratings) == [950, 1000, 1020, 1100]


def test_larger_parties_are_no_opponents_of_a_party():
    own = party(1000, 3, TEAM, 1)
    pair, four = party(1010, 2, TEAM, 10), party(1000, 4, TEAM, 20)
    assert summarize_search(own, [own, pair, four]).very_likely == [pair]
    # A single player can end up in any team size.
    single = party(1000, 1, TEAM, 30)
    assert four in summarize_search(single, [single, four]).very_likely


def test_party_without_rating_has_no_likely_opponents():
    result = summarize_search(party(None), [party(1000, first_id=1)])
    assert result.very_likely == result.likely == []
    assert "No rating yet" in view_text(build_search_view(result, 1))


def test_search_view_of_a_party_of_three():
    own = party(1118, 3, TEAM, 1)
    trio, single = party(1121, 3, TEAM, 10), party(1050, 1, TEAM, 20)
    text = view_text(build_search_view(summarize_search(own, [own, trio, single]), 7))
    assert "### Ranked Team · party of 3" in text
    assert "Probably 3v3, maybe 4v4" in text
    assert "**Searching** since <t:7:R>" in text
    assert "Average Elo 1118" in text
    assert "[P10]" in text and "· **+3** ·" in text
    assert "· **−68** ·" in text
    assert "◀ you" in text
    assert "7 players searching this mode" in text


def test_long_opponent_lists_are_cut():
    own = party(1000)
    others = [party(1000, first_id=i) for i in range(20)]
    text = view_text(build_search_view(summarize_search(own, others), 1))
    assert text.count("**±0**") == 8
    assert "12 more in range" in text


# --- Following the queue ------------------------------------------------------


def tracker(*lobbies):
    client = FakeClient(list(lobbies))
    return client, QueueTracker(client, LadderStatsCache(FakeAoe2Companion()))


def test_tracker_asks_for_a_backfill_once():
    _, queue_tracker = tracker()
    assert not queue_tracker.observe([])
    assert queue_tracker.observe([queue_session(1, 10)])
    assert not queue_tracker.observe([queue_session(2, 11)])


async def test_backfill_loads_earlier_searches():
    client, queue_tracker = tracker(queue_session(10, 1), queue_session(900, 2))
    queue_tracker.observe([client.lobbies[1]])
    assert queue_tracker.searching_sessions([1]) == []
    await queue_tracker.backfill()
    assert [s.match_id for s in queue_tracker.searching_sessions([1])] == [10]


async def test_recheck_drops_closed_sessions():
    client, queue_tracker = tracker(queue_session(1, 10), queue_session(2, 11))
    queue_tracker.observe(client.lobbies)
    client.lobbies = client.lobbies[1:]
    await queue_tracker.recheck()
    assert queue_tracker.searching_sessions([10]) == []
    assert len(queue_tracker.searching_sessions([11])) == 1
    await queue_tracker.recheck()
    assert client.scans == 1  # not again within RECHECK_SECONDS


def test_match_of_session_and_dodge():
    _, queue_tracker = tracker()
    search, match = queue_session(5, 10), game(6, 10, 11)
    queue_tracker.observe([game(1, 10, 12), search, match])
    assert queue_tracker.match_of(search) is match
    assert queue_tracker.searching_sessions([10]) == []
    queue_tracker.match_dodged(6)
    queue_tracker.observe([match])  # still returned for a while
    assert queue_tracker.searching_sessions([10]) == [search]


# --- Rendering ----------------------------------------------------------------


def test_histogram():
    rows = elo_histogram([450, 1000, 1100], [1150, 1199, 2600]).splitlines()
    assert [r.split()[0] for r in rows] == (
        ["Elo", "<600", "600+", "800+", "1000+", "1200+", "1400+", "1600+"]
        + ["1800+", "2000+"]
    )
    assert rows[4].split() == ["1000+", "█" * 12, "2", "2"]
    assert rows[1].split() == ["<600", "█" * 3, "1", "0"]
    assert len({len(r) for r in rows}) == 1
    assert elo_histogram([], []) == ""


def summary(searching=(), playing=(), mode=QueueMode.RANKED_SOLO):
    return QueueSummary(mode, list(searching), list(playing), 1700000000, 1200)


def test_queue_view():
    text = view_text(
        build_queue_view(
            summary(
                [QueuePlayer(1, rating=1000), QueuePlayer(2)],
                [QueuePlayer(3, rating=1200)],
            )
        )
    )
    assert "Ranked 1v1" in text
    assert "**2** searching" in text
    assert "**1** in games of the last 20 min" in text
    assert "Median Elo **1100**" in text
    assert "1 without rating." in text


def test_queue_view_without_players():
    text = view_text(build_queue_view(summary()))
    assert "**0** searching" in text
    assert "Median" not in text and "```" not in text


def test_player_line_details():
    player = QueuePlayer(
        5,
        party_size=2,
        mode=QueueMode.RANKED_TEAM,
        searching_seconds=130,
        name="Bob",
        rating=1234,
    )
    (solo,) = queue_player_messages(summary([QueuePlayer(5, name="Bob")]), 2000)
    (team,) = queue_player_messages(summary([player], mode=QueueMode.ALL), 2000)
    assert solo.startswith("`----` [Bob](") and solo.endswith(" · <1 min")
    assert team.startswith("`1234` [Bob](")
    assert team.endswith(" · 2 min · party of 2 · Ranked Team")


def test_player_messages_are_sorted_and_split():
    players = [QueuePlayer(i, name=f"P{i}", rating=i) for i in range(1, 100)]
    messages = queue_player_messages(summary(players), 2000)
    assert len(messages) > 1
    assert all(len(m) <= 2000 for m in messages)
    lines = "\n".join(messages).splitlines()
    assert len(lines) == 99
    assert "P99" in lines[0] and "P1]" in lines[-1]


# --- The command --------------------------------------------------------------


@pytest.fixture
def queue_bot(bot, monkeypatch):
    async def get_summary(mode):
        return summary([QueuePlayer(1, name="Bob", rating=1000)], mode=mode)

    monkeypatch.setattr(bot.queue_monitor, "summary", get_summary)
    return bot


async def run(bot, interaction, **kwargs):
    await bot.tree.get_command("queue").callback(interaction, **kwargs)


async def test_queue_command(queue_bot):
    interaction = FakeInteraction(FakeChannel(1), "queue")
    await run(queue_bot, interaction)
    assert interaction.response.deferred
    (message,) = interaction.followup.messages
    assert "Ranked 1v1" in view_text(message.view)
    assert message.threads == []
    assert not interaction.original_deleted


async def test_queue_command_lists_players_in_a_thread(queue_bot):
    interaction = FakeInteraction(FakeChannel(1), "queue")
    await run(queue_bot, interaction, mode="quickplay_1v1", list_players=True)
    (thread,) = interaction.followup.messages[0].threads
    assert thread.name == "Searching: Quick Play 1v1"
    assert "Bob" in thread.sent[0]


async def test_queue_command_without_thread_permission(queue_bot):
    interaction = FakeInteraction(FakeChannel(1, forbid_threads=True), "queue")
    await run(queue_bot, interaction, list_players=True)
    assert "Could not create a thread" in interaction.followup.messages[1].content


async def test_queue_command_reports_a_failed_scan(bot, monkeypatch):
    async def fail(mode):
        raise rlink.RelicLinkNotLoggedInError("offline")

    monkeypatch.setattr(bot.queue_monitor, "summary", fail)
    interaction = FakeInteraction(FakeChannel(1), "queue")
    await run(bot, interaction)
    assert "Could not load the queue" in interaction.reply


def test_queue_view_is_valid_for_discord():
    players = [QueuePlayer(i, rating=100 * i) for i in range(30)]
    view = build_queue_view(summary(players, players, QueueMode.ALL))
    assert isinstance(view, discord.ui.LayoutView)
    assert len(view_text(view)) < 4000


# --- Mode buttons -------------------------------------------------------------


def buttons(mode):
    """Label -> (custom id, selected, disabled) of the post's buttons."""
    result = {}
    for item in build_queue_view(summary(mode=mode)).walk_children():
        if item.type == discord.ComponentType.button:
            button = item.item
            selected = button.style == discord.ButtonStyle.primary
            result[button.label] = (button.custom_id, selected, button.disabled)
    return result


@pytest.mark.parametrize("mode", list(QueueMode))
def test_button_ids_are_unique(mode):
    ids = [custom_id for custom_id, _, _ in buttons(mode).values()]
    assert len(ids) == len(set(ids)) == 6


def test_buttons_mark_the_mode_and_keep_the_size():
    result = buttons(QueueMode.RANKED_TEAM)
    assert [label for label, b in result.items() if b[1]] == ["Ranked", "Team"]
    assert result["Quick Play"][0] == "queue:type:quickplay_team"
    assert result["1v1"][0] == "queue:size:ranked_1v1"
    assert buttons(QueueMode.QUICKPLAY_SOLO)["Team"][0] == "queue:size:quickplay_team"


def test_sizes_are_disabled_for_all_modes():
    result = buttons(QueueMode.ALL)
    assert [label for label, b in result.items() if b[1]] == ["All"]
    assert [label for label, b in result.items() if b[2]] == ["1v1", "Team"]


async def press(bot, custom_id, sent_mode=QueueMode.RANKED_SOLO):
    """Presses a button like Discord does after a restart: the bot only gets
    the message with its components, no view it knows."""
    interaction = FakeInteraction(FakeChannel(1), "queue")
    components = build_queue_view(summary(mode=sent_mode)).to_components()
    interaction.message = SimpleNamespace(
        id=5,
        flags=SimpleNamespace(components_v2=True),
        components=[_component_factory(c) for c in components],
    )
    interaction.data = {"custom_id": custom_id, "component_type": 2}
    interaction.client = bot
    bot.add_dynamic_items(QueueModeButton)
    before = asyncio.all_tasks()
    bot._connection._view_store.dispatch_dynamic_items(2, custom_id, interaction)
    await asyncio.gather(*(asyncio.all_tasks() - before))
    return interaction


async def test_pressing_a_button_switches_the_post(queue_bot):
    interaction = await press(queue_bot, "queue:type:quickplay_1v1")
    assert interaction.response.deferred
    assert "### Quick Play 1v1" in view_text(interaction.original_views[0])
    assert interaction.replies == []


async def test_failed_switch_keeps_the_post(bot, monkeypatch):
    async def fail(mode):
        raise rlink.RelicLinkNotLoggedInError("offline")

    monkeypatch.setattr(bot.queue_monitor, "summary", fail)
    interaction = await press(bot, "queue:type:all")
    assert interaction.original_views == []
    assert "Could not load the queue" in interaction.reply
