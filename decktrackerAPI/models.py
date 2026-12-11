"""
Pydantic request/response models matching payload-definition.md field-for-field.

Note the payload's inconsistent casing (an artifact of the C# client's
serializer): top-level fields are camelCase, but the nested `rank`/`rankAfter`
objects use PascalCase field names.
"""
import logging
from datetime import datetime
from typing import Annotated, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)

# EU/US/AP match the bot's region choices (bot/commands/rank_commands.py
# _REGION_CHOICES). UNKNOWN and CHINA are legitimate per payload-definition.md
# ("Region" section): UNKNOWN means the plugin's region lookup hadn't completed
# yet when the match started, CHINA is a separate client not expected in
# practice but documented as possible. A value outside this set is still
# accepted and stored as-is (just logged) rather than rejected — an unexpected
# string shouldn't drop an otherwise-valid match.
_KNOWN_REGIONS = {"EU", "US", "AP", "UNKNOWN", "CHINA"}


class RankInfo(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    league_id: Annotated[int, Field(alias="LeagueId")]
    rank: Annotated[int, Field(alias="Rank")]
    star_level: Annotated[int, Field(alias="StarLevel")]
    stars: Annotated[int, Field(alias="Stars")]
    legend_rank: Annotated[int, Field(alias="LegendRank")]


class RankAfterInfo(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    star_level_after: Annotated[int, Field(alias="StarLevelAfter")]
    stars_after: Annotated[int, Field(alias="StarsAfter")]
    legend_rank_after: Annotated[int, Field(alias="LegendRankAfter")]


class MatchUpload(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_version: Annotated[int, Field(alias="schemaVersion")]
    game_id: Annotated[UUID, Field(alias="gameId")]
    start_time: Annotated[datetime, Field(alias="startTime")]
    end_time: Annotated[datetime, Field(alias="endTime")]
    game_mode: Annotated[str, Field(alias="gameMode")]
    format: str
    result: str
    was_conceded: Annotated[bool, Field(alias="wasConceded")]
    # Required: uploads without a region are rejected (400). Pre-region rows already in the
    # DB keep region = NULL (the column stays nullable); new rows always have one.
    region: str
    player_battletag: Annotated[str, Field(alias="playerBattleTag")]
    opponent_battletag: Annotated[str, Field(alias="opponentBattleTag")]
    rank: RankInfo
    rank_after: Annotated[RankAfterInfo, Field(alias="rankAfter")]
    # schemaVersion 2: season record after the match, top-level camelCase (not nested in
    # rankAfter). Optional so schemaVersion 1 payloads (which omit them) stay valid and
    # land with NULL columns. schemaVersion itself is not validated: 1 and 2 are both accepted.
    season_wins: Annotated[Optional[int], Field(alias="seasonWins")] = None
    season_games: Annotated[Optional[int], Field(alias="seasonGames")] = None
    win_streak: Annotated[Optional[int], Field(alias="winStreak")] = None

    @field_validator("region")
    @classmethod
    def _normalize_region(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("region must not be empty")
        if normalized not in _KNOWN_REGIONS:
            logger.warning("Unrecognized region %r in /API payload — storing as-is", value)
        return normalized


class UploadResponse(BaseModel):
    status: str
    gameId: str


# ---------------------------------------------------------------------------------------------
# Card collection sync (PUT /API/collection). See docs/collection-payload.md.
# ---------------------------------------------------------------------------------------------

MAX_COLLECTION_CARDS = 20000  # the game has ~8k collectible card entries; this is a sanity cap
_COUNT = Annotated[int, Field(ge=0, le=32767)]  # SMALLINT column; real counts are tiny


class AccountId(BaseModel):
    # Battle.net game account id as read from memory: two unsigned 64-bit halves.
    hi: Annotated[int, Field(ge=0, lt=2**64)]
    lo: Annotated[int, Field(ge=0, lt=2**64)]

    @property
    def key(self) -> str:
        return f"{self.hi}-{self.lo}"


class BoosterStack(BaseModel):
    id: int
    count: Annotated[int, Field(ge=0)]


# One card: [cardId, normal, golden, signature, diamond]  (copies owned per version).
CardRow = tuple[str, _COUNT, _COUNT, _COUNT, _COUNT]


class CollectionUpload(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_version: Annotated[int, Field(alias="schemaVersion")]
    captured_at: Annotated[datetime, Field(alias="capturedAt")]
    region: str
    account_id: Annotated[AccountId, Field(alias="accountId")]
    battle_tag: Annotated[Optional[str], Field(alias="battleTag")] = None
    game_build: Annotated[Optional[int], Field(alias="gameBuild")] = None
    # Optional client-computed hash; the server always computes its own (see collection_api).
    content_hash: Annotated[Optional[str], Field(alias="contentHash")] = None
    cards: Annotated[list[CardRow], Field(max_length=MAX_COLLECTION_CARDS)]
    boosters: Optional[list[BoosterStack]] = None

    @field_validator("captured_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        # Stale detection compares instants; a naive time would be ambiguous.
        if value.tzinfo is None:
            raise ValueError("capturedAt must include a UTC offset")
        return value

    @field_validator("region")
    @classmethod
    def _normalize_region(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("region must not be empty")
        if normalized not in _KNOWN_REGIONS:
            logger.warning("Unrecognized region %r in collection payload - storing as-is", value)
        return normalized

    @field_validator("battle_tag")
    @classmethod
    def _blank_tag_is_none(cls, value: Optional[str]) -> Optional[str]:
        # BattleTag can be unreadable while the account id is set; blank means unknown.
        return value.strip() or None if value is not None else None


class CollectionResponse(BaseModel):
    status: str
    result: Literal["stored", "unchanged", "stale"]
    uniqueCards: int
    totalCopies: int
    contentHash: str


class CollectionState(BaseModel):
    contentHash: str
    capturedAt: datetime
    uniqueCards: int
    totalCopies: int
