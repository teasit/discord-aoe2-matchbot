"""The stat row below each player's name: a user-supplied Liquid template
(MATCHBOT_STAT_TEMPLATE) rendered with the player's ratings and win rates,
and the legend explaining it (MATCHBOT_STAT_LEGEND)."""

import logging

from liquid import Environment, StrictUndefined

from matchbot.rlink import LeaderboardStats, UserStats, combine_stats

TEMPLATE_ENV_VAR = "MATCHBOT_STAT_TEMPLATE"
LEGEND_ENV_VAR = "MATCHBOT_STAT_LEGEND"

# A missing rating shows `----`; padding to four characters keeps both aligned.
_RATING = "default: '----' | prepend: '0000' | slice: -4, 4"
# Win rates are capped at 99% to stay two digits wide.
_WIN_RATE = (
    "{% if WR_QP_ALL %}"
    "{{ WR_QP_ALL | at_most: 99 | prepend: '00' | slice: -2, 2 }}%"
    "{% else %}--%{% endif %}"
)
DEFAULT_TEMPLATE = (
    f"R:{{{{ ELO_RM_SOLO | {_RATING} }}}} | "
    f"T:{{{{ ELO_RM_TEAM | {_RATING} }}}} | "
    f"E:{{% if IS_TEAM_GAME %}}{{{{ ELO_EW_TEAM | {_RATING} }}}}"
    f"{{% else %}}{{{{ ELO_EW_SOLO | {_RATING} }}}}{{% endif %}} | "
    f"Q:{_WIN_RATE}"
)

# Name -> description of every template variable, in the order of the README.
VARIABLES = {
    "ELO_RM_SOLO": "Ranked 1v1 rating",
    "ELO_RM_TEAM": "Ranked team rating",
    "ELO_EW_SOLO": "Empire Wars 1v1 rating",
    "ELO_EW_TEAM": "Empire Wars team rating",
    "WR_QP_SOLO": "Quick Play 1v1 win rate",
    "WR_QP_TEAM": "Quick Play team win rate",
    "WR_QP_ALL": "Quick Play win rate over 1v1 and team games",
    "WR_RM_SOLO": "Ranked 1v1 win rate",
    "WR_RM_TEAM": "Ranked team win rate",
    "WR_RM_ALL": "Ranked win rate over 1v1 and team games",
    "WR_EW_SOLO": "Empire Wars 1v1 win rate",
    "WR_EW_TEAM": "Empire Wars team win rate",
    "WR_EW_ALL": "Empire Wars win rate over 1v1 and team games",
    "GAMES_QP_SOLO": "Quick Play 1v1 games played",
    "GAMES_QP_TEAM": "Quick Play team games played",
    "GAMES_QP": "Quick Play games played, 1v1 and team",
    "GAMES_RM_SOLO": "Ranked 1v1 games played",
    "GAMES_RM_TEAM": "Ranked team games played",
    "GAMES_RM": "Ranked games played, 1v1 and team",
    "GAMES_EW_SOLO": "Empire Wars 1v1 games played",
    "GAMES_EW_TEAM": "Empire Wars team games played",
    "GAMES_EW": "Empire Wars games played, 1v1 and team",
    "GAMES_ALL": "Games played in all of the above",
    "IS_TEAM_GAME": "true when the match is a team game, false for 1v1",
}


def _rating(stats: LeaderboardStats | None) -> int | None:
    return stats.rating if stats and stats.rating else None


def _games(stats: LeaderboardStats | None) -> int:
    return ((stats.wins or 0) + (stats.losses or 0)) if stats else 0


def _win_rate(stats: LeaderboardStats | None) -> int | None:
    """Whole percent, None without games."""
    games = _games(stats)
    return round(stats.wins / games * 100) if games else None


def stat_variables(player: UserStats, team_game: bool) -> dict[str, object]:
    """Template variables of a player: whole numbers, or None (nil in Liquid)
    when the player has no such rating or win rate. Game counts are 0 without
    games."""
    ladders = {
        "RM": (player.solo, player.team),
        "EW": (player.ew_solo, player.ew_team),
        "QP": (player.quickplay_solo, player.quickplay_team),
    }
    variables: dict[str, object] = {}
    for ladder in ("RM", "EW"):
        solo, team = ladders[ladder]
        variables[f"ELO_{ladder}_SOLO"] = _rating(solo)
        variables[f"ELO_{ladder}_TEAM"] = _rating(team)
    for ladder, (solo, team) in ladders.items():
        variables[f"WR_{ladder}_SOLO"] = _win_rate(solo)
        variables[f"WR_{ladder}_TEAM"] = _win_rate(team)
        variables[f"WR_{ladder}_ALL"] = _win_rate(combine_stats(solo, team))
    for ladder, (solo, team) in ladders.items():
        variables[f"GAMES_{ladder}_SOLO"] = _games(solo)
        variables[f"GAMES_{ladder}_TEAM"] = _games(team)
        variables[f"GAMES_{ladder}"] = _games(solo) + _games(team)
    variables["GAMES_ALL"] = sum(variables[f"GAMES_{ladder}"] for ladder in ladders)
    variables["IS_TEAM_GAME"] = team_game
    return variables


def _sample_variables() -> list[dict[str, object]]:
    """Players with all and with no stats, in 1v1 and team games, to try a
    template on."""
    stats = LeaderboardStats(rating=1500, wins=6, losses=4, highest_rating=1600)
    full = UserStats(
        name="Sample",
        steam_id="",
        profile_id="1",
        solo=stats,
        team=stats,
        ew_solo=stats,
        ew_team=stats,
        quickplay_solo=stats,
        quickplay_team=stats,
    )
    empty = UserStats(name="Sample", steam_id="", profile_id="2")
    return [
        stat_variables(player, team_game)
        for player in (full, empty)
        for team_game in (False, True)
    ]


def _check_rendered(text: str) -> None:
    # Liquid prints an unterminated tag as it is instead of failing.
    if "{{" in text or "{%" in text:
        raise ValueError(f"unterminated '{{{{' or '{{%' in the output: {text!r}")


def _single_line(text: str) -> str:
    # Newlines and backticks would break the row (a code span).
    return " ".join(text.split()).replace("`", "ˋ")


class StatDisplay:
    """`template` is the Liquid source, `legend` its explanation; both None
    (unset) gives the default template with its legend. A template that does
    not parse or render is reported on `logger` and replaced by the default.
    A custom template has no legend unless one is given; an empty legend
    hides it."""

    def __init__(
        self,
        template: str | None = None,
        legend: str | None = None,
        logger: logging.Logger | None = None,
    ):
        self.logger = logger or logging.getLogger()
        self._env = Environment(undefined=StrictUndefined)
        self._default = self._env.parse(DEFAULT_TEMPLATE)
        self._template = self._default
        self._render_error_logged = False
        self._custom = bool(template and template.strip())
        if self._custom:
            self._custom = self._load(template)
        self._legend = legend

    def _load(self, source: str) -> bool:
        try:
            template = self._env.parse(source)
            for variables in _sample_variables():
                _check_rendered(template.render(variables))
        except Exception as e:
            self.logger.error(
                f"{TEMPLATE_ENV_VAR} is not a valid Liquid template, "
                f"using the default template instead: {e}"
            )
            return False
        self._template = template
        return True

    def row(self, player: UserStats, team_game: bool) -> str:
        """The rendered stat row of a player, one line."""
        variables = stat_variables(player, team_game)
        try:
            text = self._template.render(variables)
        except Exception as e:
            if not self._render_error_logged:
                self._render_error_logged = True
                self.logger.error(
                    f"{TEMPLATE_ENV_VAR} failed for {player.name} "
                    f"({e}), using the default template instead."
                )
            text = self._default.render(variables)
        return _single_line(text)

    def legend(self, team_game: bool) -> str:
        """Small-text line below the players, empty when hidden."""
        if self._legend is None:
            if self._custom:
                return ""
            size = "team" if team_game else "1v1"
            return (
                "-# R: Ranked 1v1 · T: Ranked team · "
                f"E: Empire Wars {size} · Q: Quick Play win rate"
            )
        if not self._legend.strip():
            return ""
        return "\n".join(f"-# {line}" for line in self._legend.splitlines())
