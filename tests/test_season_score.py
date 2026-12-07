"""GET /API/season-score: the bot's /glb list (player_season_score + player_rank_log), without a guild filter."""
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc)
TODAY = NOW.replace(hour=0, minute=0, second=0, microsecond=0)  # fixed points inside / before today's UTC day
LAST_MONTH = NOW - timedelta(days=40)


@pytest.fixture()
def glb(api):
    """EU/standard: current season 10 (3 players), previous season 9 (1 player). Rank seen today for 10."""
    sql = api.db
    sql(lambda c: c.execute(
        "INSERT INTO ldb_current_entries VALUES ('EU','standard',10,1,'x',$1), ('US','standard',10,1,'y',$1)", NOW))
    for key, score, days in [("alice#1", 300.5, 7), ("bob#2", 900, 7), ("carl#3", 300.5, 7)]:
        sql(lambda c, k=key, s=score, d=days: c.execute(
            "INSERT INTO player_season_score VALUES ($1,'EU','standard',10,$2,$3)", k, s, d))
    sql(lambda c: c.execute("INSERT INTO player_season_score VALUES ('alice#1','EU','standard',9,111,30)"))
    sql(lambda c: c.execute("INSERT INTO player_season_score VALUES ('us#1','US','standard',10,5,7)"))
    sql(lambda c: c.execute("INSERT INTO user_battletags VALUES ('d1','EU','Alice#1'), ('d2','EU','Bob#2')"))
    sql(lambda c: c.execute(
        "INSERT INTO player_rank_log VALUES ('bob#2','EU','standard',10,1500,$1), ('bob#2','EU','standard',10,1400,$2),"
        "('alice#1','EU','standard',10,99,$3), ('alice#1','EU','standard',9,77,$3)",
        TODAY + timedelta(minutes=1), TODAY + timedelta(minutes=2), TODAY - timedelta(hours=1)))
    sql(lambda c: c.execute("INSERT INTO player_daily_dps VALUES ('alice#1','EU','standard',9,$1,1)",
                            LAST_MONTH.strftime("%Y-%m-%d")))
    return api.add_app_token()


def get(api, tok, query=""):
    r = api.get(f"/API/season-score?region=EU{query}", tok)
    assert r.status_code == 200, r.text
    return r.json()


def test_current_season_list(api, glb):
    body = get(api, glb)
    assert (body["seasonId"], body["total"], body["days"], body["format"]) == (10, 3, 7, "Standard")
    assert [(i["position"], i["battleTag"]) for i in body["items"]] == [(1, "Bob#2"), (2, "Alice#1"), (3, "carl#3")]
    # registered tags show their registered spelling; unregistered ones the stored key
    bob = body["items"][0]
    assert (bob["seasonScore"], bob["daysCounted"], bob["region"]) == (900, 7, "EU")
    assert bob["legendRank"] == 1400  # the last observation of today's UTC day
    assert body["items"][1]["legendRank"] is None  # alice was only seen yesterday


def test_previous_season_and_explicit_number(api, glb):
    prev = get(api, glb, "&season=previous")
    assert prev["seasonId"] == 9 and prev["total"] == 1 and prev["items"][0]["seasonScore"] == 111
    assert prev["items"][0]["legendRank"] == 77  # last observed day of that season
    assert prev["days"] in (28, 29, 30, 31)  # days in the month of the last daily record
    assert get(api, glb, "&season=9")["items"] == prev["items"]


def test_paging_and_ties(api, glb):
    pages = [get(api, glb, f"&limit=2&offset={o}") for o in (0, 2)]
    assert [len(p["items"]) for p in pages] == [2, 1]
    assert [i["position"] for p in pages for i in p["items"]] == [1, 2, 3]
    assert [i["battleTag"] for p in pages for i in p["items"]][1:] == ["Alice#1", "carl#3"]  # tie: name order


def test_filters_and_errors(api, glb):
    assert api.get("/API/season-score?region=us", glb).json()["items"][0]["battleTag"] == "us#1"
    assert api.get("/API/season-score?region=EU&format=Wild", glb).status_code == 404  # no wild data
    assert api.get("/API/season-score?region=EU&season=99", glb).status_code == 404
    for q in ["", "?region=EU&season=old", "?region=EU&format=Twist", "?region=EU&limit=0"]:
        assert api.get(f"/API/season-score{q}", glb).status_code == 400


def test_guild_filter_keeps_only_its_registered_members(api, glb):
    # d1 = Alice#1, d2 = Bob#2 (registered); guild 111 has Alice (and an unregistered id), guild 222 has both
    api.db(lambda c: c.execute(
        "INSERT INTO guild_members VALUES (111,'d1'), (111,'d9'), (222,'d1'), (222,'d2')"))
    g1 = get(api, glb, "&guild=111")
    assert [(i["position"], i["battleTag"]) for i in g1["items"]] == [(1, "Alice#1")]
    assert g1["total"] == 1
    assert g1["items"][0]["legendRank"] is None  # alice was only seen yesterday
    g2 = get(api, glb, "&guild=222&limit=1&offset=1")
    assert g2["total"] == 2 and [(i["position"], i["battleTag"]) for i in g2["items"]] == [(2, "Alice#1")]
    prev = get(api, glb, "&guild=111&season=previous")
    assert [i["battleTag"] for i in prev["items"]] == ["Alice#1"]
    assert len(get(api, glb)["items"]) == 3  # no guild: everyone


def test_unknown_or_empty_guild_is_404_and_bad_id_400(api, glb):
    assert api.get("/API/season-score?region=EU&guild=999", glb).status_code == 404
    assert api.get("/API/season-score?region=EU&guild=abc", glb).status_code == 400


def test_requires_read_scope(api, glb):
    assert api.get("/API/season-score?region=EU").status_code == 401
    assert api.get("/API/season-score?region=EU", api.add_app_token("n", scopes=())).status_code == 403
    assert api.get("/API/season-score?region=EU", api.add_user_token()).status_code == 403
