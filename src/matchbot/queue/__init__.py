"""Who is searching for or playing matchmade games right now, for `/queue`
and for the searching stage of match posts.

Entering the queue creates a session lobby (`Lobby.is_queue`) that stays open
until the game is over. A session is *searching* while its players are in no
newer matchmade lobby, and *playing* afterwards. Sessions do not say which
game mode was picked, only whether it is Quick Play (option 88); the rest is
guessed from the party size and the ladder the players last played on.
"""

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from http import HTTPStatus

import aiohttp

from matchbot.aoe2companion import (
    QUICKPLAY_SOLO_LEADERBOARD_ID,
    QUICKPLAY_TEAM_LEADERBOARD_ID,
    Aoe2CompanionClient,
)
from matchbot.rlink import (
    API_URL,
    APP_TITLE,
    MATCH_TYPE_ID_TO_LOBBY_TYPE,
    REQUEST_TIMEOUT,
    Lobby,
    LobbyType,
    RelicLinkAPIError,
    RelicLinkClient,
)

# Match ids looked at, about 20 minutes (3-5 ids are assigned per second).
SCAN_IDS_BEHIND = 5000
SCAN_IDS_AHEAD = 200
# Used until enough games were seen to measure it.
TYPICAL_IDS_PER_SECOND = 4
MIN_RATE_SPAN_SECONDS = 60
SNAPSHOT_CACHE_SECONDS = 60
STATS_CACHE_SECONDS = 15 * 60
# getPersonalStat answers 400 Bad Request for 400 profile ids.
PERSONAL_STAT_MAX_IDS = 200
PERSONAL_STAT_CONCURRENCY = 4
# Spectator delay of a session before its game was launched (480 afterwards).
SPECTATOR_DELAY_NOT_STARTED = 180


class QueueMode(StrEnum):
    RANKED_SOLO = "ranked_1v1"
    RANKED_TEAM = "ranked_team"
    EMPIRE_WARS_SOLO = "empire_wars_1v1"
    EMPIRE_WARS_TEAM = "empire_wars_team"
    QUICKPLAY_SOLO = "quickplay_1v1"
    QUICKPLAY_TEAM = "quickplay_team"
    ALL = "all"


# Relic Link leaderboard ids. The Quick Play ladders are on aoe2companion.
MODE_TO_LEADERBOARD = {
    QueueMode.RANKED_SOLO: 3,
    QueueMode.RANKED_TEAM: 4,
    QueueMode.EMPIRE_WARS_SOLO: 13,
    QueueMode.EMPIRE_WARS_TEAM: 14,
}
LEADERBOARD_TO_MODE = {v: k for k, v in MODE_TO_LEADERBOARD.items()}
QUICKPLAY_MODE_TO_LEADERBOARD = {
    QueueMode.QUICKPLAY_SOLO: QUICKPLAY_SOLO_LEADERBOARD_ID,
    QueueMode.QUICKPLAY_TEAM: QUICKPLAY_TEAM_LEADERBOARD_ID,
}
TEAM_MODE = {
    QueueMode.RANKED_SOLO: QueueMode.RANKED_TEAM,
    QueueMode.EMPIRE_WARS_SOLO: QueueMode.EMPIRE_WARS_TEAM,
    QueueMode.QUICKPLAY_SOLO: QueueMode.QUICKPLAY_TEAM,
}
MODE_TO_LOBBY_TYPE = {
    QueueMode.RANKED_SOLO: LobbyType.RANKED,
    QueueMode.RANKED_TEAM: LobbyType.RANKED,
    QueueMode.EMPIRE_WARS_SOLO: LobbyType.EMPIRE_WARS,
    QueueMode.EMPIRE_WARS_TEAM: LobbyType.EMPIRE_WARS,
    QueueMode.QUICKPLAY_SOLO: LobbyType.QUICKPLAY,
    QueueMode.QUICKPLAY_TEAM: LobbyType.QUICKPLAY,
}
# Elo gaps between the two teams of a match (their average ratings) that half
# and about 90 % of the matches stay within. Measured on 200 to 950 matches
# per match size in December 2026; Empire Wars is assumed to be like Ranked.
OPPONENT_GAPS = {
    QueueMode.RANKED_SOLO: (25, 55),
    QueueMode.RANKED_TEAM: (30, 85),
    QueueMode.EMPIRE_WARS_SOLO: (25, 55),
    QueueMode.EMPIRE_WARS_TEAM: (30, 85),
    QueueMode.QUICKPLAY_SOLO: (40, 115),
    QueueMode.QUICKPLAY_TEAM: (45, 150),
}
SOLO_MATCH_TYPE_IDS = {6, 66, 26, 86, 18}


def mode_of_match_type(match_type_id: int) -> QueueMode | None:
    """None for queues without an own mode (Deathmatch, events)."""
    solo = match_type_id in SOLO_MATCH_TYPE_IDS
    match MATCH_TYPE_ID_TO_LOBBY_TYPE.get(match_type_id):
        case LobbyType.RANKED:
            return QueueMode.RANKED_SOLO if solo else QueueMode.RANKED_TEAM
        case LobbyType.EMPIRE_WARS:
            return QueueMode.EMPIRE_WARS_SOLO if solo else QueueMode.EMPIRE_WARS_TEAM
        case LobbyType.QUICKPLAY:
            return QueueMode.QUICKPLAY_SOLO if solo else QueueMode.QUICKPLAY_TEAM
    return None


@dataclass
class LadderStats:
    """A player's name and, by mode, rating and last match date."""

    name: str | None = None
    ratings: dict[QueueMode, int] = field(default_factory=dict)
    last_match: dict[QueueMode, int] = field(default_factory=dict)


@dataclass
class QueuePlayer:
    profile_id: int
    party_size: int = 1
    # The mode of the game, None while searching (see `guess_mode`).
    mode: QueueMode | None = None
    quickplay: bool = False
    session_id: int = 0
    searching_seconds: int = 0
    name: str | None = None
    rating: int | None = None


@dataclass
class QueueSummary:
    mode: QueueMode
    searching: list[QueuePlayer]
    playing: list[QueuePlayer]
    taken_at: int
    # How far back games and searches were looked at.
    window_seconds: int


@dataclass
class _Snapshot:
    searching: list[QueuePlayer]
    playing: list[QueuePlayer]
    taken_at: float
    window_seconds: int


def ids_per_second(lobbies: Iterable[Lobby]) -> float:
    """How fast match ids are assigned, from the start times of the oldest
    and newest started matchmade games."""
    started = sorted(
        (lobby.match_id, lobby.start_timestamp)
        for lobby in lobbies
        if lobby.is_automatch and lobby.start_timestamp
    )
    if len(started) < 2:
        return TYPICAL_IDS_PER_SECOND
    (first_id, first_start), (last_id, last_start) = started[0], started[-1]
    if last_start - first_start < MIN_RATE_SPAN_SECONDS:
        return TYPICAL_IDS_PER_SECOND
    return (last_id - first_id) / (last_start - first_start)


def split_players(
    lobbies: list[Lobby],
) -> tuple[list[QueuePlayer], list[QueuePlayer]]:
    """Searching and playing players of the given lobbies."""
    newest_id = max((lobby.match_id for lobby in lobbies), default=0)
    rate = ids_per_second(lobbies)
    # Newest matchmade lobby and session per player. Lobbies of a player's
    # earlier game can still be open while they search for the next one.
    matches: dict[int, Lobby] = {}
    sessions: dict[int, Lobby] = {}
    for lobby in sorted(lobbies, key=lambda lobby: lobby.match_id):
        # Custom lobbies have game mode 0.
        if not lobby.is_queue and lobby.game_mode_id == 0:
            continue
        for profile_id in lobby.profile_ids:
            (sessions if lobby.is_queue else matches)[profile_id] = lobby

    searching, playing = [], []
    for profile_id, session in sessions.items():
        player = QueuePlayer(
            profile_id,
            party_size=len(session.profile_ids),
            quickplay=session.quickplay_session,
            session_id=session.match_id,
        )
        match = matches.get(profile_id)
        if match is not None and match.match_id > session.match_id:
            player.mode = mode_of_match_type(match.game_mode_id)
            playing.append(player)
        elif session.spectator_delay == SPECTATOR_DELAY_NOT_STARTED:
            player.searching_seconds = round((newest_id - session.match_id) / rate)
            searching.append(player)
    return searching, playing


def guess_mode(player: QueuePlayer, stats: LadderStats | None) -> QueueMode:
    """The mode a searching player most likely picked: the ladder they last
    played on. Parties can't search 1v1."""
    last_match = {
        mode: timestamp
        for mode, timestamp in (stats.last_match if stats else {}).items()
        if (mode in QUICKPLAY_MODE_TO_LEADERBOARD) == player.quickplay
    }
    if last_match:
        mode = max(last_match, key=lambda m: last_match[m])
    else:
        mode = QueueMode.QUICKPLAY_SOLO if player.quickplay else QueueMode.RANKED_SOLO
    return TEAM_MODE.get(mode, mode) if player.party_size > 1 else mode


def parse_personal_stats(data: dict) -> dict[int, LadderStats]:
    """Response of getPersonalStat by profile id."""
    result: dict[int, LadderStats] = {}
    stat_groups: dict[int, LadderStats] = {}
    for group in data.get("statGroups") or []:
        # Groups with several members are fixed teams, without own ladder.
        if len(group["members"]) != 1:
            continue
        member = group["members"][0]
        stats = LadderStats(name=member.get("alias"))
        stat_groups[group["id"]] = result[member["profile_id"]] = stats
    for row in data.get("leaderboardStats") or []:
        stats = stat_groups.get(row["statgroup_id"])
        mode = LEADERBOARD_TO_MODE.get(row["leaderboard_id"])
        if stats is None or mode is None:
            continue
        if row.get("rating", -1) > 0:
            stats.ratings[mode] = row["rating"]
        if row.get("lastmatchdate", -1) > 0:
            stats.last_match[mode] = row["lastmatchdate"]
    return result


async def fetch_ladder_stats(profile_ids: list[int]) -> dict[int, LadderStats]:
    """Names and ratings from the public API, which needs no session."""
    url = f"{API_URL}/community/leaderboard/getPersonalStat"
    semaphore = asyncio.Semaphore(PERSONAL_STAT_CONCURRENCY)

    async def fetch(session: aiohttp.ClientSession, chunk: list[int]) -> dict:
        params = {
            "title": APP_TITLE,
            "profile_ids": json.dumps(chunk, separators=(",", ":")),
        }
        async with semaphore, session.get(url, params=params) as response:
            if response.status != HTTPStatus.OK:
                raise RelicLinkAPIError(await response.text(), response.status)
            return parse_personal_stats(await response.json())

    result: dict[int, LadderStats] = {}
    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
        for part in await asyncio.gather(
            *(
                fetch(session, profile_ids[i : i + PERSONAL_STAT_MAX_IDS])
                for i in range(0, len(profile_ids), PERSONAL_STAT_MAX_IDS)
            )
        ):
            result |= part
    return result


class LadderStatsCache:
    """Ladder stats of players, looked up at most every 15 minutes."""

    def __init__(self, aoe2companion: Aoe2CompanionClient):
        self._aoe2companion = aoe2companion
        self._lock = asyncio.Lock()
        # profile id -> (time, stats); Quick Play ladders are loaded only for
        # players who need them, so they have their own cache.
        self._ranked: dict[int, tuple[float, LadderStats]] = {}
        self._quickplay: dict[int, tuple[float, LadderStats]] = {}

    @staticmethod
    def _missing(cache: dict, profile_ids: Iterable[int]) -> list[int]:
        now = time.time()
        for profile_id, (loaded, _) in list(cache.items()):
            if now - loaded > STATS_CACHE_SECONDS:
                del cache[profile_id]
        return sorted(set(profile_ids) - cache.keys())

    async def get(self, players: Iterable[QueuePlayer]) -> dict[int, LadderStats]:
        players = list(players)
        profile_ids = {p.profile_id for p in players}
        quickplay_ids = {
            p.profile_id
            for p in players
            if p.quickplay or p.mode in QUICKPLAY_MODE_TO_LEADERBOARD
        }
        async with self._lock:
            if missing := self._missing(self._ranked, profile_ids):
                loaded = await fetch_ladder_stats(missing)
                now = time.time()
                for profile_id in missing:
                    stats = loaded.get(profile_id) or LadderStats()
                    self._ranked[profile_id] = (now, stats)
            if missing := self._missing(self._quickplay, quickplay_ids):
                loaded = {profile_id: LadderStats() for profile_id in missing}
                for mode, leaderboard_id in QUICKPLAY_MODE_TO_LEADERBOARD.items():
                    ladder = await self._aoe2companion.get_ladder(
                        leaderboard_id, missing
                    )
                    for profile_id, (rating, last_match) in ladder.items():
                        loaded[profile_id].ratings[mode] = rating
                        loaded[profile_id].last_match[mode] = last_match
                now = time.time()
                for profile_id, stats in loaded.items():
                    self._quickplay[profile_id] = (now, stats)

            result = {}
            for profile_id in profile_ids:
                ranked = self._ranked[profile_id][1]
                quickplay = self._quickplay.get(profile_id, (0, LadderStats()))[1]
                result[profile_id] = LadderStats(
                    name=ranked.name,
                    ratings=ranked.ratings | quickplay.ratings,
                    last_match=ranked.last_match | quickplay.last_match,
                )
            return result


class QueueMonitor:
    """Takes snapshots on demand; repeated requests share one for a minute."""

    def __init__(
        self,
        client: RelicLinkClient,
        stats: LadderStatsCache,
        logger: logging.Logger | None = None,
    ):
        self._client = client
        self._stats = stats
        self._logger = logger or logging.getLogger()
        self._lock = asyncio.Lock()
        self._snapshot: _Snapshot | None = None

    async def summary(self, mode: QueueMode) -> QueueSummary:
        async with self._lock:
            snapshot = self._snapshot
            if (
                snapshot is None
                or time.time() - snapshot.taken_at > SNAPSHOT_CACHE_SECONDS
            ):
                snapshot = await self._take_snapshot()
                self._snapshot = snapshot
        playing = [p for p in snapshot.playing if mode in (QueueMode.ALL, p.mode)]
        # The modes of searching players depend on their stats.
        stats = await self._stats.get(snapshot.searching + playing)
        # All modes together are shown with the Ranked 1v1 rating.
        rating_mode = QueueMode.RANKED_SOLO if mode == QueueMode.ALL else mode

        def with_stats(player: QueuePlayer) -> QueuePlayer:
            player_stats = stats[player.profile_id]
            return replace(
                player,
                mode=player.mode or guess_mode(player, player_stats),
                name=player_stats.name,
                rating=player_stats.ratings.get(rating_mode),
            )

        searching = [with_stats(p) for p in snapshot.searching]
        return QueueSummary(
            mode=mode,
            searching=[p for p in searching if mode in (QueueMode.ALL, p.mode)],
            # Games of queues without an own mode keep None.
            playing=[
                with_stats(p) if p.mode else replace(p, name=stats[p.profile_id].name)
                for p in playing
            ],
            taken_at=int(snapshot.taken_at),
            window_seconds=snapshot.window_seconds,
        )

    async def _take_snapshot(self) -> _Snapshot:
        start = time.monotonic()
        newest_id = await self._client.get_newest_lobby_id()
        if newest_id is None:
            raise RelicLinkAPIError("The newest lobby id is unknown")
        lobbies = await self._client.get_lobbies_by_match_ids(
            list(range(newest_id - SCAN_IDS_BEHIND, newest_id + SCAN_IDS_AHEAD))
        )
        searching, playing = split_players(lobbies)
        rate = ids_per_second(lobbies)
        self._logger.info(
            f"Queue scan took {time.monotonic() - start:.1f} s: {len(lobbies)} "
            f"lobbies, {len(searching)} searching, {len(playing)} playing."
        )
        return _Snapshot(
            searching=searching,
            playing=playing,
            taken_at=time.time(),
            window_seconds=round(SCAN_IDS_BEHIND / rate),
        )


# --- Searching stage of match posts -------------------------------------------


@dataclass
class Party:
    """Players who search together; most parties are a single player."""

    players: list[QueuePlayer]
    mode: QueueMode

    @property
    def rating(self) -> int | None:
        """Average of the known ratings."""
        ratings = [p.rating for p in self.players if p.rating]
        return round(sum(ratings) / len(ratings)) if ratings else None

    @property
    def searching_seconds(self) -> int:
        return self.players[0].searching_seconds


@dataclass
class SearchSummary:
    """A searching party and whom it will probably meet."""

    party: Party
    # Within the Elo gaps of OPPONENT_GAPS, closest first.
    very_likely: list[Party]
    likely: list[Party]
    # Ratings of everyone searching this mode, the own party included.
    ratings: list[int]
    searching_count: int


def build_parties(
    players: Iterable[QueuePlayer], stats: dict[int, LadderStats]
) -> dict[int, Party]:
    """Parties by session id, with names and the ratings of their mode."""
    sessions: dict[int, list[QueuePlayer]] = {}
    for player in players:
        sessions.setdefault(player.session_id, []).append(player)
    parties = {}
    for session_id, members in sessions.items():
        guesses = Counter(guess_mode(p, stats.get(p.profile_id)) for p in members)
        mode = guesses.most_common(1)[0][0]
        party_players = []
        for player in members:
            player_stats = stats.get(player.profile_id) or LadderStats()
            party_players.append(
                replace(
                    player,
                    mode=mode,
                    name=player_stats.name,
                    rating=player_stats.ratings.get(mode),
                )
            )
        parties[session_id] = Party(party_players, mode)
    return parties


def summarize_search(own: Party, parties: Iterable[Party]) -> SearchSummary:
    same_mode = [p for p in parties if p.mode == own.mode]
    very_likely, likely = [], []
    own_ids = {p.profile_id for p in own.players}
    if own.rating:
        close_gap, usual_gap = OPPONENT_GAPS[own.mode]
        rated = [p for p in same_mode if p.rating]
        for party in sorted(rated, key=lambda p: abs(p.rating - own.rating)):
            if own_ids & {p.profile_id for p in party.players}:
                continue
            # Parties of two or more mostly search their own size (about 80 %),
            # where a larger party can't be the opponent.
            if len(own.players) > 1 and len(party.players) > len(own.players):
                continue
            gap = abs(party.rating - own.rating)
            if gap <= close_gap:
                very_likely.append(party)
            elif gap <= usual_gap:
                likely.append(party)
    players = [p for party in same_mode for p in party.players]
    return SearchSummary(
        party=own,
        very_likely=very_likely,
        likely=likely,
        ratings=[p.rating for p in players if p.rating],
        searching_count=len(players),
    )


class QueueTracker:
    """Follows the queue with the lobbies the bot scans anyway.

    `observe` costs no requests. Sessions older than the scan window are only
    looked up again (`recheck`) while someone needs the list.
    """

    RECHECK_SECONDS = 8
    # After a gap in the scans, players who started to search are missing.
    MAX_GAP_SECONDS = 120

    def __init__(self, client: RelicLinkClient, stats: LadderStatsCache):
        self._client = client
        self._stats = stats
        self._lobbies: dict[int, Lobby] = {}
        # Still returned by the API for a while, with the remaining players.
        self._dodged_match_ids: set[int] = set()
        self._last_observed = float("-inf")
        self._last_recheck = float("-inf")
        self._recheck_lock = asyncio.Lock()

    def observe(self, lobbies: Iterable[Lobby]) -> bool:
        """Returns whether a `backfill` is needed."""
        now = time.monotonic()
        gap = now - self._last_observed > self.MAX_GAP_SECONDS
        self._add(lobbies)
        if self._lobbies:
            self._last_observed = now
        oldest = max(self._lobbies, default=0) - SCAN_IDS_BEHIND
        self._lobbies = {i: lo for i, lo in self._lobbies.items() if i >= oldest}
        return gap and bool(self._lobbies)

    def _add(self, lobbies: Iterable[Lobby]):
        for lobby in lobbies:
            # Custom lobbies have game mode 0.
            if (
                lobby.is_queue or lobby.game_mode_id != 0
            ) and lobby.match_id not in self._dodged_match_ids:
                self._lobbies[lobby.match_id] = lobby

    async def backfill(self):
        """Loads everyone who entered the queue before the first scan."""
        newest_id = max(self._lobbies, default=0)
        if newest_id:
            self._add(
                await self._client.get_lobbies_by_match_ids(
                    list(range(newest_id - SCAN_IDS_BEHIND, newest_id))
                )
            )

    def forget(self, match_id: int):
        """Drops a lobby that was closed."""
        self._lobbies.pop(match_id, None)

    def match_dodged(self, match_id: int):
        """The players of this match may be searching again."""
        self.forget(match_id)
        self._dodged_match_ids.add(match_id)

    def since(self, session: Lobby) -> int:
        """When this search started, estimated from the id of the session."""
        rate = ids_per_second(self._lobbies.values())
        newest_id = max(self._lobbies, default=session.match_id)
        return int(time.time() - (newest_id - session.match_id) / rate)

    def match_of(self, session: Lobby) -> Lobby | None:
        """The matchmade game this session led to."""
        players = set(session.profile_ids)
        matches = [
            lobby
            for match_id, lobby in self._lobbies.items()
            if match_id > session.match_id
            and not lobby.is_queue
            and players & set(lobby.profile_ids)
        ]
        return min(matches, key=lambda lobby: lobby.match_id, default=None)

    def searching_sessions(self, profile_ids: Iterable[int]) -> list[Lobby]:
        """Sessions in which any of these players are searching."""
        profile_ids = set(profile_ids)
        searching, _ = split_players(list(self._lobbies.values()))
        session_ids = {p.session_id for p in searching if p.profile_id in profile_ids}
        return [self._lobbies[session_id] for session_id in sorted(session_ids)]

    async def recheck(self):
        """Drops sessions that were closed since they were last seen."""
        async with self._recheck_lock:
            if time.monotonic() - self._last_recheck < self.RECHECK_SECONDS:
                return
            searching, _ = split_players(list(self._lobbies.values()))
            session_ids = sorted({p.session_id for p in searching})
            found = await self._client.get_lobbies_by_match_ids(session_ids)
            for session_id in session_ids:
                self.forget(session_id)
            self._add(found)
            self._last_recheck = time.monotonic()

    async def search_summary(self, session: Lobby) -> SearchSummary:
        await self.recheck()
        players, _ = split_players(list(self._lobbies.values()))
        players = [p for p in players if p.session_id != session.match_id]
        # The own party, also if the queue changed in the meantime.
        own = [
            QueuePlayer(
                profile_id,
                party_size=len(session.profile_ids),
                quickplay=session.quickplay_session,
                session_id=session.match_id,
            )
            for profile_id in session.profile_ids
        ]
        stats = await self._stats.get(own + players)
        parties = build_parties(own + players, stats)
        return summarize_search(parties[session.match_id], parties.values())
