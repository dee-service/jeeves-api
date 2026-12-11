# Card collection sync

HSJeeves uploads a player's card collection so the bot can query it (owned copies, available dust, missing
cards). Design and rationale: `HSJeeves/design/collection-sync.md`. This file is the API contract.

The API stores the **current state** per account. It is not a history. Uploads are idempotent snapshots.

## Endpoints

All three use the same per-user key as `POST /API` (`Authorization: Bearer <key>`, the one `/hdttoken` issues).
A missing, wrong or revoked key is `401`.

| Method and path | Purpose |
|---|---|
| `PUT /API/collection` | Upload a full snapshot for one account |
| `GET /API/collection/state?region=EU&accountId=<hi>-<lo>` | Stored `contentHash`, `capturedAt`, counts. `404` if none |
| `DELETE /API/collection?region=EU&accountId=<hi>-<lo>` | Delete the caller's stored collection for that account |

`accountId` in the query is `"<hi>-<lo>"` (decimal), the same value the server derives from the body's `accountId`.
A query that does not match `^\d+-\d+$` is `400`.

## PUT /API/collection

```
PUT /API/collection
Authorization: Bearer <key>
Content-Type: application/json
Content-Encoding: gzip        (optional; recommended, a full collection is about 250 KB of JSON)
```

```json
{
  "schemaVersion": 1,
  "capturedAt": "2026-12-11T15:20:00+01:00",
  "region": "EU",
  "accountId": { "hi": 144115193835963207, "lo": 123456789 },
  "battleTag": "Player#1234",
  "gameBuild": 12345,
  "contentHash": "optional, see below",
  "cards": [
    ["CS2_029", 2, 0, 0, 0],
    ["EX1_116", 1, 1, 0, 0]
  ],
  "boosters": [ { "id": 1, "count": 3 } ]
}
```

| Field | Type | Notes |
|---|---|---|
| `schemaVersion` | int | Required. Currently `1`. Bump when a field changes. Not validated beyond being an int |
| `capturedAt` | ISO-8601 with UTC offset | Required. When the client read the collection. Used to drop stale uploads. A time without an offset is `400` |
| `region` | string | Required. Normalised to upper case (`EU`, `US`, `AP`, ...) like `POST /API` |
| `accountId` | `{hi, lo}` unsigned 64-bit ints | Required. The Battle.net account id. Identifies the account (BattleTags can change) |
| `battleTag` | string or null | Optional. Display only. A blank or missing value never erases a known BattleTag |
| `gameBuild` | int | Optional. Hearthstone build, to trace memory-layout problems |
| `contentHash` | string | Optional. Client's own hash, checked for debugging only. A mismatch is logged, never rejected |
| `cards` | array of `[cardId, normal, golden, signature, diamond]` | Required. Each count is the **number of copies owned** in that version, 0 to 32767. Max 20000 rows |
| `boosters` | array of `{id, count}` or null | Optional. Unopened packs per booster id. `null` or omitted clears the stored value |

Rules:
- `cardId` is the game's string id (for example `CS2_029`), not a dbfId. The server does not validate it against a
  card list, so new cards work before any card database is refreshed.
- Rows where all four counts are 0 are dropped (not owned). Duplicate `cardId`s are `400`.
- A snapshot with **no owned cards** is `400`. That is what a premature or failed memory read looks like, and it must
  never wipe a stored collection.
- Send the **whole** collection every time. A card missing from the upload is removed from the stored collection.

### What the server does

In one transaction, for the key `(discord_id of the token, region, accountId)`:
1. No row yet: insert the header and all cards, result `stored`.
2. `capturedAt` older than the stored one: change nothing, result `stale`. The client should drop that snapshot.
3. Same card content and same boosters as stored: refresh the header only, result `unchanged`.
4. Otherwise write **only the cards that differ** (insert, update, delete) and refresh the header, result `stored`.

The owner is the token's `discord_id`, not the token, so `/hdttoken` rotation keeps the collection.

### Responses

`200`
```json
{ "status": "ok", "result": "stored", "uniqueCards": 3, "totalCopies": 6, "contentHash": "<sha256 hex>" }
```
`result` is `stored`, `unchanged` or `stale`. For `stale`, the counts and hash are those already stored.

| Status | When |
|---|---|
| `400` | Malformed body, invalid fields, empty collection, duplicate `cardId`, bad gzip, unsupported `Content-Encoding`. Body `{"status":"error","detail":...}` like `POST /API` |
| `401` | Missing, wrong or revoked key |
| `413` | Body larger than `COLLECTION_MAX_BODY_BYTES` (default 8 MiB), measured after gzip decompression |
| `429` | Another upload from the same key within `COLLECTION_MIN_INTERVAL_SECONDS` (default 30). Has `Retry-After`. `0` disables |

Auth is checked before the rate limit, so an unauthenticated request is `401`, never `429`.

### contentHash

The server always computes its own hash and returns it. It is the SHA-256 (lowercase hex) of the owned cards, sorted by
`cardId` with ordinal (byte) comparison, each written as the UTF-8 line `cardId,normal,golden,signature,diamond\n`.
Boosters are not part of it. A client that computes the same value can compare it with `GET .../state` and skip an
upload when nothing changed.

Test vector: cards `A=[1,0,0,0]`, `B=[0,2,0,0]` hash `sha256("A,1,0,0,0\nB,0,2,0,0\n")`.

## GET /API/collection/state

`200`
```json
{ "contentHash": "<sha256 hex>", "capturedAt": "2026-12-11T14:20:00+00:00", "uniqueCards": 3, "totalCopies": 6 }
```
`404` when nothing is stored for that account. Another user's collection is never visible (`404`).

## DELETE /API/collection

`200 {"status":"ok","deleted":true}`, or `deleted:false` if nothing was stored. Removes the header and, by cascade, all
card rows. This is the user's way to withdraw their data.

## Tables

Created by `_migrate()` in `decktrackerAPI/db.py`:

- `player_collections`: one row per `(discord_id, region, account_id)` with `battletag`, `captured_at`, `received_at`,
  `game_build`, `schema_version`, `content_hash`, `unique_cards`, `total_copies`, `boosters` (JSONB).
- `player_collection_cards`: one row per owned card, `(collection_id, card_id)` primary key, columns `normal`, `golden`,
  `signature`, `diamond` (copies owned per version).
- `cards`: reference data (`card_id`, `dbf_id`, `name`, `rarity`, `card_set`, `standard`, `collectible`) for dust and
  rarity queries. This API only creates it. **The bot fills it** (from its HearthstoneJSON cache).

Example, disenchantable copies per player (the bot's real query will split by version for dust values):

```sql
SELECT c.rarity, SUM(GREATEST(pc.normal + pc.golden + pc.signature + pc.diamond
                              - CASE c.rarity WHEN 'LEGENDARY' THEN 1 ELSE 2 END, 0)) AS extra_copies
FROM player_collections pcol
JOIN player_collection_cards pc ON pc.collection_id = pcol.id
JOIN cards c USING (card_id)
WHERE pcol.discord_id = $1 AND pcol.region = $2 AND pcol.account_id = $3
GROUP BY c.rarity;
```
