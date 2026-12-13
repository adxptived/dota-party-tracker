"""При сужении ALLOWED_CHATS должны остановиться и фоновые обращения, не только команды."""
from unittest.mock import AsyncMock
import asyncio

import pytest

from mmrbot import config, scheduler
from mmrbot.storage import Storage


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "party.db")
    existing = Storage(path)
    for chat in (1, 2, 3):
        existing.get_or_create_chat(chat)
        p = existing.add_player(chat, 100 + chat, f"Имя{chat}", 5000, 0, 0)
        existing.link_user(chat, p.id, 7)
        existing.start_season(chat, 0, 7)
        existing.add_matches(p.id, [{
            "match_id": 79000001 + chat, "start_time": 1000, "hero_id": 10, "radiant_win": True,
            "lobby_type": 7, "player_slot": 0, "kills": 1, "deaths": 2, "assists": 3,
        }])
    existing.set_chat_active(3, False)
    return Storage(path, allowed_chats={2, 3})


def test_old_chat_not_in_status_queues_or_inline(db):
    assert {chat.chat_id for chat in db.list_chats()} == {2}
    assert {chat.chat_id for chat in db.list_chats(include_inactive=True)} == {2, 3}
    assert db.user_chats(7) == [2]
    assert len(db.player_update_times()) == 1
    assert db.backlog_counts(0) == {"details": 1, "stratz": 1}
    assert {s.chat_id for s in db.due_seasons(8 * 86400)} == {2}
    # Изменение списка не деактивирует групповой чат и не уничтожает его данные.
    reopened = Storage(db.db_path)
    assert reopened.user_chats(7) == [1, 2]
    assert reopened.backlog_counts(0) == {"details": 2, "stratz": 2}
    assert len(reopened.get_matches(reopened.list_players(1)[0].id)) == 1


def test_scheduler_never_calls_provider_for_disallowed_chats(db, monkeypatch):
    requested = []

    def detect(storage, od, chat, *args):
        requested.append(chat.chat_id)
        return []

    monkeypatch.setattr(scheduler, "detect_new_games", detect)

    async def run():
        plan = scheduler.setup_scheduler(AsyncMock(), db, None)
        job = next(job for job in plan.get_jobs() if job.func.__name__ == "game_watch")
        await job.func()

    asyncio.run(run())
    assert requested == [2]


@pytest.mark.parametrize("value", ["0", str(1 << 70), "-" + str(1 << 70)])
def test_out_of_range_ids_do_not_reach_sqlite(value):
    with pytest.raises(RuntimeError):
        config._chat_ids(value)
    with pytest.raises(RuntimeError):
        config._user_ids(value)


@pytest.mark.parametrize("value", ["inf", "-inf", "nan"])
def test_nonfinite_refresh_budget_uses_default(monkeypatch, value):
    monkeypatch.setenv("COMMAND_REFRESH_WAIT", value)
    assert config._float_env("COMMAND_REFRESH_WAIT", 4.0) == 4.0
