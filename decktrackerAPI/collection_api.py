"""
Card collection sync: HSJeeves uploads a player's full collection, the API stores the current
state per (discord_id, region, account) and writes only what changed. Contract and rationale:
docs/collection-payload.md.

  PUT    /API/collection        upload a snapshot (upload token, gzip allowed)
  GET    /API/collection/state  stored hash/time, so the client can skip an unchanged upload
  DELETE /API/collection        remove the caller's stored collection for an account
"""
import hashlib
import json
import logging
import zlib
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from decktrackerAPI.auth import TokenRecord, get_current_token
from decktrackerAPI.config import settings
from decktrackerAPI.db import get_db
from decktrackerAPI.models import CollectionResponse, CollectionState, CollectionUpload
from decktrackerAPI.ratelimit import collection_upload_interval

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/API/collection", tags=["collection"])

_ACCOUNT_ID_PATTERN = r"^\d{1,20}-\d{1,20}$"


def _error(status: int, detail) -> JSONResponse:
    return JSONResponse(status_code=status, content={"status": "error", "detail": detail})


def canonical_hash(cards: dict[str, tuple[int, int, int, int]]) -> str:
    """SHA-256 of the sorted lines "cardId,normal,golden,signature,diamond\\n" (UTF-8, ordinal
    sort by cardId, owned cards only). The client computes the same value for /state checks."""
    h = hashlib.sha256()
    for card_id in sorted(cards):
        n, g, s, d = cards[card_id]
        h.update(f"{card_id},{n},{g},{s},{d}\n".encode("utf-8"))
    return h.hexdigest()


def _normalize_boosters(boosters) -> Optional[list[dict]]:
    if boosters is None:
        return None
    totals: dict[int, int] = {}
    for b in boosters:
        totals[b.id] = totals.get(b.id, 0) + b.count
    return [{"id": i, "count": totals[i]} for i in sorted(totals)]


class _TooLarge(Exception):
    pass


class _BadBody(Exception):
    pass


async def _read_json_body(request: Request):
    limit = settings.collection_max_body_bytes
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise _TooLarge()
    raw = await request.body()
    if len(raw) > limit:
        raise _TooLarge()

    encoding = request.headers.get("content-encoding", "").strip().lower()
    if encoding == "gzip":
        # Cap the decompressed size so a tiny gzip bomb cannot exhaust memory.
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            raw = decomp.decompress(raw, limit)
        except zlib.error:
            raise _BadBody("Malformed gzip body")
        if decomp.unconsumed_tail:
            raise _TooLarge()
    elif encoding not in ("", "identity"):
        raise _BadBody(f"Unsupported Content-Encoding {encoding!r}")

    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise _BadBody("Malformed JSON body")


@router.put("", response_model=CollectionResponse)
async def put_collection(request: Request, token: TokenRecord = Depends(collection_upload_interval)):
    # Auth and the interval limit (the dependency above) run before the body is read.
    try:
        body = await _read_json_body(request)
    except _TooLarge:
        return _error(413, "Collection payload too large")
    except _BadBody as exc:
        return _error(400, str(exc))

    try:
        payload = CollectionUpload.model_validate(body)
    except ValidationError as exc:
        logger.warning("Rejected malformed collection payload: %s", exc)
        return _error(400, exc.errors(include_url=False, include_input=False, include_context=False))

    seen: set[str] = set()
    cards: dict[str, tuple[int, int, int, int]] = {}
    for card_id, n, g, s, d in payload.cards:
        if not card_id.strip():
            return _error(400, "cardId must not be empty")
        if card_id in seen:
            return _error(400, f"Duplicate cardId {card_id!r}")
        seen.add(card_id)
        if n + g + s + d > 0:  # zero-count rows are "not owned": never stored
            cards[card_id] = (n, g, s, d)
    if not cards:
        # An empty collection is what a failed or premature read looks like. Refuse it.
        return _error(400, "Collection contains no owned cards")

    content_hash = canonical_hash(cards)
    if payload.content_hash and payload.content_hash.lower() != content_hash:
        logger.warning("Client contentHash differs from the server's (client %s, server %s)",
                       payload.content_hash, content_hash)
    unique_cards = len(cards)
    total_copies = sum(sum(v) for v in cards.values())
    boosters = _normalize_boosters(payload.boosters)
    boosters_json = json.dumps(boosters) if boosters is not None else None
    key = (token.discord_id, payload.region, payload.account_id.key)

    async with get_db() as conn:
        async with conn.transaction():
            new_id = await conn.fetchval(
                """
                INSERT INTO player_collections (
                    discord_id, region, account_id, battletag, captured_at, game_build,
                    schema_version, content_hash, unique_cards, total_copies, boosters
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb)
                ON CONFLICT (discord_id, region, account_id) DO NOTHING
                RETURNING id
                """,
                *key, payload.battle_tag, payload.captured_at, payload.game_build,
                payload.schema_version, content_hash, unique_cards, total_copies, boosters_json,
            )
            if new_id is not None:
                await _upsert_cards(conn, new_id, cards, list(cards))
                result = "stored"
            else:
                existing = await conn.fetchrow(
                    """
                    SELECT id, captured_at, content_hash, boosters, unique_cards, total_copies
                    FROM player_collections
                    WHERE discord_id = $1 AND region = $2 AND account_id = $3
                    FOR UPDATE
                    """,
                    *key,
                )
                if payload.captured_at < existing["captured_at"]:
                    # A queued older snapshot arriving late must never overwrite newer data.
                    return CollectionResponse(
                        status="ok", result="stale", uniqueCards=existing["unique_cards"],
                        totalCopies=existing["total_copies"], contentHash=existing["content_hash"],
                    )
                stored_boosters = json.loads(existing["boosters"]) if existing["boosters"] else None
                unchanged = existing["content_hash"] == content_hash and stored_boosters == boosters
                if not unchanged:
                    await _apply_diff(conn, existing["id"], cards)
                await conn.execute(
                    """
                    UPDATE player_collections SET
                        battletag = COALESCE($2, battletag), captured_at = $3, received_at = now(),
                        game_build = COALESCE($4, game_build), schema_version = $5,
                        content_hash = $6, unique_cards = $7, total_copies = $8, boosters = $9::jsonb
                    WHERE id = $1
                    """,
                    existing["id"], payload.battle_tag, payload.captured_at, payload.game_build,
                    payload.schema_version, content_hash, unique_cards, total_copies, boosters_json,
                )
                result = "unchanged" if unchanged else "stored"

    return CollectionResponse(
        status="ok", result=result, uniqueCards=unique_cards, totalCopies=total_copies,
        contentHash=content_hash,
    )


async def _upsert_cards(conn, collection_id: int, cards: dict, card_ids: list[str]) -> None:
    if not card_ids:
        return
    await conn.execute(
        """
        INSERT INTO player_collection_cards (collection_id, card_id, normal, golden, signature, diamond)
        SELECT $1, t.card_id, t.n, t.g, t.s, t.d
        FROM unnest($2::text[], $3::smallint[], $4::smallint[], $5::smallint[], $6::smallint[])
             AS t(card_id, n, g, s, d)
        ON CONFLICT (collection_id, card_id) DO UPDATE SET
            normal = EXCLUDED.normal, golden = EXCLUDED.golden,
            signature = EXCLUDED.signature, diamond = EXCLUDED.diamond
        """,
        collection_id, card_ids,
        [cards[c][0] for c in card_ids], [cards[c][1] for c in card_ids],
        [cards[c][2] for c in card_ids], [cards[c][3] for c in card_ids],
    )


async def _apply_diff(conn, collection_id: int, cards: dict) -> None:
    """Write only the rows that differ from what is stored: a pack opening touches ~5 rows,
    not the whole collection (avoids dead tuples/WAL churn from delete-and-reinsert)."""
    rows = await conn.fetch(
        "SELECT card_id, normal, golden, signature, diamond FROM player_collection_cards "
        "WHERE collection_id = $1", collection_id)
    stored = {r["card_id"]: (r["normal"], r["golden"], r["signature"], r["diamond"]) for r in rows}
    changed = [c for c, v in cards.items() if stored.get(c) != v]
    removed = [c for c in stored if c not in cards]
    await _upsert_cards(conn, collection_id, cards, changed)
    if removed:
        await conn.execute(
            "DELETE FROM player_collection_cards WHERE collection_id = $1 AND card_id = ANY($2::text[])",
            collection_id, removed)


@router.get("/state", response_model=CollectionState)
async def collection_state(
    region: str = Query(min_length=1),
    accountId: str = Query(pattern=_ACCOUNT_ID_PATTERN),
    token: TokenRecord = Depends(get_current_token),
):
    async with get_db() as conn:
        row = await conn.fetchrow(
            """
            SELECT content_hash, captured_at, unique_cards, total_copies FROM player_collections
            WHERE discord_id = $1 AND region = $2 AND account_id = $3
            """,
            token.discord_id, region.strip().upper(), accountId,
        )
    if row is None:
        return _error(404, "No collection stored for this account")
    return CollectionState(
        contentHash=row["content_hash"], capturedAt=row["captured_at"],
        uniqueCards=row["unique_cards"], totalCopies=row["total_copies"],
    )


@router.delete("")
async def delete_collection(
    region: str = Query(min_length=1),
    accountId: str = Query(pattern=_ACCOUNT_ID_PATTERN),
    token: TokenRecord = Depends(get_current_token),
):
    async with get_db() as conn:
        deleted = await conn.fetchval(
            """
            WITH d AS (
                DELETE FROM player_collections
                WHERE discord_id = $1 AND region = $2 AND account_id = $3 RETURNING 1
            ) SELECT count(*) FROM d
            """,
            token.discord_id, region.strip().upper(), accountId,
        )
    return {"status": "ok", "deleted": bool(deleted)}
