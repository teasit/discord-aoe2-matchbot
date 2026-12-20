# Age of Empires MatchBot

![GitHub Release](https://img.shields.io/github/v/release/teasit/discord-aoe2-matchbot)
![Docker Build Status](https://img.shields.io/github/actions/workflow/status/teasit/discord-aoe2-matchbot/docker-image.yml?logo=docker&label=build)

Discord bot that posts Age of Empires II: DE matches of tracked players as soon as they are matched, before the game starts. While they are still in the queue it shows whom they will probably meet.

| Matched, before the game starts | Live, with player numbers | Finished, with the result |
|:---:|:---:|:---:|
| <img src="docs/match-matched.svg" width="260" alt="Post right after matchmaking: map, region, both teams with ratings, starting soon"> | <img src="docs/match-live.svg" width="260" alt="The same post once the game is live, with in-game player numbers"> | <img src="docs/match-finished.svg" width="260" alt="The same post after the game, crowns for the winners and skulls for the losers"> |

## Quickstart

**Prerequisites:**
- Discord Bot Account (see step 1 below)
- Steam account that owns **Age of Empires II: DE** with deactivated Steam Guard (2FA)
- Docker Engine installed on your system/server

> [!IMPORTANT]
> Without a Steam Account that owns **Age of Empires II: DE**, this bot does not work!

> [!CAUTION]
> I strongly recommend you create a secondary Steam account and gift it the base game. As without 2FA your main account is just a password leak away from being compromised.

1. [Create a Bot Account](https://discordpy.readthedocs.io/en/stable/discord.html) in the [Developer Portal](https://discord.com/developers/applications). Open **Bot** and copy the token (**Reset Token**); it goes into `DISCORD_TOKEN` below. Then invite the bot to your server via **OAuth2 → URL Generator** with Scopes and Bot permissions as follows:
   - Scopes
      - `bot`
      - `applications.commands`
   - Bot Permissions
      - View Channels
      - Send Messages
      - Embed Links
      - Read Message History
      - Create Public Threads
      - Send Messages in Threads

2. Create a folder with a `.env` file:

   ```
   DISCORD_TOKEN=<The token you copied earlier>
   STEAM_USERNAME=<Steam account name>
   STEAM_PASSWORD=<Steam password>
   ```

3. Add a `compose.yaml` next to it:

   ```yaml
   services:
     matchbot:
       image: ghcr.io/teasit/discord-aoe2-matchbot:latest
       container_name: matchbot
       restart: unless-stopped
       volumes:
         - ./:/app/data
   ```

4. Start it with `docker compose up -d`. Logs: `docker logs matchbot`. The bot's status shows its version, plus the newest one when an update is available; update with `docker compose pull && docker compose up -d`.

5. In Discord, run `/join` in the channel for match posts and `/add <player_id>` for each player to track (SteamID64 or Relic Link profile ID).

## Configuration

Set these as environment variables of the container or in the `.env` file next to your `compose.yaml` (environment variables win). On start the bot logs an invite link for your Discord server.

| Variable | Description |
|---|---|
| `DISCORD_TOKEN` | **Required.** Bot token. |
| `STEAM_USERNAME` | **Required.** Steam account name. |
| `STEAM_PASSWORD` | **Required.** Steam password. |
| `MATCHBOT_STAT_TEMPLATE` | [Liquid](https://shopify.github.io/liquid/) template of the stats row below each player, see [Stat template](#stat-template). Default: ranked 1v1 and team rating, Empire Wars rating, Quick Play win rate. |
| `MATCHBOT_STAT_LEGEND` | Text below the players explaining the stats row. Unset: the legend of the default template, none with a custom template. Empty: no legend. |
| `MATCHBOT_COMMAND_DELETE_AFTER` | Seconds until replies to slash commands are deleted. Default `10`, `0` keeps them. |
| `MATCHBOT_UPDATE_CHECK` | `0` turns off the hourly check for a newer release shown in the bot's status. |
| `MATCHBOT_LOG_LEVEL` | `INFO` (default), `DEBUG`, ... |
| `MATCHBOT_WATCHDOG_SECONDS` | The bot exits (and Docker restarts it) when it hangs this long. Default `300`, `0` = off. |

Which lobby types are posted (ranked, Quick Play, Empire Wars, custom, other) is set in an optional `config.yaml` in the data folder, see [`config.yaml`](config.yaml).

### Stat template

The row below each player's name is a [Liquid](https://shopify.github.io/liquid/) template that is rendered once per player. The default is

```
R:{{ ELO_RM_SOLO | default: '----' | prepend: '0000' | slice: -4, 4 }} | T:{{ ELO_RM_TEAM | default: '----' | prepend: '0000' | slice: -4, 4 }} | E:{% if IS_TEAM_GAME %}{{ ELO_EW_TEAM | default: '----' | prepend: '0000' | slice: -4, 4 }}{% else %}{{ ELO_EW_SOLO | default: '----' | prepend: '0000' | slice: -4, 4 }}{% endif %} | Q:{% if WR_QP_ALL %}{{ WR_QP_ALL | at_most: 99 | prepend: '00' | slice: -2, 2 }}%{% else %}--%{% endif %}
```

which looks like `R:0660 | T:1100 | E:0300 | Q:35%`. The variables are plain numbers, **without** padding or placeholders; you decide how they look.

| Variable | Description |
|---|---|
| `ELO_RM_SOLO` | Ranked 1v1 rating |
| `ELO_RM_TEAM` | Ranked team rating |
| `ELO_EW_SOLO` | Empire Wars 1v1 rating |
| `ELO_EW_TEAM` | Empire Wars team rating |
| `WR_QP_SOLO` | Quick Play 1v1 win rate in whole percent |
| `WR_QP_TEAM` | Quick Play team win rate |
| `WR_QP_ALL` | Quick Play win rate over 1v1 and team games |
| `WR_RM_SOLO` / `WR_RM_TEAM` / `WR_RM_ALL` | Same for Ranked |
| `WR_EW_SOLO` / `WR_EW_TEAM` / `WR_EW_ALL` | Same for Empire Wars |
| `GAMES_QP_SOLO` / `GAMES_QP_TEAM` / `GAMES_QP` | Quick Play games played (wins + losses): 1v1, team, both |
| `GAMES_RM_SOLO` / `GAMES_RM_TEAM` / `GAMES_RM` | Same for Ranked |
| `GAMES_EW_SOLO` / `GAMES_EW_TEAM` / `GAMES_EW` | Same for Empire Wars |
| `GAMES_ALL` | Games played in Quick Play, Ranked and Empire Wars together |
| `IS_TEAM_GAME` | `true` for team games (2v2 and up), `false` for 1v1 |

A rating or win rate the player does not have (no rating, no games) is `nil`: print a placeholder with `default`, or test it with `{% if %}`. Game counts are `0` without games (note that `0` is truthy in Liquid, use `{% if GAMES_RM > 0 %}`). Some Liquid building blocks:

| You want | Template |
|---|---|
| Placeholder | `{{ ELO_RM_SOLO \| default: '----' }}` |
| Leading zeros (four digits, also keeps `----`) | `{{ ELO_RM_SOLO \| default: '----' \| prepend: '0000' \| slice: -4, 4 }}` |
| Higher / lower of two | `{{ ELO_RM_SOLO \| at_least: ELO_RM_TEAM }}` / `at_most` (a missing value counts as 0) |
| Average of two | `{{ ELO_RM_SOLO \| plus: ELO_RM_TEAM \| divided_by: 2 }}` |
| Depending on the game size | `{% if IS_TEAM_GAME %}{{ ELO_RM_TEAM }}{% else %}{{ ELO_RM_SOLO }}{% endif %}` |

In a `.env` file put the template in single quotes, in `compose.yaml` quote the whole `VAR: "..."` entry (or use a YAML block). A template that does not parse (syntax error, unknown filter or variable) is reported as an error in the container log (`docker logs matchbot`) and the default template is used instead. Run `/test` after changing it to see how it looks.

The row is shown as one line of code under the name, so keep it short: long rows wrap on mobile. Line breaks and backticks are removed. Set `MATCHBOT_STAT_LEGEND` to explain your tags, for example `R: Ranked 1v1 · Q: Quick Play win rate`.

## Commands

| Command | Description |
|---|---|
| `/join` | Posts matches of tracked players in this channel. |
| `/leave` | Stops posting matches in this channel. |
| `/add <player_id>` | Tracks a player by SteamID64 or Relic Link profile ID. |
| `/remove <player_id>` | Stops tracking a player (SteamID64 or Relic Link profile ID). |
| `/list` | Lists tracked and banned players with their SteamID64. |
| `/set_elo_max_diff <max_diff>` | Warns in a thread when the 1v1 Elo of the teams' best players differs by more than this and a tracked player is on the weaker team (per channel, `0` = off). |
| `/set_smurf_max_diff <max_diff>` | Warns in a thread when a player other than the tracked ones is more than this below their all-time high 1v1 Elo, a hint at a smurf account (per channel, `0` = off). |
| `/ban <player_id> [comment]` | Adds a player to the banlist by SteamID64 or Relic Link profile ID; posts with this player get a warning thread. |
| `/unban <player_id>` | Removes a player from the banlist (SteamID64 or Relic Link profile ID). |
| `/queue [mode] [list_players]` | Shows how many players are searching and playing a matchmade game, with their Elo distribution (Ranked 1v1 by default). `list_players` also lists everyone who is searching in a thread. See [Queue](#queue). |
| `/test [mode] [state]` | Shows an example match (1v1 to 4v4 of Ranked, Quick Play or Empire Wars; matched, live, finished or dodged) with your [stat template](#stat-template), visible only to you. |

### Queue

As soon as a tracked player enters the queue, the bot posts who they will probably meet: their party, the players and parties with a similar Elo and an Elo distribution of the queue, updated every 10 seconds. When the match is found, the same message becomes the match post. When the search is cancelled, it is deleted. Discord only notifies about new messages, so you are notified when the search starts, not when the match is found.

The game does not reveal everything about the queue:

- **Mode:** only whether a player searches Quick Play or a ranked mode is known. 1v1, team or Empire Wars is guessed from the ladder they last played on, so expect some players in the wrong mode. A search is only posted if the guessed mode is one of the tracked lobby types.
- **Match size:** unknown. A party of three searches 3v3 or 4v4, a single player any size.
- **Likely opponents** are those whose Elo is as close as it usually is in real matches (in Ranked 1v1, 90 % are within 55). Parties count with their average Elo.

`/queue` shows the whole queue without searching yourself. The buttons switch between Ranked, Empire Wars, Quick Play and all modes, and between 1v1 and team games; anyone in the channel can use them. Pressing the selected one refreshes the numbers. It scans the matchmaking lobbies of about the last 20 minutes, which takes several seconds; the result is reused for a minute. *Playing* are players in games that started within that time, longer running games are missing. *All modes* shows the Ranked 1v1 rating.

Anyone in the channel can read the player list of `list_players`, so it is only posted when asked for.

## License

Copyright (C) 2026 Tom Teasdale

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See [LICENSE](LICENSE) for details.

Age of Empires II: Definitive Edition © Microsoft Corporation. This project is not affiliated with or endorsed by Microsoft, Relic Entertainment, World's Edge, Valve or aoe2companion. Map names are read from the game's own files at runtime; the bundled `src/matchbot/maps/map_names.json` fallback contains map names from the game's string table.

## Development

Architecture, modules and how to run or build the bot yourself: [DEVELOPERS.md](DEVELOPERS.md).
