"""Отказоустойчивость API: только локальные ответы и отдельные временные БД."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate

import pytest
import requests

from mmrbot import service, tracker
from mmrbot.health import ProviderHealth, ProviderUnavailable
from mmrbot.opendota import OpenDota, match_from_opendota
from mmrbot.provider_utils import retry_after
from mmrbot.steam import Steam
from mmrbot.storage import Storage
from mmrbot.stratz import Stratz


class Reply:
    def __init__(self, payload=None, status=200, after=None):
        self.payload = payload
        self.status_code = status
        self.headers = {} if after is None else {"Retry-After": after}

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("test", response=self)


class Queue:
    def __init__(self, *results):
        self.replies = list(results)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    post = get


def game(mid, **extra):
    return dict({"match_id": mid, "start_time": mid * 10, "hero_id": 2, "lobby_type": 7, "player_slot": 0,
                 "kills": 12, "deaths": 1, "assists": 2, "radiant_win": True}, **extra)


def st_player(account=42, **extra):
    return dict({"steamAccountId": account, "heroId": 2, "isRadiant": True,
                 "position": "POSITION_3", "dotaPlusHeroXp": 1100, "partyId": None}, **extra)


def st_match(mid):
    return {"id": mid, "players": [st_player(kills=12, deaths=1, assists=2)],
            "didRadiantWin": True, "durationSeconds": 3700, "startDateTime": 1700000000}


@pytest.fixture
def store(tmp_path):
    db = Storage(str(tmp_path / "data.db"))
    db.get_or_create_chat(100)
    db.add_player(100, 42, "Тест", 3000, 0, 0)
    return db


@pytest.mark.parametrize("action", ["refresh", "request_parse"])
@pytest.mark.parametrize("status", [400, 403, 404, 500, 503])
def test_failed_post_is_not_success_or_permanent_cooldown(action, status):
    session = Queue(Reply(status=status), Reply(status=202))
    client = OpenDota(session=session, min_interval=0)
    post = getattr(client, action)
    assert not post(11)
    assert post(11)
    assert not post(11)
    assert len(session.calls) == 2


def test_429_post_pauses_all_endpoints_does_not_consume_slot():
    now = [10.0]
    health = ProviderHealth("OpenDota", clock=lambda: now[0])
    session = Queue(Reply(status=429, after="45"), Reply(status=202))
    client = OpenDota(session=session, min_interval=0, health=health)
    assert not client.request_parse(12)
    assert not client.refresh(42)
    with pytest.raises(ProviderUnavailable):
        client.get_match(12)
    assert health.remaining() == 45 and len(session.calls) == 1
    now[0] += 46
    assert client.request_parse(12)
    assert len(session.calls) == 2


def test_rate_limit_not_cancelled_by_late_success_or_missed_on_probe():
    now = [100.0]
    health = ProviderHealth("test", clock=lambda: now[0])
    health.failure()
    now[0] += 61
    assert health.allow()
    health.limit(90)
    health.success()
    assert not health.allow() and health.remaining() == 90
    now[0] += 91
    assert health.allow()


def test_retry_after_http_date_and_invalid_values(monkeypatch):
    monkeypatch.setattr("mmrbot.provider_utils.time.time", lambda: 1700000000)
    assert retry_after(Reply(after=formatdate(1700000030, usegmt=True))) == 30
    for value in ["nan", "inf", "?", None]:
        assert retry_after(Reply(after=value)) is None


@pytest.mark.parametrize("api", ["od", "stratz"])
def test_cooldown_starts_while_waiting_for_request_slot(api, monkeypatch):
    session = Queue()
    client = OpenDota(session=session) if api == "od" else Stratz("fake", session=session)
    monkeypatch.setattr(client, "_throttle", lambda: client.health.limit(80))
    with pytest.raises(ProviderUnavailable):
        client.get_match(15)
    assert not session.calls


@pytest.mark.parametrize("api", ["od", "stratz"])
def test_concurrent_party_requests_fetch_exactly_one_match(api):
    go = threading.Barrier(6)
    started, release = threading.Event(), threading.Event()
    calls = []

    class Block:
        def get(self, *args, **kwargs):
            calls.append(1)
            started.set()
            assert release.wait(5)
            return Reply({"players": [{"hero_id": 2}]} if api == "od" else {"data": {"match": st_match(15)}})

        post = get

    client = OpenDota(session=Block(), min_interval=0) if api == "od" else Stratz("fake", session=Block(), min_interval=0)

    def load():
        go.wait(timeout=5)
        return client.get_match(15)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = [pool.submit(load) for _ in range(6)]
        assert started.wait(5)
        release.set()
        assert all(f.result(timeout=5)["players"] for f in results)
    assert len(calls) == 1


def test_stratz_empty_match_is_not_cached_and_enrichment_does_not_leak():
    session = Queue(Reply({"data": {"match": {"id": 13, "players": []}}}),
                    Reply({"data": {"match": st_match(13)}}))
    client = Stratz("fake", session=session, min_interval=0)
    assert client.get_match(13) is None
    first = client.get_match(13)
    first["players"][0]["items"] = [120]
    assert "items" not in client.get_match(13)["players"][0]
    assert len(session.calls) == 2


def test_stratz_malformed_rows_or_nonmatching_open_profile_are_not_misattributed():
    anonymous = [{"heroId": 1}, {"heroId": 2}]
    session = Queue(Reply({"data": {"m0": {"players": [st_player(99)]}, "m1": {"players": anonymous},
                                     "m2": {"players": [None]}}}))
    client = Stratz("fake", session=session, min_interval=0)
    result = client.get_matches(42, [10, 11, 12], hints={10: (True, 2)})
    assert result == {} and result.deferred == {12}
    other = Queue(Reply({"players": [{"player_slot": 0, "account_id": 99, "gold_per_min": 500}]}))
    assert OpenDota(session=other, min_interval=0).get_match_player_stats(10, 42, 0) is None


def test_stratz_partial_errors_save_healthy_aliases_without_spending_retries(store):
    player = store.get_player(100, "Тест")
    store.add_matches(player.id, [game(10), game(11), game(12)])
    payload = {"data": {"m0": st_match(12), "m1": None, "m2": None},
               "errors": [{"path": ["m1", "players", 2, "stats"], "message": "temporarily unavailable"}]}
    client = Stratz("fake", session=Queue(Reply(payload)), min_interval=0)
    tracker._enrich_from_stratz(store, client, player, now=600)
    assert store.get_match(player.id, 12)["position"] == 3
    assert store.get_match(player.id, 11)["stratz_tries"] == 0
    assert store.get_match(player.id, 10)["stratz_tries"] == 1  # null без errors — честный промах


def test_stratz_later_rate_limit_keeps_first_chunk_and_stops_other_calls():
    session = Queue(Reply({"data": {"m0": st_match(8)}}), Reply(status=429, after="120"))
    client = Stratz("fake", session=session, min_interval=0, chunk=1)
    result = client.get_matches(42, [8, 8, 7, 6])
    assert set(result) == {8} and result.deferred == {7, 6}
    assert client.health.remaining() > 110
    assert len(session.calls) == 2


def test_stratz_partial_retry_cannot_clear_previous_role(store):
    player = store.get_player(100, "Тест")
    store.add_matches(player.id, [game(8)])
    store.update_match_stratz(player.id, 8, {"role": "CORE", "position": 2, "imp": 14})
    store.update_match_stratz(player.id, 8, {"position": None, "plus_xp": 0, "imp": 0})
    row = store.get_match(player.id, 8)
    assert (row["position"], row["role"], row["imp"], row["plus_xp"]) == (2, "CORE", 0, 0)


def test_history_deduplicates_overlapping_offsets_and_aborts_repeating_page():
    session = Queue(Reply([game(9), game(8)]), Reply([game(8), game(7)]), Reply([game(6)]))
    client = OpenDota(session=session, min_interval=0)
    client.HISTORY_PAGE = 2
    assert [m["match_id"] for m in client.get_matches(42, limit=None)] == [9, 8, 7, 6]
    session.replies = [Reply([game(9), game(8)])] * 2
    with pytest.raises(ProviderUnavailable, match="повторил"):
        client.get_matches(42, limit=None)
    assert len(session.calls) == 5


@pytest.mark.parametrize("bad", [None, {"error": "oops"}, [{"not": "a game"}], [{"match_id": "bad"}]])
def test_broken_history_must_not_advance_checked_time(store, bad):
    player = store.get_player(100, "Тест")
    od = OpenDota(session=Queue(Reply([game(2)]), Reply(bad)), min_interval=0)
    od.HISTORY_PAGE = 1
    with pytest.raises(ProviderUnavailable):
        tracker.refresh_player(store, od, player, now=300, fast=True)
    after = store.get_player(100, "Тест")
    assert after.updated_ts is after.history_ts is after.lineups_ts is None


def test_broken_recent_endpoint_falls_back_to_ranked_history(store):
    player = store.get_player(100, "Тест")
    store.add_matches(player.id, [game(8)])
    store.touch_player(player.id, 150, deep=True)
    player = store.get_player(100, "Тест")
    session = Queue(Reply(status=404), Reply([game(10), game(8)]), Reply({"rank_tier": 55}))
    od = OpenDota(session=session, min_interval=0)
    assert tracker.refresh_player(store, od, player, now=300, fast=True) == 1
    assert store.get_player(100, "Тест").updated_ts == 300
    assert len(session.calls) == 3


def test_explicit_scores_and_full_lineup_win_over_string_length(store):
    player = store.get_player(100, "Тест")
    raw = {"players": [None, {"hero_id": 1, "player_slot": 0}], "radiant_score": 29, "dire_score": 40}
    assert match_from_opendota(raw)["dire_score"] == 40
    store.add_matches(player.id, [game(11, lineup=([101, 102, 103], [110, 111, 112]))])
    store.add_matches(player.id, [game(11, lineup=([1, 2, 3, 4, 5], [6, 7, 8, 9, 10]))])
    assert store.get_lineups(player.id)[11] == ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10))


def test_steam_keeps_good_batch_and_marks_unchecked_unknown():
    reply = Reply({"response": {"players": [{"steamid": "76561197960265729",
                                             "communityvisibilitystate": 3, "gameid": "570"}]}})
    session = Queue(reply, requests.Timeout())
    statuses = Steam("fake", session=session).get_in_dota([1, *range(1, 104)])
    assert statuses[1] is True and statuses[101] is None and statuses[103] is None
    assert len(session.calls) == 2 and len(statuses) == 103


def test_refresh_tasks_share_work_but_keep_per_request_budgets(monkeypatch):
    calls = []

    async def go():
        started, finish = asyncio.Event(), asyncio.Event()

        async def refresh(*args):
            calls.append(args[2])
            started.set()
            await finish.wait()

        monkeypatch.setattr(service, "refresh_only", refresh)
        first = asyncio.create_task(service.refresh_with_budget(None, None, 35, budget=5))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not await service.refresh_with_budget(None, None, 35, budget=0)
        finish.set()
        assert await first
        assert calls == [35]
        assert await service.refresh_with_budget(None, None, 35, budget=5)
        assert calls == [35, 35]

    asyncio.run(go())


def test_numeric_nickname_does_not_redirect_explicit_id_or_vice_versa(store):
    store.add_player(100, 99, "42", 4123, 0, 0)
    first = asyncio.run(service.player_board(store, None, 100, "42", image=False, refresh=False))
    assert "42" in first.text.splitlines()[0] and "Тест" not in first.text.splitlines()[0]
    od = OpenDota(session=Queue(), min_interval=0)
    od.health.limit(10)
    by_id = asyncio.run(service.player_lookup_board(store, od, 100, 42, image=False))
    assert "Тест" in by_id.text and by_id.tracked


def test_explicit_match_by_id_falls_back_to_own_database_during_outage(store):
    player = store.get_player(100, "Тест")
    store.add_matches(player.id, [game(19)])
    board = asyncio.run(service.match_board(store, None, 100, None, 19, image=False))
    assert board.match_id == 19 and board.focus == 42 and "12/1/2" in board.text


def test_ranked_page_handles_large_history_without_loading_every_record(store, monkeypatch):
    player = store.get_player(100, "Тест")
    store.add_matches(player.id, [game(mid) for mid in range(1, 2106)] + [game(9999, lobby_type=0)])
    monkeypatch.setattr(store, "get_matches", lambda *args: pytest.fail("full history scan"))
    _, rows, offset, total = service.player_page(store, 100, "Тест", 99999)
    assert [m["match_id"] for m in rows] == [5, 4, 3, 2, 1]
    assert offset == 2100 and total == 2105
    assert len(service.player_page(store, 100, "Тест", -5)[1]) == 10


def test_lookup_falls_back_to_recent_ranked_only():
    session = Queue(Reply({"profile": {"personaname": "Тест"}}), Reply(status=404),
                    Reply([game(5, lobby_type=0), game(4, gold_per_min=500)]))
    _, matches, recent = service._fetch_lookup(OpenDota(session=session, min_interval=0), 42)
    assert [row["match_id"] for row in matches] == [4]
    assert len(recent) == 2


def test_warmup_does_not_duplicate_empty_match_or_hold_up_image(store, monkeypatch):
    async def test_one_match():
        session = Queue(Reply({}))
        od = OpenDota(session=session, min_interval=0)
        sz = Stratz("fake", session=Queue(Reply({"data": {"match": None}})), min_interval=0)
        board = await service.match_board(store, od, 100, None, 15, sz, image=True)
        assert board.match_id is None and len(session.calls) == 1

    asyncio.run(test_one_match())
    started, finish = threading.Event(), threading.Event()
    seen = []

    class SlowOD:
        def get_match(self, mid):
            started.set()
            assert finish.wait(5)
            return {}

    def draw(match, tracked, focus, tz, icons, od, stratz, storage):
        seen.append(od)
        return b"image"

    monkeypatch.setattr(service, "MATCH_BUILD_WAIT", 0.05)
    monkeypatch.setattr(service, "_render_match_png", draw)

    async def run():
        sz = Stratz("fake", session=Queue(Reply({"data": {"match": st_match(20)}})), min_interval=0)
        try:
            board = await asyncio.wait_for(service.match_board(store, SlowOD(), 100, None, 20, sz, image=True), 2)
            assert started.is_set() and board.png == b"image" and seen == [None]
        finally:
            finish.set()

    asyncio.run(run())


def test_incomplete_ranked_row_does_not_discard_valid_matches_or_advance_timestamp(store):
    player = store.get_player(100, "Тест")
    session = Queue(Reply([game(11), game(12, player_slot=None)]))
    od = OpenDota(session=session, min_interval=0)
    with pytest.raises(ProviderUnavailable):
        tracker.refresh_player(store, od, player, now=300, fast=True)
    assert store.get_player(100, "Тест").updated_ts is None
    assert [row["match_id"] for row in store.get_matches(player.id)] == [11]


def test_duplicate_accounts_in_different_chats_do_not_double_backfill(store):
    player = store.get_player(100, "Тест")
    store.get_or_create_chat(200)
    store.add_player(200, 42, "Ещё", 3000, 0, 0)
    store.add_matches(player.id, [game(3), game(4)])
    session = Queue(Reply({"players": [{"account_id": 42, "player_slot": 0, "gold_per_min": 600}]}))
    od = OpenDota(session=session, min_interval=0)
    assert tracker.backfill_opendota(store, od, per_player=1, now=600) == 1
    assert len(session.calls) == 1


def test_open_dota_match_cache_uses_true_lru_and_survives_outage(store):
    session = Queue(*(Reply({"match_id": mid, "players": [game(mid)]}) for mid in (1, 2, 3)))
    od = OpenDota(session=session, min_interval=0)
    od.MATCH_CACHE_SIZE = 2
    for mid in (1, 2, 1, 3):
        od.get_match(mid)
    assert od.cached_match(2) is None and len(session.calls) == 3
    od.health.limit(45)
    assert asyncio.run(service._opendota_match(od, 1))["match_id"] == 1
    assert len(session.calls) == 3



def test_cached_pages_equal_cold_including_ties_and_invalidate_on_new_game(store):
    player = store.get_player(100, "Тест")
    store.add_matches(player.id, [game(9), game(8, start_time=90), game(7), game(6, lobby_type=0)])
    cold = store.get_ranked_page(player.id, 0, 10)
    store.get_matches(player.id)
    assert store.get_ranked_page(player.id, 0, 10) == cold
    assert cold[2] == 3
    store.add_matches(player.id, [game(10)])
    rows, offset, total = store.get_ranked_page(player.id, 0, 10)
    assert rows[0]["match_id"] == 10 and offset == 0 and total == 4
