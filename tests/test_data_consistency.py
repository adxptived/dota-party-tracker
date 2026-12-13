"""Вторая проверка слоя данных: конкуренция опросов, запоздавшие ответы и восстановления из SQLite."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from mmrbot import tracker
from mmrbot.health import ProviderHealth, ProviderUnavailable
from mmrbot.opendota import OpenDota
from mmrbot.steam import parse_in_dota
from mmrbot.storage import Storage
from mmrbot.stratz import Stratz
from tests.test_provider_resilience import Queue, Reply, game, st_player

NOW = 1_780_000_000


@pytest.fixture
def roster(tmp_path):
    store = Storage(str(tmp_path / "local.db"))
    store.get_or_create_chat(1)
    return store, store.add_player(1, 42, "Тест", 3000, NOW - 5000, NOW - 5000)


@pytest.mark.parametrize("mark", [False, True])
def test_new_game_inserted_between_scan_and_cleanup_is_kept(roster, monkeypatch, mark):
    store, player = roster
    store.add_matches(player.id, [game(100), game(101, start_time=NOW - 600)])
    store.touch_player(player.id, NOW)
    read = store.get_unnotified_matches

    def snapshot(*args):
        rows = read(*args)
        store.add_matches(player.id, [game(102, start_time=NOW - 150)])
        return rows

    monkeypatch.setattr(store, "get_unnotified_matches", snapshot)
    chat = store.get_or_create_chat(1)
    first = tracker.detect_new_games(store, None, chat, NOW, mark=mark)
    assert [event["match_id"] for event in first] == [101]
    if not mark:
        assert [m["match_id"] for m in read(player.id, 0)] == [101, 102]
        store.mark_notified_matches(first[0]["pending"])
    assert [m["match_id"] for m in read(player.id, 0)] == [102]
    assert [e["match_id"] for e in tracker.detect_new_games(store, None, chat, NOW)] == [102]
    assert read(player.id, 0) == []


@pytest.mark.parametrize("provider", ["stratz", "opendota"])
def test_overlapping_enrichment_from_two_chats_runs_once(roster, provider):
    store, player = roster
    store.get_or_create_chat(2)
    other = store.add_player(2, 42, "Второй чат", None, 0, 0)
    store.add_matches(player.id, [game(100)])
    started, release = threading.Event(), threading.Event()
    calls = []

    class Slow:
        def respond(self, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                started.set()
                assert release.wait(5)
            return {}

        get_matches = get_match_player_stats = respond

    client = Slow()

    def run(p):
        if provider == "stratz":
            return tracker._enrich_from_stratz(store, client, p, now=NOW)
        return tracker._enrich_from_opendota(store, client, p, 3, since_ts=0)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run, player)
        try:
            assert started.wait(5)
            second = run(other)
        finally:
            release.set()
        assert first.result(timeout=5) == 1
    assert second == 0 and len(calls) == 1
    field = "stratz_tries" if provider == "stratz" else "enrich_tries"
    assert store.get_match(player.id, 100)[field] == 1


def test_batch_uses_previous_exact_plus_value_without_another_poll(roster, monkeypatch):
    store, player = roster
    store.add_matches(player.id, [game(101, start_time=NOW - 600), game(102, start_time=NOW - 300)])
    payload = {"data": {"m0": {"id": 102, "players": [st_player(dotaPlusHeroXp=None)]},
                        "m1": {"id": 101, "players": [st_player(dotaPlusHeroXp=7000)]}}}
    st = Stratz("fake", session=Queue(Reply(payload)), min_interval=0)
    statements = []
    old = store._conn

    def traced():
        conn = old()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(store, "_conn", traced)
    assert tracker._enrich_from_stratz(store, st, player, now=NOW) == 2
    row = store.get_match(player.id, 102)
    assert (row["plus_est"], row["plus_xp"], row["stratz_tries"]) == (1, 7000, 1)
    assert statements.count("COMMIT") == 1


def test_out_of_order_profile_requests_cannot_revert_rank_or_privacy(roster):
    store, player = roster
    store.set_player_rank(player.id, 80, 1000, NOW, fh_unavailable=True)
    store.set_player_rank(player.id, 53, None, NOW - 1, fh_unavailable=False)
    after = store.get_player_by_id(player.id)
    assert (after.last_rank_tier, after.last_leaderboard_rank, after.profile_ts, after.fh_unavailable) == (
        80, 1000, NOW, True)
    tracker._store_profile(store, player, {}, NOW + 10)
    assert store.get_player_by_id(player.id).last_rank_tier == 80


@pytest.mark.parametrize("bad", [[], None, 12, "a", {"items": 1}, {"items": [1], "item_times": "12"}])
def test_invalid_build_json_is_skipped_and_can_be_repaired(roster, bad):
    store, _ = roster
    with store._conn() as conn:
        conn.execute("INSERT INTO match_builds(account_id, match_id, build) VALUES (42, 30, ?)", (json.dumps(bad),))
    assert store.get_builds(42, [30]) == {}
    store.save_build(42, 30, {"items": [1], "item_times": [0]})
    assert store.get_build(42, 30)["item_times"] == [0]


def test_new_talents_and_partial_times_do_not_erase_known_timing_or_bear(roster):
    store, _ = roster
    tree = [{"level": 10, "pick": "left"}]
    a = {"items": [1, 2], "item_times": [0, None], "shard_time": 1200, "item_slots": [1, 4],
         "bear_items": [3, 4], "bear_item_times": [None, 31], "neutral_item": 9}
    b = {"items": [1, 2], "item_times": [None, 88], "talents": tree, "bear_items": [3, 4],
         "bear_item_times": [4, None]}
    store.save_build(42, 30, a)
    store.save_build(42, 30, b)
    build = store.get_build(42, 30)
    assert build["talents"] == tree and build["item_times"] == [0, 88]
    assert build["shard_time"] == 1200 and build["neutral_item"] == 9
    assert build["item_slots"] == [1, 4] and build["bear_item_times"] == [4, 31]
    row = {"account_id": 42, "items": [1, 2], "item_times": [51], "bear_items": [3, 4]}
    tracker.restore_builds(store, 30, [row])
    assert row["item_times"] == [51, 88] and row["bear_item_times"] == [4, 31]


def test_unrelated_build_cannot_steal_timings(roster):
    store, _ = roster
    store.save_build(42, 30, {"items": [1], "item_times": [123]})
    store.save_build(42, 30, {"items": [2, 3], "item_times": [456, 789]})
    assert store.get_build(42, 30)["item_times"] == [456, 789]


def test_anonymous_alert_neither_blocks_next_row_nor_gets_another_build():
    event = {"match_id": 7, "rows": [{"items": [1]}, {"account_id": 42}]}

    class OD:
        def get_match_player_stats(self, match_id, account_id):
            assert account_id == 42
            return {"items": [1], "item_times": [None]}

    class SZ:
        def get_match(self, mid):
            return {"players": [{"account_id": None, "purchases": {1: 190}},
                                {"account_id": 42, "purchases": {1: 202}}]}

    tracker.enrich_alert_items(OD(), event, SZ())
    assert event["rows"][0].get("item_times") is None
    assert event["rows"][1]["item_times"] == [202]


def test_player_with_partial_times_uses_matching_inventory_only():
    class Client:
        def get_match_builds(self, mid):
            return {2: {"items": [1, 2], "item_times": [300, 400], "shard_time": 900},
                    3: {"items": [9], "item_times": [999]}}

    rows = [{"hero_id": 2, "items": [1, 2], "item_times": [101, None]},
            {"hero_id": 3, "items": [1], "item_times": [None]}]
    tracker.enrich_match_builds(Client(), {"match_id": 101, "players": rows})
    assert rows[0]["item_times"] == [101, 400] and rows[0]["shard_time"] == 900
    assert rows[1]["items"] == [1] and rows[1]["item_times"] == [None]


def test_stratz_inventory_can_be_dated_during_opendota_failure():
    class Broken:
        def get_match_builds(self, mid):
            raise ProviderUnavailable("local test")

    row = {"hero_id": 80, "bear_items": [1], "purchases": {1: 70}}
    tracker.enrich_match_builds(Broken(), {"match_id": 7, "players": [row]})
    assert row["bear_item_times"] == [70]


@pytest.mark.parametrize("recent", [[game(6)], [game(8), game(9, player_slot=None)], [game(8), game(10, kills="oops")]])
def test_old_or_malformed_recent_feed_gets_a_second_source(roster, recent):
    store, player = roster
    store.add_matches(player.id, [game(8)])
    store.touch_player(player.id, 150, deep=True)
    player = store.get_player_by_id(player.id)
    source = Queue(Reply(recent), Reply([game(9), game(8)]), Reply({"rank_tier": 55}))
    od = OpenDota(session=source, min_interval=0)
    assert tracker.refresh_player(store, od, player, now=300, fast=True) == 1
    assert [r["match_id"] for r in store.get_matches(player.id)] == [8, 9]


@pytest.mark.parametrize("bad", [{"player_slot": 999}, {"match_id": 1 << 70}, {"start_time": 1 << 65},
                                 {"kills": [10]}, {"assists": False}, {"hero_damage": float("inf")}])
def test_malformed_history_cannot_poison_other_rows_or_the_snapshot(roster, bad):
    store, player = roster
    client = OpenDota(session=Queue(Reply([game(7), {**game(8), **bad}])), min_interval=0)
    with pytest.raises(ProviderUnavailable):
        tracker.refresh_player(store, client, player, now=NOW, fast=True)
    assert store.get_player_by_id(player.id).updated_ts is None
    assert [r["match_id"] for r in store.get_matches(player.id)] == [7]


def test_wrong_match_duplicate_account_or_malformed_metric_are_deferred_not_saved():
    rows = [st_player()]
    response = {"data": {"m0": {"id": 5, "players": rows}, "m1": {"id": 2, "players": rows * 2},
                         "m2": {"id": 3, "players": [st_player(goldPerMinute={"bad": 1})]},
                         "m3": {"id": 4, "players": rows}}}
    client = Stratz("test", session=Queue(Reply(response)), min_interval=0)
    result = client.get_matches(42, [1, 2, 3, 4])
    assert set(result) == {4} and result.deferred == {1, 2, 3}


def test_unreliable_timestamps_and_hero_collision_are_not_attributed():
    raw = {"players": [{"hero_id": 8, "item_0": 123}, {"hero_id": 8, "item_0": 42},
                       {"hero_id": 2, "item_0": 17, "purchase_log": [{"key": "aghanims_shard", "time": True}]}]}
    client = OpenDota(session=Queue(Reply(raw)), min_interval=0)
    builds = client.get_match_builds(11)
    assert set(builds) == {2}
    assert builds[2]["shard_time"] is None


def test_provider_quota_does_not_reopen_on_out_of_order_response_before_rollover(monkeypatch):
    od = OpenDota(min_interval=0, session=Queue())
    now = [NOW]
    monkeypatch.setattr("mmrbot.opendota.time.time", lambda: now[0])
    od._note_quota(type("Reply", (), {"headers": {"X-Rate-Limit-Remaining-Day": "799"}})())
    od._note_quota(type("Reply", (), {"headers": {"X-Rate-Limit-Remaining-Day": "810"}})())
    assert not od.background_allowed()
    now[0] += 86400
    assert od.background_allowed()


def test_malformed_game_id_is_unknown_not_an_exit():
    data = {"response": {"players": [
        {"steamid": "76561197960265729", "communityvisibilitystate": 3, "gameid": {"bad": 1}},
        {"steamid": "76561197960265730", "communityvisibilitystate": 3, "gameid": "570"}]}}
    assert parse_in_dota(data, [1, 2]) == {1: None, 2: True}


def test_old_request_cannot_release_another_threads_probe():
    now = [NOW]
    health = ProviderHealth("test", clock=lambda: now[0])
    assert health.allow()
    health.failure()
    now[0] += 61
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(health.allow).result(timeout=5)
        health.release()
        assert not health.available()
        pool.submit(health.success).result(timeout=5)
    assert health.available() and health.status()["state"] == "up"



def test_scheduled_alert_matches_hidden_profile_by_saved_slot_and_uses_warm_cache(roster):
    store, player = roster
    store.add_matches(player.id, [game(10, start_time=NOW - 120, player_slot=129)])
    store.touch_player(player.id, NOW)
    source = Queue(Reply({"match_id": 10, "radiant_score": 11, "dire_score": 13,
                          "players": [{"player_slot": 129, "account_id": None, "hero_id": 2,
                                       "item_0": 42, "last_hits": 500}]}))
    od = OpenDota(min_interval=0, session=source)
    od.get_match(10)
    od.health.limit(90)
    event, = tracker.detect_new_games(store, od, store.get_or_create_chat(1), NOW, mark=False)
    tracker.enrich_alert_items(od, event)
    assert event["rows"][0]["items"] == [42]
    assert event["rows"][0]["last_hits"] == 500
    assert event["score"]["dire"] == 13
    assert len(source.calls) == 1


def test_opendota_cache_reuses_inventory_without_io_when_limited():
    source = Queue(Reply({"match_id": 10, "players": [{"player_slot": 129, "hero_id": 2, "item_0": 42}]}))
    od = OpenDota(min_interval=0, session=source)
    od.get_match(10)
    od.health.limit(90)
    row = {"hero_id": 2, "purchases": {42: 0}}
    tracker.enrich_match_builds(od, {"match_id": 10, "players": [row]})
    assert (row["items"], row["item_times"]) == ([42], [0])
    assert len(source.calls) == 1


def test_ambiguous_account_is_neither_persisted_nor_restored(roster):
    store, _ = roster
    first = {"account_id": 0xFFFFFFFF, "items": [3]}
    second = {"account_id": 0xFFFFFFFF}
    tracker.persist_builds(store, 77, [first])
    tracker.restore_builds(store, 77, [second])
    assert "items" not in second and store.get_build(0xFFFFFFFF, 77) is None


def test_same_inventory_can_merge_concurrent_updates(roster):
    store, _ = roster
    barrier = threading.Barrier(6)

    def save(i):
        times = [None] * 6
        times[i] = i * 60
        barrier.wait(5)
        store.save_build(42, 97, {"items": [1, 2, 3, 4, 5, 6], "item_times": times})

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(save, range(6)))
    assert store.get_build(42, 97)["item_times"] == [0, 60, 120, 180, 240, 300]


def test_warm_page_result_cannot_mutate_shared_account_history(roster):
    store, player = roster
    store.add_matches(player.id, [game(1)])
    store.get_matches(player.id)
    page, _, _ = store.get_ranked_page(player.id, 0, 10)
    page[0]["kills"] = 900
    assert store.get_matches(player.id)[0]["kills"] == 12


def test_single_large_history_cannot_exceed_cache_budget(roster):
    store, player = roster
    store.MATCH_CACHE_ROWS = 2
    store.add_matches(player.id, [game(1), game(2), game(3)])
    assert len(store.get_matches(player.id)) == 3
    assert sum(len(history.rows) for history in store._matches_cache.values()) <= 2
    assert store.get_ranked_page(player.id, 1, 1)[0][0]["match_id"] == 2


def test_partial_benchmarks_do_not_erase_existing_data_or_trust_bad_numbers(roster):
    store, player = roster
    store.add_matches(player.id, [game(30)])
    store.update_match_details(player.id, 30, {"benchmarks": {"gold_per_min": 0.6}}, 0.6)
    source = Queue(Reply({"players": [{"account_id": 42, "gold_per_min": 501,
                                       "hero_damage": {"bad": 1}, "benchmarks": {"gold_per_min": {"pct": "?"}}}]}))
    od = OpenDota(min_interval=0, session=source)
    details = od.get_match_player_stats(30, 42)
    store.update_match_details(player.id, 30, details, None)
    row = store.get_match(player.id, 30)
    assert row["gpm"] == 501 and row["hero_damage"] is None
    assert row["perf_score"] == 0.6 and json.loads(row["bench_json"]) == {"gold_per_min": 0.6}


def test_identity_without_stats_does_not_close_enrichment_queue(roster):
    store, player = roster
    store.add_matches(player.id, [game(30, start_time=NOW - 300)])
    client = OpenDota(min_interval=0, session=Queue(Reply({"players": [{"account_id": 42}]})))
    tracker.backfill_opendota(store, client, now=NOW)
    row = store.get_match(player.id, 30)
    assert row["enriched"] == 0 and row["enrich_tries"] == 1


def test_closed_or_missing_gather_cannot_accept_stale_vote(roster):
    store, _ = roster
    call = store.create_gather(1, NOW, 1, "Игрок", None)
    store.close_gather(call.id)
    assert store.vote_gather(call.id, 2, "Второй", "go", NOW) is None
    assert store.vote_gather(999999, 2, "Второй", "go", NOW) is None
    assert store.gather_votes(call.id) == store.gather_votes(999999) == []


def test_concurrent_season_start_creates_only_one_active_season(roster):
    store, _ = roster
    barrier = threading.Barrier(6)

    def start(number):
        barrier.wait(5)
        return store.start_season(1, NOW + number, 14)

    with ThreadPoolExecutor(max_workers=6) as pool:
        seasons = list(pool.map(start, range(6)))
    assert sum(s is not None for s in seasons) == 1


@pytest.mark.parametrize("api", ["od", "stratz"])
def test_long_retry_after_503_blocks_other_requests_without_sleeping(api, monkeypatch):
    source = Queue(Reply(status=503, after="180"))
    client = OpenDota(min_interval=0, session=source) if api == "od" else Stratz("test", min_interval=0, session=source)
    monkeypatch.setattr("time.sleep", lambda seconds: pytest.fail("must not block worker"))
    with pytest.raises(ProviderUnavailable):
        client.get_match(22)
    assert client.health.remaining() > 170
    with pytest.raises(ProviderUnavailable):
        client.get_match(33)
    assert len(source.calls) == 1


def test_no_party_field_is_not_a_known_solo_game():
    row = st_player()
    row.pop("partyId")
    data = {"m0": {"players": [row]}, "m1": {"players": [st_player(partyId=None)]}}
    client = Stratz("test", session=Queue(Reply({"data": data})), min_interval=0)
    batch = client.get_matches(42, [5, 6])
    assert batch[5]["party_size"] is None and batch[6]["party_size"] == 1


def test_wrong_profile_account_is_not_accepted():
    client = OpenDota(min_interval=0, session=Queue(Reply({"profile": {"account_id": 99, "personaname": "Чужой"}})))
    with pytest.raises(ProviderUnavailable):
        client.get_profile(42)
