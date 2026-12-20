"""Discord rendering of match posts (Components V2), no Discord state."""

import re
import time
from enum import StrEnum
from statistics import median

import discord
from discord import ui

from matchbot.queue import (
    Party,
    QueueMode,
    QueuePlayer,
    QueueSummary,
    SearchSummary,
)
from matchbot.rlink import (
    MATCH_TYPE_ID_TO_LOBBY_TYPE,
    LeaderboardStats,
    LobbyType,
    ObservableMatch,
    UserStats,
)
from matchbot.statdisplay import StatDisplay

DEFAULT_DISPLAY = StatDisplay()
REPLAY_REDIRECT_HANDLER_URL = "https://teasit.github.io/aoe2de-redirect"
AOE2INSIGHTS_URL = "https://www.aoe2insights.com"

# TODO: To be future-proof, might make sense to remove hardcoding and construct this mapping from
# 'https://aoe-api.worldsedgelink.com/community/leaderboard/getAvailableLeaderboards?title=age2'
GAME_MODE_ID_TO_NAME = {
    6: "Ranked 1v1",
    7: "Ranked 2v2",
    8: "Ranked 3v3",
    9: "Ranked 4v4",
    18: "Quick Play 1v1",
    19: "Quick Play 2v2",
    20: "Quick Play 3v3",
    21: "Quick Play 4v4",
    26: "Empire Wars 1v1",
    27: "Empire Wars 2v2",
    28: "Empire Wars 3v3",
    29: "Empire Wars 4v4",
    66: "Ranked 1v1 (Console)",
    67: "Ranked 2v2 (Console)",
    68: "Ranked 3v3 (Console)",
    69: "Ranked 4v4 (Console)",
    86: "Empire Wars 1v1 (Console)",
    87: "Empire Wars 2v2 (Console)",
    88: "Empire Wars 3v3 (Console)",
    89: "Empire Wars 4v4 (Console)",
}


class MatchState(StrEnum):
    MATCHED = "matched"
    LIVE = "live"
    DODGED = "dodged"
    FINISHED = "finished"


STATE_TO_COLOUR = {
    MatchState.MATCHED: discord.Colour.gold(),
    MatchState.LIVE: discord.Colour.green(),
    MatchState.DODGED: discord.Colour.red(),
    MatchState.FINISHED: discord.Colour.dark_grey(),
}


# Discord ignores backslash escapes inside link text, so markdown characters
# in player names are replaced with look-alikes instead.
NAME_LOOKALIKES = str.maketrans(
    {"*": "∗", "`": "ˋ", "~": "∼", "|": "∣", "[": "⁅", "]": "⁆", "\\": "∖"}
)


def escape_name(name: str | None) -> str:
    name = (name or "Unknown").translate(NAME_LOOKALIKES)
    # Underscores only format at word boundaries or when doubled (__underline__).
    if "__" in name or re.search(r"(^|\W)_|_($|\W)", name):
        name = name.replace("_", "ˍ")
    return name


def game_mode_name(match: ObservableMatch) -> str:
    if match.game_mode_id == 0:
        return "Custom Lobby"
    return GAME_MODE_ID_TO_NAME.get(match.game_mode_id, "Unknown")


def is_team_game(match: ObservableMatch) -> bool:
    return any(len(pids) > 1 for pids in match.teams.values())


def relevant_stats(
    match: ObservableMatch, player: UserStats
) -> LeaderboardStats | None:
    """Stats of the ladder that fits the match: Empire Wars for Empire Wars
    games, Random Map otherwise (Quick Play has no official rating)."""
    team_game = is_team_game(match)
    lobby_type = MATCH_TYPE_ID_TO_LOBBY_TYPE.get(match.game_mode_id)
    if lobby_type == LobbyType.EMPIRE_WARS:
        return player.ew_team if team_game else player.ew_solo
    if team_game:
        return player.team or player.solo
    return player.solo or player.team


def team_players(match: ObservableMatch) -> dict[int, list[UserStats]]:
    players_by_id = {player.profile_id: player for player in match.players}
    return {
        int(team_num): [players_by_id[pid] for pid in pids if pid in players_by_id]
        for team_num, pids in sorted(match.teams.items(), key=lambda t: int(t[0]))
    }


def team_rating(match: ObservableMatch, players: list[UserStats]) -> int | None:
    ratings = [
        stats.rating
        for stats in (relevant_stats(match, p) for p in players)
        if stats and stats.rating
    ]
    return round(sum(ratings) / len(ratings)) if ratings else None


def elo_gap(match: ObservableMatch) -> tuple[int, list[UserStats]] | None:
    """Gap in 1v1 RM rating between the highest rated players of the teams,
    plus the players of the team whose highest rated player is lowest."""
    teams = team_players(match)
    if len(teams) < 2:
        return None
    top_ratings = []
    for players in teams.values():
        solo_ratings = [p.solo.rating for p in players if p.solo and p.solo.rating]
        if not solo_ratings:
            return None
        top_ratings.append((max(solo_ratings), players))
    lowest_rating, weaker_team = min(top_ratings, key=lambda t: t[0])
    highest_rating = max(rating for rating, _ in top_ratings)
    return highest_rating - lowest_rating, weaker_team


def smurf_gaps(match: ObservableMatch) -> list[tuple[UserStats, int]]:
    """Players below their all-time highest 1v1 RM rating, with how far below,
    largest gap first."""
    gaps = [
        (p, p.solo.highest_rating - p.solo.rating)
        for p in match.players
        if p.solo and p.solo.rating and p.solo.highest_rating
    ]
    return sorted(
        ((p, gap) for p, gap in gaps if gap > 0), key=lambda t: t[1], reverse=True
    )


def status_line(
    match: ObservableMatch, state: MatchState, matched_timestamp: int, now: int
) -> str:
    if state == MatchState.DODGED:
        return f":x: **Cancelled**, a player dodged <t:{now}:R>"
    if state == MatchState.MATCHED:
        return f":hourglass_flowing_sand: **Matched** <t:{matched_timestamp}:R>, starting soon"
    start = match.start_timestamp or now
    if state == MatchState.FINISHED:
        finish = match.finish_timestamp or now
        minutes = max(0, finish - start) // 60
        return f":checkered_flag: **Finished** <t:{finish}:R> after {minutes} min"
    return f":green_circle: **Live** since <t:{start}:R>"


def stat_tags(
    match: ObservableMatch, player: UserStats, display: StatDisplay | None = None
) -> str:
    """The player's stat row, `R:0660 | T:1100 | E:0300 | Q:35%` by default."""
    return (display or DEFAULT_DISPLAY).row(player, is_team_game(match))


def match_summary(
    match: ObservableMatch,
    map_info: dict | None = None,
    display: StatDisplay | None = None,
) -> str:
    """Plain-text version of the match card, for logs."""
    map_name = map_info["mapName"] if map_info else match.map_name
    region = match.server_region_code or "unknown"
    lines = [f"{game_mode_name(match)} · {map_name} · {region}"]
    for team_num, players in team_players(match).items():
        rating = team_rating(match, players)
        average = f" (avg {rating})" if rating else ""
        lines.append(f"  Team {team_num + 1}{average}")
        for player in players:
            number = f"P{player.color} " if player.color else ""
            lines.append(
                f"    {stat_tags(match, player, display)}  {number}{player.name or 'Unknown'}"
                f" (Relic ID {player.profile_id})"
            )
    return "\n".join(lines)


def player_line(
    match: ObservableMatch,
    player: UserStats,
    state: MatchState,
    display: StatDisplay | None = None,
) -> str:
    """The linked player name, with the stat row (`R:0660 | T:1100 | E:0300 |
    Q:35%` by default) below it (names are too long to share a row on mobile).
    Once the game finished a crown or skull in front of the name marks winners
    and losers."""
    tags = stat_tags(match, player, display)
    name = escape_name(player.name)
    profile_url = f"{AOE2INSIGHTS_URL}/user/relic/{player.profile_id}/"
    result = ""
    if state == MatchState.FINISHED and player.won is not None:
        result = ":crown: " if player.won else ":skull: "
    number = f"`{player.color}` " if player.color else ""
    line = f"{result}{number}[{name}]({profile_url})"
    return f"{line}\n`{tags}`" if tags else line


def legend(match: ObservableMatch, display: StatDisplay | None = None) -> str:
    """Empty when hidden."""
    return (display or DEFAULT_DISPLAY).legend(is_team_game(match))


def match_buttons(match: ObservableMatch, state: MatchState) -> ui.ActionRow:
    return ui.ActionRow(
        ui.Button(
            style=discord.ButtonStyle.link,
            label="Spectate",
            emoji="👁️",
            url=f"{REPLAY_REDIRECT_HANDLER_URL}?match_id={match.match_id}",
            disabled=state == MatchState.DODGED,
        ),
        ui.Button(
            style=discord.ButtonStyle.link,
            label="Insights",
            emoji="📊",
            url=f"{AOE2INSIGHTS_URL}/match/{match.match_id}/",
        ),
    )


def build_match_view(
    match: ObservableMatch,
    state: MatchState,
    matched_timestamp: int | None = None,
    map_info: dict | None = None,
    now: int | None = None,
    display: StatDisplay | None = None,
) -> ui.LayoutView:
    """`map_info` is an aoe2companion map ({"mapName", "imageUrl"})."""
    now = now or int(time.time())
    matched_timestamp = matched_timestamp or now
    region = match.server_region_code or "unknown"
    map_name = map_info["mapName"] if map_info else match.map_name
    thumbnail_url = map_info.get("imageUrl") if map_info else None
    header = (
        f"### {game_mode_name(match)} · {map_name}\n-# :globe_with_meridians: {region}"
    )
    status = status_line(match, state, matched_timestamp, now)
    top = (
        ui.Section(header, status, accessory=ui.Thumbnail(thumbnail_url))
        if thumbnail_url
        else ui.TextDisplay(f"{header}\n{status}")
    )

    # Teams are separated by lines like the header, without team headers.
    items: list[ui.Item] = [top]
    for players in team_players(match).values():
        items.append(ui.Separator())
        items.append(
            ui.TextDisplay(
                "\n".join(player_line(match, p, state, display) for p in players)
            )
        )

    legend_text = legend(match, display)
    if legend_text:
        items.append(ui.TextDisplay(legend_text))
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(
            *items,
            match_buttons(match, state),
            accent_colour=STATE_TO_COLOUR[state],
        )
    )
    return view


def _sample_stats(index: int) -> UserStats:
    """Player `index` (0-7) of a sample match: a mix of fully rated players,
    new players, players without Quick Play games and ones without any stats."""
    top = LeaderboardStats(rating=2150, wins=640, losses=410, highest_rating=2210)
    mid = LeaderboardStats(rating=1050, wins=63, losses=57, highest_rating=1120)
    low = LeaderboardStats(rating=640, wins=7, losses=13, highest_rating=700)
    new = LeaderboardStats(wins=2, losses=0)
    qp = LeaderboardStats(wins=120, losses=80)
    qp_new = LeaderboardStats(wins=0, losses=4)
    player = UserStats(
        name=f"Sample Player {index + 1}",
        steam_id="",
        profile_id=index + 1,
        color=index + 1,
    )
    match index % 8:
        case 0:
            player.solo, player.team = top, top
            player.ew_solo, player.ew_team = mid, mid
            player.quickplay_solo, player.quickplay_team = qp, qp
        case 1:
            player.solo, player.team = mid, low
            player.quickplay_solo = qp
        case 2:
            player.solo, player.team, player.ew_solo = low, new, new
            player.quickplay_team = qp_new
        case 3:
            player.solo = new
        case 4:
            player.solo, player.team, player.ew_team = mid, mid, low
            player.quickplay_solo, player.quickplay_team = qp_new, qp
        case 5:
            player.team, player.ew_solo, player.ew_team = top, top, top
        case 6:
            player.solo, player.team = low, low
            player.quickplay_team = qp
        case _:
            pass  # No stats at all.
    return player


def sample_match(game_mode_id: int, state: MatchState, now: int | None = None):
    """An example match of the given game mode for trying out the stat
    template, with varied (and some missing) stats."""
    now = now or int(time.time())
    size_match = re.search(r"(\d)v\d", GAME_MODE_ID_TO_NAME.get(game_mode_id, ""))
    size = int(size_match.group(1)) if size_match else 1
    players = [_sample_stats(i) for i in range(2 * size)]
    teams = {
        "0": [p.profile_id for p in players[:size]],
        "1": [p.profile_id for p in players[size:]],
    }
    started = state in (MatchState.LIVE, MatchState.FINISHED)
    if state == MatchState.FINISHED:
        for player in players:
            player.won = player.profile_id <= size
    return ObservableMatch(
        match_id=0,
        map_name="Arabia",
        teams=teams,
        players=players,
        game_mode_id=game_mode_id,
        start_timestamp=now - 25 * 60 if started else 0,
        finish_timestamp=now if state == MatchState.FINISHED else 0,
        server_region_code="westeurope",
    )


QUEUE_MODE_TO_NAME = {
    QueueMode.RANKED_SOLO: "Ranked 1v1",
    QueueMode.RANKED_TEAM: "Ranked Team",
    QueueMode.EMPIRE_WARS_SOLO: "Empire Wars 1v1",
    QueueMode.EMPIRE_WARS_TEAM: "Empire Wars Team",
    QueueMode.QUICKPLAY_SOLO: "Quick Play 1v1",
    QueueMode.QUICKPLAY_TEAM: "Quick Play Team",
    QueueMode.ALL: "All modes",
}
# Match sizes a party of this many players can search in the team modes. In
# December 2026, 78 % of the parties of two and 84 % of those of three played
# their own size.
TEAM_SIZES = {
    1: "2v2, 3v3 or 4v4",
    2: "Probably 2v2, maybe 3v3 or 4v4",
    3: "Probably 3v3, maybe 4v4",
    4: "4v4",
}
SEARCH_LIST_MAX = 8
TEAM_MODES = (
    QueueMode.RANKED_TEAM,
    QueueMode.EMPIRE_WARS_TEAM,
    QueueMode.QUICKPLAY_TEAM,
)
# Buttons of `/queue`: type -> its 1v1 and team mode.
QUEUE_TYPES = {
    "Ranked": (QueueMode.RANKED_SOLO, QueueMode.RANKED_TEAM),
    "Empire Wars": (QueueMode.EMPIRE_WARS_SOLO, QueueMode.EMPIRE_WARS_TEAM),
    "Quick Play": (QueueMode.QUICKPLAY_SOLO, QueueMode.QUICKPLAY_TEAM),
}
ELO_BIN_WIDTH = 200
ELO_BIN_MIN = 600  # everything below is one bin
ELO_BIN_MAX = 2000  # and everything from here on
ELO_BAR_WIDTH = 12


def elo_histogram(
    searching: list[int], playing: list[int] | None = None, you: int | None = None
) -> str:
    """Text chart, one row per Elo range: a bar for all players, then the
    numbers of searching and (unless None) playing ones. The range of the
    rating `you` is marked. Empty without ratings."""

    def bin_of(rating: int) -> int:
        if rating < ELO_BIN_MIN:
            return ELO_BIN_MIN - ELO_BIN_WIDTH
        return min(rating // ELO_BIN_WIDTH * ELO_BIN_WIDTH, ELO_BIN_MAX)

    counts: dict[int, list[int]] = {}
    for index, ratings in enumerate((searching, playing or [])):
        for rating in ratings:
            counts.setdefault(bin_of(rating), [0, 0])[index] += 1
    if not counts:
        return ""
    largest = max(sum(c) for c in counts.values())
    lines = []
    if playing is not None:
        lines.append(f"{'Elo':<5} {'':<{ELO_BAR_WIDTH}} {'Search':>6} {'Play':>4}")
    for start in range(min(counts), max(counts) + 1, ELO_BIN_WIDTH):
        in_search, in_game = counts.get(start, (0, 0))
        total = in_search + in_game
        label = f"<{ELO_BIN_MIN}" if start < ELO_BIN_MIN else f"{start}+"
        # Never an empty bar for a range that has players.
        bar = "█" * max(round(total / largest * ELO_BAR_WIDTH), min(total, 1))
        if playing is None:
            marker = " ◀ you" if you and bin_of(you) == start else ""
            lines.append(f"{label:<5} {bar:<{ELO_BAR_WIDTH}} {in_search:>3}{marker}")
        else:
            lines.append(
                f"{label:<5} {bar:<{ELO_BAR_WIDTH}} {in_search:>6} {in_game:>4}"
            )
    return "\n".join(lines)


class QueueModeButton(
    ui.DynamicItem[ui.Button],
    template=r"queue:(?P<row>type|size):(?P<mode>[a-z0-9_]+)",
):
    """Switches a `/queue` post to another mode. The mode is in the custom id,
    so the buttons of old posts still work after a restart."""

    def __init__(
        self,
        row: str,
        mode: QueueMode,
        label: str = "",
        selected: bool = False,
        disabled: bool = False,
    ):
        # Both rows can lead to the same mode, but ids must be unique.
        super().__init__(
            ui.Button(
                label=label or QUEUE_MODE_TO_NAME[mode],
                style=discord.ButtonStyle.primary
                if selected
                else discord.ButtonStyle.secondary,
                custom_id=f"queue:{row}:{mode.value}",
                disabled=disabled,
            )
        )
        self.mode = mode

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["row"], QueueMode(match["mode"]))

    async def callback(self, interaction: discord.Interaction):
        await interaction.client.switch_queue_mode(interaction, self.mode)


def queue_buttons(mode: QueueMode) -> list[ui.ActionRow]:
    """One row for the type and one for the size. Changing the type keeps the
    size; pressing the selected button refreshes the post."""
    team = mode in TEAM_MODES
    types = [
        QueueModeButton("type", modes[team], label, selected=mode in modes)
        for label, modes in QUEUE_TYPES.items()
    ]
    types.append(
        QueueModeButton("type", QueueMode.ALL, "All", selected=mode == QueueMode.ALL)
    )
    solo_mode, team_mode = next(
        (modes for modes in QUEUE_TYPES.values() if mode in modes),
        QUEUE_TYPES["Ranked"],
    )
    disabled = mode == QueueMode.ALL
    sizes = [
        QueueModeButton("size", solo_mode, "1v1", mode == solo_mode, disabled),
        QueueModeButton("size", team_mode, "Team", mode == team_mode, disabled),
    ]
    return [ui.ActionRow(*types), ui.ActionRow(*sizes)]


def build_queue_view(summary: QueueSummary) -> ui.LayoutView:
    """The `/queue` card: numbers and Elo distribution."""
    searching = [p.rating for p in summary.searching if p.rating]
    playing = [p.rating for p in summary.playing if p.rating]
    window = max(1, round(summary.window_seconds / 60))
    lines = [
        f"### {QUEUE_MODE_TO_NAME[summary.mode]} · who is online",
        f":mag: **{len(summary.searching)}** searching · "
        f":crossed_swords: **{len(summary.playing)}** in games of the last {window} min",
    ]
    ratings = sorted(searching + playing)
    if ratings:
        lines.append(f"Median Elo **{round(median(ratings))}**")
        lines.append(f"```\n{elo_histogram(searching, playing)}\n```")
    notes = []
    if summary.mode == QueueMode.ALL:
        notes.append("Elo is the Ranked 1v1 rating.")
    unrated = len(summary.searching) + len(summary.playing) - len(ratings)
    if unrated:
        notes.append(f"{unrated} without rating.")
    if summary.mode != QueueMode.ALL:
        notes.append(
            "The game does not reveal the searched mode, it is guessed from "
            "the last game."
        )
    lines.append(f"-# <t:{summary.taken_at}:R> · {' '.join(notes)}".rstrip(" ·"))
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(
            ui.TextDisplay("\n".join(lines)),
            *queue_buttons(summary.mode),
            accent_colour=discord.Colour.blurple(),
        )
    )
    return view


def queue_player_line(player: QueuePlayer, show_mode: bool) -> str:
    rating = str(player.rating) if player.rating else "----"
    minutes = player.searching_seconds // 60
    details = [f"{minutes} min" if minutes else "<1 min"]
    if player.party_size > 1:
        details.append(f"party of {player.party_size}")
    if show_mode and player.mode:
        details.append(QUEUE_MODE_TO_NAME[player.mode])
    return f"`{rating:>4}` {queue_player_link(player)} · {' · '.join(details)}"


def queue_player_messages(summary: QueueSummary, max_length: int) -> list[str]:
    """All searching players, highest rated first, split into messages."""
    players = sorted(summary.searching, key=lambda p: (-(p.rating or 0), p.name or ""))
    messages: list[str] = []
    for player in players:
        line = queue_player_line(player, show_mode=summary.mode == QueueMode.ALL)
        if messages and len(messages[-1]) + 1 + len(line) <= max_length:
            messages[-1] += f"\n{line}"
        else:
            messages.append(line)
    return messages


def queue_player_link(player: QueuePlayer) -> str:
    url = f"{AOE2INSIGHTS_URL}/user/relic/{player.profile_id}/"
    return f"[{escape_name(player.name)}]({url})"


def party_line(party: Party, own_rating: int) -> str:
    """`1121` A, B, C · +3 · 1 min"""
    gap = party.rating - own_rating
    sign = "+" if gap > 0 else "−" if gap < 0 else "±"
    names = ", ".join(queue_player_link(p) for p in party.players)
    minutes = party.searching_seconds // 60
    waiting = f"{minutes} min" if minutes else "<1 min"
    return f"`{party.rating:>4}` {names} · **{sign}{abs(gap)}** · {waiting}"


def build_search_view(summary: SearchSummary, since: int) -> ui.LayoutView:
    """The searching stage of a match post: the party and whom it will
    probably meet. `since` is when the search started."""
    party = summary.party
    size = len(party.players)
    team_mode = party.mode in TEAM_MODES
    title = f"### {QUEUE_MODE_TO_NAME[party.mode]}"
    if size > 1:
        title += f" · party of {size}"
    note = TEAM_SIZES.get(size, "") if team_mode else "Guessed from the last game"
    top = f"{title}\n-# {note}\n:mag: **Searching** since <t:{since}:R>"

    own_lines = [
        f"`{p.rating or '----':>4}` {queue_player_link(p)}" for p in party.players
    ]
    if size > 1 and party.rating:
        own_lines.append(f"-# Average Elo {party.rating}")
    items: list[ui.Item] = [
        ui.TextDisplay(top),
        ui.Separator(),
        ui.TextDisplay("\n".join(own_lines)),
        ui.Separator(),
    ]

    lines = []
    left = SEARCH_LIST_MAX
    # Single parties are only a part of a team, so they are not called likely.
    names = (
        ("Closest in Elo", "Within the usual range")
        if team_mode
        else ("Very likely opponents", "Likely opponents")
    )
    for name, parties in zip(names, (summary.very_likely, summary.likely), strict=True):
        if parties and left > 0:
            lines.append(f"**{name}**")
            lines += [party_line(p, party.rating) for p in parties[:left]]
            left -= len(parties)
    if left < 0:
        lines.append(f"-# {-left} more in range")
    if not party.rating:
        lines.append("No rating yet, so likely opponents are unknown.")
    elif not lines:
        lines.append("Nobody with a similar Elo is searching right now.")
    items.append(ui.TextDisplay("\n".join(lines)))

    chart = elo_histogram(summary.ratings, you=party.rating)
    footer = f"-# {summary.searching_count} players searching this mode"
    items.append(ui.TextDisplay(f"```\n{chart}\n```\n{footer}" if chart else footer))
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(*items, accent_colour=discord.Colour.blurple()))
    return view


def search_log_line(summary: SearchSummary) -> str:
    names = ", ".join(p.name or "Unknown" for p in summary.party.players)
    return (
        f"{QUEUE_MODE_TO_NAME[summary.party.mode]}, {names}, "
        f"{len(summary.very_likely) + len(summary.likely)} likely opponents"
    )
