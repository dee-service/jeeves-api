"""PUT/GET/DELETE /API/collection: storing, diffing, staleness, auth, limits, gzip."""
import gzip
import json
from datetime import timedelta

import pytest

from conftest import T0
from decktrackerAPI import collection_api
from decktrackerAPI.config import settings

HEADERS_JSON = {"Content-Type": "application/json"}
ACCOUNT = "123-456"
HDR = "SELECT * FROM player_collections"
CARDS = ("SELECT card_id, normal, golden, signature, diamond FROM player_collection_cards "
         "ORDER BY card_id")


def coll(*, cards=None, minutes=0, drop=(), **overrides):
    body = {
        "schemaVersion": 1,
        "capturedAt": (T0 + timedelta(minutes=minutes)).isoformat(),
        "region": "EU",
        "accountId": {"hi": 123, "lo": 456},
        "battleTag": "Player#1",
        "gameBuild": 12345,
        "cards": cards if cards is not None else [
            ["CS2_029", 2, 0, 0, 0], ["EX1_116", 1, 1, 0, 0], ["CORE_EX1_001", 0, 0, 1, 1]],
        "boosters": [{"id": 1, "count": 3}],
    }
    body.update(overrides)
    for key in drop:
        body.pop(key, None)
    return body


def put(api, headers, body=None, **kw):
    return api.http.put("/API/collection", json=body if body is not None else coll(**kw), headers=headers)


def rows(api):
    return [tuple(r.values()) for r in api.fetch(CARDS)]


def test_first_upload_stores_header_and_cards(api, user):
    r = put(api, user)
    assert r.status_code == 200
    j = r.json()
    assert (j["status"], j["result"], j["uniqueCards"], j["totalCopies"]) == ("ok", "stored", 3, 6)
    (h,) = api.fetch(HDR)
    assert (h["discord_id"], h["region"], h["account_id"], h["battletag"]) == ("d", "EU", ACCOUNT, "Player#1")
    assert (h["unique_cards"], h["total_copies"], h["game_build"], h["schema_version"]) == (3, 6, 12345, 1)
    assert json.loads(h["boosters"]) == [{"id": 1, "count": 3}]
    assert h["content_hash"] == j["contentHash"]
    assert rows(api) == [("CORE_EX1_001", 0, 0, 1, 1), ("CS2_029", 2, 0, 0, 0), ("EX1_116", 1, 1, 0, 0)]


def test_same_content_is_unchanged_and_refreshes_header(api, user):
    put(api, user)
    r = put(api, user, minutes=5, battleTag="Renamed#9")
    assert r.json()["result"] == "unchanged"
    (h,) = api.fetch(HDR)
    assert h["battletag"] == "Renamed#9" and h["captured_at"] == T0 + timedelta(minutes=5)
    assert len(rows(api)) == 3


def test_diff_changes_added_and_removed_cards_only(api, user):
    put(api, user)
    xmin = {r["card_id"]: r["x"] for r in api.fetch("SELECT card_id, xmin::text AS x FROM player_collection_cards")}
    new_cards = [["CS2_029", 2, 0, 0, 0],      # untouched
                 ["EX1_116", 2, 1, 0, 0],      # one more normal copy
                 ["NEW_001", 1, 0, 0, 0]]      # added; CORE_EX1_001 removed
    r = put(api, user, minutes=1, cards=new_cards)
    assert r.json()["result"] == "stored"
    assert rows(api) == [("CS2_029", 2, 0, 0, 0), ("EX1_116", 2, 1, 0, 0), ("NEW_001", 1, 0, 0, 0)]
    after = {r["card_id"]: r["x"] for r in api.fetch("SELECT card_id, xmin::text AS x FROM player_collection_cards")}
    assert after["CS2_029"] == xmin["CS2_029"]  # not rewritten
    assert after["EX1_116"] != xmin["EX1_116"]
    (h,) = api.fetch(HDR)
    assert (h["unique_cards"], h["total_copies"]) == (3, 6)


def test_booster_change_alone_is_stored(api, user):
    put(api, user)
    r = put(api, user, minutes=1, boosters=[{"id": 1, "count": 2}, {"id": 7, "count": 1}])
    assert r.json()["result"] == "stored"
    assert json.loads(api.fetch(HDR)[0]["boosters"]) == [{"id": 1, "count": 2}, {"id": 7, "count": 1}]


def test_stale_snapshot_is_ignored(api, user):
    put(api, user, minutes=10, cards=[["A", 1, 0, 0, 0]])
    r = put(api, user, minutes=5, cards=[["B", 4, 0, 0, 0]])
    assert r.status_code == 200 and r.json()["result"] == "stale"
    assert rows(api) == [("A", 1, 0, 0, 0)]
    assert api.fetch(HDR)[0]["captured_at"] == T0 + timedelta(minutes=10)


def test_zero_count_rows_are_not_stored(api, user):
    r = put(api, user, cards=[["A", 1, 0, 0, 0], ["B", 0, 0, 0, 0]])
    assert r.json()["uniqueCards"] == 1
    assert rows(api) == [("A", 1, 0, 0, 0)]


def test_card_that_drops_to_zero_is_removed(api, user):
    put(api, user, cards=[["A", 1, 0, 0, 0], ["B", 1, 0, 0, 0]])
    put(api, user, minutes=1, cards=[["A", 1, 0, 0, 0], ["B", 0, 0, 0, 0]])
    assert rows(api) == [("A", 1, 0, 0, 0)]


@pytest.mark.parametrize("bad", [
    {"cards": []},
    {"cards": [["A", 0, 0, 0, 0]]},                       # nothing owned: looks like a failed read
    {"cards": [["A", 1, 0, 0, 0], ["A", 2, 0, 0, 0]]},    # duplicate cardId
    {"cards": [["", 1, 0, 0, 0]]},
    {"cards": [["A", 1, 0, 0]]},                          # wrong tuple length
    {"cards": [["A", -1, 0, 0, 0]]},
    {"cards": [["A", 40000, 0, 0, 0]]},
    {"cards": "nope"},
    {"drop": ("cards",)},
    {"drop": ("accountId",)},
    {"accountId": {"hi": -1, "lo": 1}},
    {"capturedAt": "2026-11-27T10:00:00"},                # no UTC offset
    {"capturedAt": "yesterday"},
    {"drop": ("region",)},
    {"region": "  "},
    {"drop": ("schemaVersion",)},
])
def test_malformed_payload_is_400_and_stores_nothing(api, user, bad):
    r = put(api, user, **bad)
    assert r.status_code == 400 and r.json()["status"] == "error"
    assert api.fetch(HDR) == []


def test_malformed_json_is_400(api, user):
    r = api.http.put("/API/collection", content=b"{not json", headers={**user, **HEADERS_JSON})
    assert r.status_code == 400


def test_battletag_optional_and_kept_when_later_missing(api, user):
    put(api, user, drop=("battleTag",))
    assert api.fetch(HDR)[0]["battletag"] is None
    put(api, user, minutes=1, battleTag="Player#1")
    put(api, user, minutes=2, battleTag="  ")  # unreadable tag must not erase the known one
    assert api.fetch(HDR)[0]["battletag"] == "Player#1"


def test_region_is_normalised(api, user):
    put(api, user, region=" us ")
    assert api.fetch(HDR)[0]["region"] == "US"


def test_server_hash_matches_canonical_and_client_mismatch_is_tolerated(api, user):
    cards = {"A": (1, 0, 0, 0), "B": (0, 2, 0, 0)}
    r = put(api, user, cards=[["B", 0, 2, 0, 0], ["A", 1, 0, 0, 0]], contentHash="deadbeef")
    assert r.status_code == 200
    assert r.json()["contentHash"] == collection_api.canonical_hash(cards)


def test_canonical_hash_is_order_independent_and_stable():
    # Pinned so the C# client can be checked against the same value.
    h = collection_api.canonical_hash({"B": (0, 2, 0, 0), "A": (1, 0, 0, 0)})
    assert h == collection_api.canonical_hash({"A": (1, 0, 0, 0), "B": (0, 2, 0, 0)})
    import hashlib
    assert h == hashlib.sha256(b"A,1,0,0,0\nB,0,2,0,0\n").hexdigest()


# ---- ownership / isolation ------------------------------------------------------------------

def test_accounts_and_regions_are_separate_collections(api, user):
    put(api, user, cards=[["A", 1, 0, 0, 0]])
    put(api, user, cards=[["B", 1, 0, 0, 0]], accountId={"hi": 9, "lo": 9})
    put(api, user, cards=[["C", 1, 0, 0, 0]], region="US")
    assert len(api.fetch(HDR)) == 3
    assert [r[0] for r in rows(api)] == ["A", "B", "C"]


def test_two_users_do_not_overwrite_each_other(api, user):
    other = api.add_user_token("other-token", discord_id="someone-else")
    put(api, user, cards=[["A", 1, 0, 0, 0]])
    put(api, other, cards=[["B", 3, 0, 0, 0]])
    got = {r["discord_id"]: r["total_copies"] for r in api.fetch(HDR)}
    assert got == {"d": 1, "someone-else": 3}


def test_rotated_token_keeps_the_same_collection(api, user):
    put(api, user, cards=[["A", 1, 0, 0, 0]])
    rotated = api.add_user_token("rotated-token", discord_id="d")  # /hdttoken issues a new token
    r = put(api, rotated, minutes=1, cards=[["A", 2, 0, 0, 0]])
    assert r.json()["result"] == "stored"
    assert len(api.fetch(HDR)) == 1 and api.fetch(HDR)[0]["total_copies"] == 2


# ---- auth -----------------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic x"}])
def test_requires_valid_token(api, user, headers):
    assert api.http.put("/API/collection", json=coll(), headers=headers).status_code == 401
    assert api.fetch(HDR) == []


def test_revoked_token_is_rejected(api):
    revoked = api.add_user_token("gone", revoked=True)
    assert put(api, revoked).status_code == 401


def test_read_app_token_cannot_upload(api, app_tok):
    assert put(api, app_tok).status_code == 401


# ---- transport ------------------------------------------------------------------------------

def test_gzip_body_is_accepted(api, user):
    raw = gzip.compress(json.dumps(coll()).encode())
    r = api.http.put("/API/collection", content=raw,
                     headers={**user, **HEADERS_JSON, "Content-Encoding": "gzip"})
    assert r.status_code == 200 and r.json()["result"] == "stored"


def test_bad_gzip_is_400(api, user):
    r = api.http.put("/API/collection", content=b"not gzip at all",
                     headers={**user, **HEADERS_JSON, "Content-Encoding": "gzip"})
    assert r.status_code == 400


def test_unsupported_encoding_is_400(api, user):
    r = api.http.put("/API/collection", content=json.dumps(coll()).encode(),
                     headers={**user, **HEADERS_JSON, "Content-Encoding": "br"})
    assert r.status_code == 400


def test_oversized_body_is_413(api, user):
    settings.collection_max_body_bytes = 200
    assert put(api, user).status_code == 413


def test_gzip_bomb_is_413(api, user):
    settings.collection_max_body_bytes = 10_000
    bomb = gzip.compress(b" " * 5_000_000)
    assert len(bomb) < 10_000
    r = api.http.put("/API/collection", content=bomb,
                     headers={**user, **HEADERS_JSON, "Content-Encoding": "gzip"})
    assert r.status_code == 413


def test_full_size_collection_roundtrip(api, user):
    cards = [[f"CARD_{i:05d}", i % 3, i % 2, 0, 0] for i in range(1, 8001)]
    r = put(api, user, cards=cards)
    assert r.status_code == 200 and r.json()["uniqueCards"] == len({c[0] for c in cards if sum(c[1:])})
    assert api.fetch("SELECT count(*) AS n FROM player_collection_cards")[0]["n"] == r.json()["uniqueCards"]


# ---- rate limit -----------------------------------------------------------------------------

def test_upload_interval_limit(api, user):
    settings.collection_min_interval_seconds = 30
    assert put(api, user).status_code == 200
    r = put(api, user, minutes=1)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    other = api.add_user_token("t2", discord_id="x")
    assert put(api, other).status_code == 200            # limit is per token
    assert api.http.put("/API/collection", json=coll(), headers={}).status_code == 401  # auth before limit


# ---- state / delete -------------------------------------------------------------------------

def test_state_returns_stored_hash(api, user):
    assert api.get(f"/API/collection/state?region=EU&accountId={ACCOUNT}", user).status_code == 404
    j = put(api, user).json()
    r = api.get(f"/API/collection/state?region=eu&accountId={ACCOUNT}", user)
    assert r.status_code == 200
    s = r.json()
    assert (s["contentHash"], s["uniqueCards"], s["totalCopies"]) == (j["contentHash"], 3, 6)


def test_state_is_scoped_to_the_caller(api, user):
    put(api, user)
    other = api.add_user_token("t2", discord_id="x")
    assert api.get(f"/API/collection/state?region=EU&accountId={ACCOUNT}", other).status_code == 404


@pytest.mark.parametrize("qs", ["region=EU&accountId=abc", "region=EU", "accountId=1-2", "region=EU&accountId=1_2"])
def test_state_and_delete_validate_query(api, user, qs):
    assert api.get(f"/API/collection/state?{qs}", user).status_code == 400
    assert api.http.delete(f"/API/collection?{qs}", headers=user).status_code == 400


def test_state_requires_token(api):
    assert api.get(f"/API/collection/state?region=EU&accountId={ACCOUNT}").status_code == 401


def test_delete_removes_header_and_cards_for_the_caller_only(api, user):
    other = api.add_user_token("t2", discord_id="x")
    put(api, user)
    put(api, other, cards=[["Z", 1, 0, 0, 0]])
    r = api.http.delete(f"/API/collection?region=EU&accountId={ACCOUNT}", headers=user)
    assert r.status_code == 200 and r.json() == {"status": "ok", "deleted": True}
    assert [h["discord_id"] for h in api.fetch(HDR)] == ["x"]
    assert rows(api) == [("Z", 1, 0, 0, 0)]
    again = api.http.delete(f"/API/collection?region=EU&accountId={ACCOUNT}", headers=user)
    assert again.json() == {"status": "ok", "deleted": False}


def test_delete_requires_token(api):
    assert api.http.delete(f"/API/collection?region=EU&accountId={ACCOUNT}").status_code == 401
