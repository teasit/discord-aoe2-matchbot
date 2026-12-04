"""The Liquid stat row template and its legend."""

import logging
from pathlib import Path

import pytest
from conftest import make_match, stats, view_text

from matchbot.rlink import LeaderboardStats, QuickPlayStats, UserStats, combine_stats
from matchbot.statdisplay import (
    DEFAULT_TEMPLATE,
    VARIABLES,
    StatDisplay,
    stat_variables,
)
from matchbot.ui import MatchState, build_match_view


def player() -> UserStats:
    player = stats(1, solo=660, team=1100, wins=3, losses=1)
    player.ew_solo = LeaderboardStats(rating=900, wins=1, losses=3)
    player.ew_team = LeaderboardStats(rating=950)
    player.quickplay_solo = LeaderboardStats(wins=1, losses=1)
    player.quickplay_team = LeaderboardStats(wins=3, losses=1)
    return player


def test_variables():
    variables = stat_variables(player(), team_game=False)
    assert set(variables) == set(VARIABLES)
    assert variables["ELO_RM_SOLO"] == 660
    assert variables["ELO_EW_TEAM"] == 950
    assert variables["WR_RM_SOLO"] == 75
    assert variables["WR_EW_SOLO"] == 25
    assert variables["WR_QP_SOLO"] == 50
    assert variables["WR_QP_TEAM"] == 75
    # Wins and losses of both are summed: 4 of 6.
    assert variables["WR_QP_ALL"] == 67
    assert variables["IS_TEAM_GAME"] is False


def test_game_counts():
    variables = stat_variables(player(), team_game=False)
    assert variables["GAMES_RM_SOLO"] == 4
    assert variables["GAMES_RM_TEAM"] == 4
    assert variables["GAMES_RM"] == 8
    assert variables["GAMES_EW_SOLO"] == 4
    # A leaderboard with a rating only has no games.
    assert variables["GAMES_EW_TEAM"] == 0
    assert variables["GAMES_QP"] == 6
    assert variables["GAMES_ALL"] == 8 + 4 + 6


def test_variables_are_none_without_stats():
    variables = stat_variables(stats(2), team_game=True)
    assert variables.pop("IS_TEAM_GAME") is True
    games = {k: variables.pop(k) for k in list(variables) if k.startswith("GAMES_")}
    assert set(games.values()) == {0}
    assert set(variables.values()) == {None}
    # A leaderboard without games (or rating) is missing too.
    unrated = UserStats("a", "", "1", solo=LeaderboardStats(rating=0, wins=0, losses=0))
    assert stat_variables(unrated, False)["ELO_RM_SOLO"] is None
    assert stat_variables(unrated, False)["WR_RM_SOLO"] is None


def test_combine_stats():
    assert combine_stats(None, None) is None
    combined = combine_stats(LeaderboardStats(wins=1, losses=2), None)
    assert (combined.wins, combined.losses) == (1, 2)


def test_userstats_quickplay_combines_solo_and_team():
    assert stats(1).quickplay is None
    quickplay = player().quickplay
    assert (quickplay.wins, quickplay.losses) == (4, 2)
    assert QuickPlayStats().solo is None


def test_readme_documents_default_template_and_all_variables():
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    assert DEFAULT_TEMPLATE in readme
    for variable in VARIABLES:
        assert f"`{variable}" in readme


def test_default_template():
    display = StatDisplay()
    assert display.row(player(), False) == "R:0660 | T:1100 | E:0900 | Q:67%"
    assert display.row(player(), True) == "R:0660 | T:1100 | E:0950 | Q:67%"
    assert display.row(stats(2), False) == "R:---- | T:---- | E:---- | Q:--%"
    won = stats(3)
    won.quickplay_solo = LeaderboardStats(wins=9, losses=0)
    assert display.row(won, False).endswith("Q:99%")
    lost = stats(4)
    lost.quickplay_solo = LeaderboardStats(wins=0, losses=9)
    assert display.row(lost, False).endswith("Q:00%")


def test_custom_template_with_filters():
    template = (
        "{{ ELO_RM_SOLO | at_least: ELO_RM_TEAM }}"
        " avg {{ ELO_RM_SOLO | plus: ELO_RM_TEAM | divided_by: 2 }}"
        " QP {{ WR_QP_ALL | default: '--' | prepend: '000' | slice: -3, 3 }}%"
        "{% if WR_RM_ALL > 50 %} 🔥{% endif %}"
    )
    display = StatDisplay(template)
    assert display.row(player(), False) == "1100 avg 880 QP 067% 🔥"


def test_row_is_a_single_line_without_backticks():
    display = StatDisplay("a\n  b `c`\n")
    assert display.row(stats(1), False) == "a b ˋcˋ"


@pytest.mark.parametrize(
    "template",
    [
        "{{ ELO_RM_SOLO | nofilter }}",
        "{% if %}",
        "{{ ELO_RM_SOLOO }}",
        "R:{{ ELO_RM_SOLO ",
        "{{ ELO_RM_SOLO | divided_by: 0 }}",
    ],
)
def test_invalid_template_logs_error_and_uses_default(template, caplog):
    with caplog.at_level(logging.ERROR):
        display = StatDisplay(template, logger=logging.getLogger("test"))
    assert "MATCHBOT_STAT_TEMPLATE is not a valid Liquid template" in caplog.text
    assert "using the default template instead" in caplog.text
    assert display.row(player(), False) == "R:0660 | T:1100 | E:0900 | Q:67%"
    assert "E: Empire Wars 1v1" in display.legend(False)


def test_runtime_render_failure_falls_back_and_logs_once(caplog):
    # Passes the sample players, fails for a player with a 0% win rate.
    display = StatDisplay(
        "{% if WR_RM_SOLO %}{{ 100 | divided_by: WR_RM_SOLO }}{% endif %}",
        logger=logging.getLogger("test"),
    )
    assert display.row(player(), False) == "1"
    lost = stats(2, solo=500, wins=0, losses=5)
    with caplog.at_level(logging.ERROR):
        assert display.row(lost, False) == "R:0500 | T:---- | E:---- | Q:--%"
        assert display.row(lost, False) == "R:0500 | T:---- | E:---- | Q:--%"
    assert caplog.text.count("MATCHBOT_STAT_TEMPLATE failed") == 1


def test_blank_template_is_default():
    assert StatDisplay("  ").row(stats(2), False) == "R:---- | T:---- | E:---- | Q:--%"


def test_legend():
    assert "E: Empire Wars team" in StatDisplay().legend(True)
    # A custom template has no legend of its own.
    assert StatDisplay("{{ ELO_RM_SOLO }}").legend(False) == ""
    assert StatDisplay("{{ ELO_RM_SOLO }}", "Elo").legend(False) == "-# Elo"
    assert StatDisplay(None, "Mine").legend(False) == "-# Mine"
    assert StatDisplay(None, "").legend(False) == ""
    assert StatDisplay(None, "  ").legend(False) == ""


def test_card_uses_template_and_hides_empty_legend():
    display = StatDisplay("{{ ELO_RM_SOLO }}", "")
    match = make_match(players=[stats(1, solo=1234), stats(2)])
    text = view_text(build_match_view(match, MatchState.LIVE, display=display))
    assert "`1234`" in text
    assert "-#" not in text.replace("-# :globe", "")
