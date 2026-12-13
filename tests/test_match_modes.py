"""Контракт классической истории, самостоятельной карточки матча и старых кнопок."""
import asyncio
from unittest.mock import patch

from mmrbot import bot, card_data, service
from mmrbot.keyboards import match_photo_buttons
from tests import test_e2e_commands as telegram
from tests.test_imageboard import PhotoMessage
from tests.test_match_history import _env


def test_history_item_gaps_and_unknown_outcome():
    rows = card_data.match_list_rows([
        {"match_id": 1, "player_slot": 128, "radiant_win": None, "hero_id": 14, "kills": 0, "assists": 2},
        {"match_id": 2, "hero_id": 33}, {"match_id": 3, "hero_id": 5},
    ], 0, 25, builds={1: {"items": [1, 2], "item_slots": [1, 3]}, 2: {"neutral_item": 41},
                      3: {"items": [0, 2, True, None, 5, "x"]}})
    assert rows[0]["items"] == [None, 1, None, 2]
    assert rows[1]["neutral_item"] == 41 and rows[1]["items"] == []
    assert rows[2]["items"] == [None, 2, None, None, 5]
    assert all(row["won"] is None and row["delta"] is None for row in rows)
    text = card_data.match_list_text("Test", rows, 0, 3)
    assert "0/—/2" in text and "💀" not in text and "None" not in text and "🏆" not in text


def test_nulls_and_malformed_history_do_not_hide_valid_zeroes():
    zero, broken = card_data.match_list_rows([
        {"match_id": 1, "kills": 0, "gpm": 0, "duration": 0, "last_hits": 0, "start_time": 0},
        {"match_id": 2, "kills": True, "position": "<x>", "deaths": -2, "gpm": float("nan"),
         "duration": "?", "start_time": 10**25},
    ], 0, 25, builds={1: {"items": 6, "item_slots": [1], "item_times": 5}, 2: "bad"})
    assert zero["extra"] == "0 GPM · 0 крипов" and zero["minutes"] == zero["kills"] == 0
    assert zero["when"] is broken["when"] is None
    assert broken["minutes"] is broken["extra"] is broken["kills"] is broken["deaths"] is None
    assert "items" not in zero and "items" not in broken


def test_history_uses_saved_builds_in_one_query_and_passes_item_icons(tmp_path):
    db, _, _ = _env(telegram, tmp_path)
    saved = {9100000007: {"items": [1, 2], "item_slots": [1, 4], "neutral_item": 41}}

    class Gear:
        def get_many(self, keys):
            return {i: b"demo" for i in keys}
    with (patch.object(db, "get_builds", return_value=saved) as builds,
          patch.object(service.item_icons, "shared", return_value=Gear()),
          patch.object(service, "render_match_list_image", wraps=service.render_match_list_image) as draw):
        page = asyncio.run(service.match_list_board(db, 100, str(telegram.ACC), 0))
    assert builds.call_count == 1 and page[0].png
    assert draw.call_args.args[2][0]["items"] == [None, 1, None, None, 2]
    assert set(draw.call_args.kwargs["item_icons"]) == {1, 2, 41}


def test_stale_toggle_does_not_replace_a_newer_card(tmp_path):
    db, od, sz = _env(telegram, tmp_path)
    cb = telegram.FakeCallback("ms:9100000006:0:1")
    cb.message = PhotoMessage(telegram)
    cb.message.reply_markup = match_photo_buttons(9100000007, None)
    asyncio.run(bot.on_callback(cb, db, od, sz))
    assert not cb.message.media_edits and not sz.full_requests


def test_legacy_toggle_failure_keeps_photo_and_sends_text(tmp_path, monkeypatch):
    db, od, sz = _env(telegram, tmp_path)

    def unavailable(*args, **kw):
        raise RuntimeError("No detailed render")

    monkeypatch.setattr(service, "render_match_image", unavailable)
    cb = telegram.FakeCallback("ms:9100000007:0:1")
    cb.message = PhotoMessage(telegram)
    asyncio.run(bot.on_callback(cb, db, od, sz))
    assert not cb.message.deleted and not cb.message.media_edits
    assert cb.message.sent[0][0] == "text"


def test_sqlite_overflow_id_is_not_a_network_request(tmp_path):
    db, od, sz = _env(telegram, tmp_path)
    board = asyncio.run(service.match_board(db, od, 100, None, 10**50, sz))
    assert board.match_id is None and not sz.full_requests
