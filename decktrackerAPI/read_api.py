"""
Read endpoints for predefined apps (server-to-server, app-token protected).

    GET /API/leaderboard?format=&region=&sort=&limit=&offset=
    GET /API/player/{region}/{battletag}/stats
    GET /API/season-score?region=&format=&season=&guild=&limit=&offset=   (same list as the bot's /glb)

Auth: Bearer app token (api_app_tokens) carrying the `rank:read` scope; HSJeeves user
upload tokens get 403. Rate limited per token (see ratelimit.py). Season stats exist
only on schemaVersion 2 uploads, so rows without them are ignored here.
"""
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from decktrackerAPI.db import get_db
from decktrackerAPI.ratelimit import read_access

router = APIRouter(prefix="/API", tags=["read"], dependencies=[Depends(read_access("rank:read"))])

FormatName = Literal["Standard", "Wild", "Classic", "Twist"]
SortKey = Literal["wins", "games", "streak", "winrate"]

# Whitelisted ORDER BY expressions (never interpolate user input). Ties fall back to
# more games, then name, so paging is deterministic.
_SORT_SQL = {
    "wins": "season_wins DESC",
    "games": "season_games DESC",
    "streak": "win_streak DESC",
    "winrate": "(season_wins::float8 / NULLIF(season_games, 0)) DESC NULLS LAST",
}


class _Out(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class PlayerStats(_Out):
    battletag: str = Field(alias="battleTag")
    region: Optional[str]
    format: str
    season_wins: int = Field(alias="seasonWins")
    season_games: int = Field(alias="seasonGames")
    win_streak: Optional[int] = Field(alias="winStreak")
    win_rate: Optional[float] = Field(alias="winRate", description="seasonWins / seasonGames, 0..1")
    star_level: int = Field(alias="starLevel")
    stars: int
    legend_rank: int = Field(alias="legendRank")
    last_match_at: str = Field(alias="lastMatchAt")


class LeaderboardResponse(_Out):
    format: str
    region: Optional[str]
    sort: str
    total: int
    limit: int
    offset: int
    items: list[PlayerStats]


class MatchEntry(_Out):
    game_id: str = Field(alias="gameId")
    end_time: str = Field(alias="endTime")
    format: str
    result: str
    was_conceded: bool = Field(alias="wasConceded")
    opponent_battletag: str = Field(alias="opponentBattleTag")
    season_wins: Optional[int] = Field(alias="seasonWins")
    season_games: Optional[int] = Field(alias="seasonGames")
    win_streak: Optional[int] = Field(alias="winStreak")
    star_level_after: int = Field(alias="starLevelAfter")
    stars_after: int = Field(alias="starsAfter")
    legend_rank_after: int = Field(alias="legendRankAfter")


class HistoryPage(_Out):
    total: int
    limit: int
    offset: int
    items: list[MatchEntry]


class PlayerStatsResponse(_Out):
    battletag: str = Field(alias="battleTag")
    region: str
    latest: list[PlayerStats]
    history: HistoryPage


def _stats(r) -> PlayerStats:
    games = r["season_games"]
    return PlayerStats(
        battleTag=r["player_battletag"], region=r["region"], format=r["format"],
        seasonWins=r["season_wins"], seasonGames=games, winStreak=r["win_streak"],
        winRate=round(r["season_wins"] / games, 4) if games else None,
        starLevel=r["star_level_after"], stars=r["stars_after"], legendRank=r["legend_rank_after"],
        lastMatchAt=r["end_time"].isoformat(),
    )


_LATEST_COLS = (
    "player_battletag, region, format, season_wins, season_games, win_streak, "
    "star_level_after, stars_after, legend_rank_after, end_time"
)


@router.get("/leaderboard", response_model=LeaderboardResponse)
async def leaderboard(
    format: FormatName = "Standard",
    region: Optional[str] = Query(default=None, description="EU, US, AP, ... (case-insensitive); omit for all"),
    sort: SortKey = "wins",
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    region = region.strip().upper() if region else None
    # Latest stats row per player (DISTINCT ON uses idx_rank_tracker_matches_latest_per_player).
    latest = f"""
        SELECT DISTINCT ON (LOWER(player_battletag), region, format) {_LATEST_COLS}
        FROM rank_tracker_matches
        WHERE format = $1 AND ($2::text IS NULL OR region = $2) AND season_games IS NOT NULL
        ORDER BY LOWER(player_battletag), region, format, end_time DESC
    """
    async with get_db() as conn:
        total = await conn.fetchval(f"SELECT count(*) FROM ({latest}) t", format, region)
        rows = await conn.fetch(
            f"SELECT * FROM ({latest}) t ORDER BY {_SORT_SQL[sort]}, season_games DESC, "
            f"LOWER(player_battletag), region LIMIT $3 OFFSET $4",
            format, region, limit, offset,
        )
    return LeaderboardResponse(
        format=format, region=region, sort=sort, total=total, limit=limit, offset=offset,
        items=[_stats(r) for r in rows],
    )


@router.get("/player/{region}/{battletag}/stats", response_model=PlayerStatsResponse)
async def player_stats(
    region: str,
    battletag: str,
    format: Optional[FormatName] = Query(default=None, description="Limit history (and latest) to one format"),
    limit: int = Query(default=20, ge=1, le=100, description="History page size"),
    offset: int = Query(default=0, ge=0, description="History offset"),
):
    """Battletags contain '#': send it URL-encoded as %23 (e.g. Player%231234)."""
    region = region.strip().upper()
    who = "LOWER(player_battletag) = LOWER($1) AND region = $2 AND ($3::text IS NULL OR format = $3)"
    args = (battletag, region, format)
    async with get_db() as conn:
        latest = await conn.fetch(
            f"SELECT DISTINCT ON (format) {_LATEST_COLS} FROM rank_tracker_matches "
            f"WHERE {who} AND season_games IS NOT NULL ORDER BY format, end_time DESC",
            *args,
        )
        total = await conn.fetchval(f"SELECT count(*) FROM rank_tracker_matches WHERE {who}", *args)
        if total == 0:
            raise HTTPException(status_code=404, detail="No matches found for this player")
        hist = await conn.fetch(
            f"SELECT game_id, end_time, format, result, was_conceded, opponent_battletag, season_wins, "
            f"season_games, win_streak, star_level_after, stars_after, legend_rank_after, player_battletag "
            f"FROM rank_tracker_matches WHERE {who} ORDER BY end_time DESC, game_id LIMIT $4 OFFSET $5",
            *args, limit, offset,
        )
    name = (latest[0] if latest else hist[0] if hist else None)
    return PlayerStatsResponse(
        battleTag=name["player_battletag"] if name else battletag,
        region=region,
        latest=[_stats(r) for r in latest],
        history=HistoryPage(
            total=total, limit=limit, offset=offset,
            items=[
                MatchEntry(
                    gameId=str(r["game_id"]), endTime=r["end_time"].isoformat(), format=r["format"],
                    result=r["result"], wasConceded=r["was_conceded"], opponentBattleTag=r["opponent_battletag"],
                    seasonWins=r["season_wins"], seasonGames=r["season_games"], winStreak=r["win_streak"],
                    starLevelAfter=r["star_level_after"], starsAfter=r["stars_after"],
                    legendRankAfter=r["legend_rank_after"],
                )
                for r in hist
            ],
        ),
    )


# -- Season score (the bot's /glb list) -----------------------------------------------------
#
# Not derived from uploads: player_season_score / player_rank_log / ldb_* are written by the
# Discord bot's leaderboard scrape into the same database. This API only reads them, and the
# bot creates them, so on a fresh deploy they may not exist yet (503 until the bot has run).
# /glb filters to the members of one Discord server; the API has no notion of a server, so this
# is the whole list (the registered players of every server) unless `guild` is given: the bot
# publishes which registered users are in which server (guild_members) and the list is then
# restricted to them. Never carries Discord ids.

class SeasonScoreItem(_Out):
    position: int
    battletag: str = Field(alias="battleTag")
    region: str
    format: str
    season_score: float = Field(alias="seasonScore", description="average daily DPS over the season's days")
    days_counted: int = Field(alias="daysCounted")
    legend_rank: Optional[int] = Field(
        alias="legendRank", description="leaderboard rank on the day /glb would show; null if not seen that day")


class SeasonScoreResponse(_Out):
    region: str
    format: str
    season_id: int = Field(alias="seasonId")
    days: int = Field(description="the 'Days' value /glb shows in its header")
    total: int
    limit: int
    offset: int
    items: list[SeasonScoreItem]


async def _current_season_id(conn, region: str, mode: str) -> Optional[int]:
    """Port of the bot's resolve_current_season_id (bot/services/season_id.py), without its cache."""
    sid = await conn.fetchval(
        "SELECT MAX(season_id) FROM ldb_current_entries WHERE region = $1 AND mode = $2", region, mode)
    if sid is None:
        return None
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    fresh = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM ldb_current_entries WHERE region = $1 AND mode = $2 AND updated_at >= $3) "
        "OR EXISTS (SELECT 1 FROM ldb_seasons WHERE region = $1 AND mode = $2 AND last_refresh_at >= $3)",
        region, mode, month_start)
    # First two UTC days of a month: the new season may be open before any entry of it exists.
    return sid if fresh or now.day > 2 else sid + 1


@router.get("/season-score", response_model=SeasonScoreResponse)
async def season_score(
    region: str = Query(description="EU, US or AP (case-insensitive); season ids are per region"),
    format: Literal["Standard", "Wild"] = "Standard",
    season: str = Query(default="current", description="current, previous or a season number"),
    guild: Optional[int] = Query(default=None, description="Discord server id: only its members (as /glb does)"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    region = region.strip().upper()
    mode = format.lower()
    season = season.strip().lower()
    if season not in ("current", "previous") and not season.isdigit():
        raise HTTPException(status_code=400, detail="season must be current, previous or a number")
    try:
        async with get_db() as conn:
            current = await _current_season_id(conn, region, mode)
            if season.isdigit():
                season_id = int(season)
            elif current is None:
                raise HTTPException(status_code=404, detail="No leaderboard data for this region and format")
            else:
                season_id = current - (season == "previous")
            where = "pss.region = $1 AND pss.mode = $2 AND pss.season_id = $3"
            args = (region, mode, season_id)
            gargs = ()
            if guild is not None:
                where += (" AND EXISTS (SELECT 1 FROM user_battletags u JOIN guild_members gm ON gm.discord_id = u.discord_id"
                          " WHERE gm.guild_id = $4 AND u.region = pss.region AND LOWER(u.battletag) = pss.battletag)")
                gargs = (guild,)
            total = await conn.fetchval(f"SELECT count(*) FROM player_season_score pss WHERE {where}", *args, *gargs)
            if total == 0:
                raise HTTPException(status_code=404, detail="No season score data for this season")
            # Display name from the registered BattleTag (the score table only has the lower-cased key);
            # DISTINCT ON because several Discord users may have registered the same BattleTag.
            rows = await conn.fetch(
                f"""
                SELECT COALESCE(ub.battletag, pss.battletag) AS name, pss.battletag AS key,
                       pss.season_score, pss.days_counted
                FROM player_season_score pss
                LEFT JOIN (SELECT DISTINCT ON (LOWER(battletag), region) LOWER(battletag) AS key, region, battletag
                           FROM user_battletags ORDER BY LOWER(battletag), region, discord_id) ub
                  ON ub.key = pss.battletag AND ub.region = pss.region
                WHERE {where}
                ORDER BY pss.season_score DESC, pss.battletag
                LIMIT ${len(args) + len(gargs) + 1} OFFSET ${len(args) + len(gargs) + 2}
                """,
                *args, *gargs, limit, offset)

            # Rank: the last observation of one UTC day: today for the current season, otherwise the
            # last day the season was observed (as /glb does).
            if season_id == current:
                day = datetime.now(timezone.utc).date()
            else:
                day = await conn.fetchval(
                    "SELECT (MAX(observed_at) AT TIME ZONE 'UTC')::date FROM player_rank_log "
                    "WHERE region = $1 AND mode = $2 AND season_id = $3", *args)
            ranks = {}
            if day is not None and rows:
                start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
                ranks = {r["battletag"]: r["rank"] for r in await conn.fetch(
                    "SELECT DISTINCT ON (battletag) battletag, rank FROM player_rank_log "
                    "WHERE region = $1 AND mode = $2 AND season_id = $3 AND battletag = ANY($4::text[]) "
                    "AND observed_at >= $5 AND observed_at < $6 ORDER BY battletag, observed_at DESC",
                    *args, [r["key"] for r in rows], start, start + timedelta(days=1))}

            # /glb's "Days": a past season counts the whole month, the current one the days so far.
            days = 0
            if season_id != current:
                last = await conn.fetchval(
                    "SELECT MAX(date_utc) FROM player_daily_dps WHERE region = $1 AND mode = $2 AND season_id = $3",
                    *args)
                if last:
                    d = datetime.strptime(last, "%Y-%m-%d")
                    days = monthrange(d.year, d.month)[1]
            if not days:
                days = await conn.fetchval(
                    f"SELECT COALESCE(MAX(days_counted), 0) FROM player_season_score pss WHERE {where}", *args, *gargs)
    except asyncpg.UndefinedTableError:
        raise HTTPException(status_code=503, detail="Season score data is not available yet")

    return SeasonScoreResponse(
        region=region, format=format, seasonId=season_id, days=days, total=total, limit=limit, offset=offset,
        items=[
            SeasonScoreItem(position=offset + i, battleTag=r["name"], region=region, format=format,
                            seasonScore=round(r["season_score"], 2), daysCounted=r["days_counted"],
                            legendRank=ranks.get(r["key"]))
            for i, r in enumerate(rows, start=1)
        ],
    )
