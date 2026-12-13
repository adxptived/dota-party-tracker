"""Проверяем содержимое реальных запросов aiogram, а не только высоту картинки или вызов сервиса."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageMedia, SendMediaGroup, SendMessage, SendPhoto
import pytest

from aiogram.types import InlineKeyboardButton

from mmrbot import delivery, scheduler, service
from mmrbot.boards import ImageBoard
from mmrbot.keyboards import match_photo_buttons
from scripts.chat_preview import CHAT, COMMANDS, MATCH, demo


def _sent(bot, kind):
    return [m for m in bot.log if isinstance(m, kind)]


def _buttons(message):
    return [button.callback_data for row in message.reply_markup.inline_keyboard for button in row
            if button.callback_data]


def _check_delivery(bot, *, keyboard=True):
    assert not _sent(bot, SendMediaGroup)
    photo, = _sent(bot, SendPhoto)
    assert photo.caption and bool(photo.reply_markup) is keyboard
    if keyboard:
        assert not any(k.startswith("ms:") for k in _buttons(photo))
    message, = [m for m in bot.outbox if m.photo]
    size = message.photo[-1]
    assert size.height + size.width <= 10_000 and max(size.height, size.width) <= min(size.height, size.width) * 20


@pytest.mark.parametrize(("action", "render"), [
    ("match", "render_match_image"),
    ("compare", "render_compare_image"),
    ("profile", "render_player_image"),
    ("history", "render_match_list_image"),
])
def test_from_command_to_one_complete_photo(action, render):
    async def scenario():
        expected = []
        original = getattr(service, render)

        def record(*args, **kwargs):
            expected.append(original(*args, **kwargs))
            return expected[-1]

        async with demo() as (bot, _):
            with patch.object(service, render, side_effect=record) as drawing:
                await bot.command(COMMANDS[action])
            _check_delivery(bot)
            assert [data for data, _ in bot.photos] == expected and drawing.call_count == 1
            args = drawing.call_args.args
            if action == "match":
                assert len(args[0]["players"]) == 10 and args[5]  # иконки предметов
            if action == "history":
                assert len(args[2]) == 10
            if action == "profile":
                assert args[0]["series"] and args[0]["recent"]
            if action == "compare":
                assert len(args[0]) == 5
            mid = bot.outbox[-1].message_id
            await bot.press("x:close")
            assert _sent(bot, DeleteMessage)[-1].message_id == mid
    asyncio.run(scenario())


def test_history_opens_full_match_and_returns_in_place():
    async def scenario():
        async with demo() as (bot, _):
            await bot.command(COMMANDS["history"])
            menu = bot.outbox[-1]
            mv = "mv:1001:0:1"
            assert len([key for key in _buttons(menu) if key.startswith("mv:")]) == 10
            await bot.press(mv, menu)
            picked = bot.outbox[-1]
            assert "ml:1001:0" in _buttons(picked) and str(MATCH) in picked.caption
            assert f"tx:match:{MATCH}:1001" in _buttons(picked)
            assert not any(k.startswith("ms:") for k in _buttons(picked))
            requests = tuple(bot.provider.calls)
            await bot.press(mv, picked)  # уже открытый номер
            assert len(bot.photos) == 2 and tuple(bot.provider.calls) == requests
            assert _sent(bot, AnswerCallbackQuery)[-1].text == "Уже показано."
            await bot.press("ml:1001:0", picked)
            assert "1–10" in bot.outbox[-1].caption
            await bot.press("ml:1001:10")
            assert "11–20" in bot.outbox[-1].caption
            assert len(_sent(bot, SendPhoto)) == 1
            assert [m.message_id for m in _sent(bot, EditMessageMedia)] == [menu.message_id] * 3
            assert not _sent(bot, SendMediaGroup)
    asyncio.run(scenario())


def test_active_press_blocks_duplicate_before_provider_fetch():
    async def scenario():
        async with demo() as (bot, _):
            await bot.command("/menu")
            menu = bot.outbox[-1]
            start, resume = asyncio.Event(), asyncio.Event()

            async def wait_first(method):
                if isinstance(method, SendPhoto) and not start.is_set():
                    start.set()
                    await resume.wait()

            bot.on_request = wait_first
            data = f"mx:{MATCH}"
            first = asyncio.create_task(bot.press(data, menu))
            await asyncio.wait_for(start.wait(), 10)
            try:
                await bot.press(data, menu)
                assert _sent(bot, AnswerCallbackQuery)[-1].text == "Уже отправляю."
            finally:
                resume.set()
                await first
            assert len(bot.photos) == 1
    asyncio.run(scenario())


def test_legacy_match_view_and_lookup_both_use_full_card():
    async def scenario():
        async with demo() as (bot, _):
            await bot.command(f"/find матч {MATCH}")
            _check_delivery(bot)
            old = match_photo_buttons(MATCH, 1001)
            old.inline_keyboard.append([InlineKeyboardButton(text="Подробнее", callback_data=f"ms:{MATCH}:1001:1")])
            source = bot.outbox[-1].model_copy(update={"reply_markup": old})
            await bot.press(f"ms:{MATCH}:1001:1", source)
            assert len(bot.photos) == 2 and len(_sent(bot, EditMessageMedia)) == 1
            assert not any(key.startswith("ms:") for key in _buttons(bot.outbox[-1]))
            await bot.command("/find игрок 1001")
            assert len(bot.photos) == 3 and len(_sent(bot, SendPhoto)) == 2
    asyncio.run(scenario())


def test_text_preference_does_not_render_hidden_photos():
    async def scenario():
        async with demo() as (bot, storage):
            storage.set_chat_prefer_text(CHAT["id"], True)
            for cmd in COMMANDS.values():
                await bot.command(cmd)
            assert not bot.photos and len(_sent(bot, SendMessage)) == 4
    asyncio.run(scenario())


def test_rejected_photo_falls_back_to_text_and_can_be_requested_again():
    async def scenario():
        async with demo() as (bot, _):
            async def reject(method):
                if isinstance(method, SendPhoto):
                    raise TelegramBadRequest(method=method, message="PHOTO_INVALID_DIMENSIONS")

            bot.on_request = reject
            await bot.command(COMMANDS["profile"])
            assert len(_sent(bot, SendPhoto)) == 1 and not bot.photos
            fallback = _sent(bot, SendMessage)[-1]
            assert "Nova" in fallback.text and not any(b.startswith("tx:") for b in _buttons(fallback))
            bot.on_request = None
            await bot.command(COMMANDS["profile"])
            assert len(bot.photos) == 1
    asyncio.run(scenario())


def test_expired_file_id_uploads_new_file_once():
    async def scenario():
        async with demo() as (bot, _):
            await bot.command(COMMANDS["compare"])

            async def reject_stale(method):
                if isinstance(method, SendPhoto) and isinstance(method.photo, str):
                    raise TelegramBadRequest(method=method, message="wrong file identifier")
            bot.on_request = reject_stale
            await bot.command(COMMANDS["compare"])
            assert len(bot.photos) == 2 and len(_sent(bot, SendPhoto)) == 3
            assert bot.photos[0][0] == bot.photos[1][0]
            assert not isinstance(bot.photos[-1][1].photo, str)
    asyncio.run(scenario())


def test_429_retries_one_rejected_photo_with_caption_and_controls():
    async def scenario():
        async with demo() as (bot, _):
            async def flood(method):
                if isinstance(method, SendPhoto) and len(_sent(bot, SendPhoto)) == 1:
                    raise TelegramRetryAfter(method=method, message="retry later", retry_after=1)

            bot.on_request = flood
            with patch.object(delivery, "asyncio", SimpleNamespace(sleep=AsyncMock())) as clock:
                await bot.command(COMMANDS["compare"])
            clock.sleep.assert_awaited_once_with(1.25)
            first, retry = _sent(bot, SendPhoto)
            assert first.photo.data == retry.photo.data and first.caption == retry.caption
            assert first.reply_markup == retry.reply_markup and len(bot.photos) == 1
            assert not _sent(bot, SendMessage)
    asyncio.run(scenario())


def test_long_flood_wait_does_not_immediately_send_text_or_retry_by_file():
    async def scenario():
        async with demo() as (bot, _):
            await bot.command(COMMANDS["compare"])

            async def flood(method):
                if isinstance(method, SendPhoto):
                    raise TelegramRetryAfter(method=method, message="retry later", retry_after=35)
            bot.on_request = flood
            with pytest.raises(TelegramRetryAfter):
                await bot.command(COMMANDS["compare"])
            assert len(_sent(bot, SendPhoto)) == 2 and not _sent(bot, SendMessage)
            assert isinstance(_sent(bot, SendPhoto)[-1].photo, str)
    asyncio.run(scenario())


@pytest.mark.parametrize(("wait", "attempts"), [(2, 3), (31, 1)])
def test_retry_budget_is_bounded(wait, attempts):
    callback = AsyncMock(side_effect=TelegramRetryAfter(method=None, message="retry", retry_after=wait))
    with patch.object(delivery, "asyncio", SimpleNamespace(sleep=AsyncMock())) as clock:
        with pytest.raises(TelegramRetryAfter):
            asyncio.run(delivery.send_interactive(callback))
    assert callback.await_count == attempts
    assert [c.args[0] for c in clock.sleep.await_args_list] == [wait + .25] * (attempts - 1)


@pytest.mark.parametrize("cmd", ["/stats", "/stats неделя", "/contest", "/records", "/together",
                                "/heroes", "/heroes Nova", "/heroes Anti-Mage", "/roles Nova", "/matchups"])
def test_secondary_routes_send_one_card(cmd):
    async def scenario():
        async with demo() as (bot, _):
            await bot.command(cmd)
            assert bot.photos
            _check_delivery(bot)
    asyncio.run(scenario())


def test_daily_scheduler_commits_after_one_photo():
    async def scenario():
        async with demo() as (bot, storage):
            chat = storage.get_or_create_chat(CHAT["id"])

            async def check(method):
                if isinstance(method, SendPhoto):
                    assert storage.get_or_create_chat(CHAT["id"]).last_digest_date is None

            bot.on_request = check
            await scheduler.send_digest(bot, storage, bot.provider, chat, "2026-12-12")
            _check_delivery(bot, keyboard=False)
            assert storage.get_or_create_chat(CHAT["id"]).last_digest_date == "2026-12-12"
    asyncio.run(scenario())


def test_failed_background_message_not_marked_as_delivered():
    async def scenario():
        async with demo() as (bot, storage):
            async def offline(method):
                if isinstance(method, SendPhoto):
                    raise RuntimeError("offline")
            bot.on_request = offline
            chat = storage.get_or_create_chat(CHAT["id"])
            await scheduler.send_digest(bot, storage, bot.provider, chat, "2026-12-12")
            assert storage.get_or_create_chat(CHAT["id"]).last_digest_date is None
            assert not bot.photos and not _sent(bot, SendMessage)
    asyncio.run(scenario())


def test_retime_edits_one_original_message_preserving_known_timings_and_buttons():
    async def scenario():
        ed = AsyncMock()
        event = {"rows": [{"items": [1], "item_times": [5]}, {"items": [3], "item_times": []},
                          {"items": [4], "shard_time": 111}]}
        pending = [scheduler.PendingRetime(1, 98, event, 50, markup="panel")]

        async def build(event, tz):
            assert event["rows"][0]["item_times"] == [5]
            assert event["rows"][2]["shard_time"] == 111
            if not event["rows"][1]["item_times"]:
                event["rows"][1]["item_times"] = [400]
            else:
                event["rows"][2]["item_times"] = [500]
            return ImageBoard("x", b"full", "caption")

        await scheduler.retime_alerts(SimpleNamespace(edit_message_media=ed), pending, build, 60)
        assert pending and ed.await_count == 1
        await scheduler.retime_alerts(SimpleNamespace(edit_message_media=ed), pending, build, 65)
        assert not pending and ed.await_count == 2
        for call in ed.await_args_list:
            kw = call.kwargs
            assert kw["message_id"] == 98 and kw["media"].media.data == b"full"
            assert kw["media"].caption == "caption" and kw["reply_markup"] == "panel"
    asyncio.run(scenario())


def test_large_graph_switches_axes_by_replacing_one_card():
    async def scenario():
        async with demo() as (bot, storage):
            now = bot.provider.now
            for i in range(11):
                name = f"{i:02d}" + "W" * 30
                player = storage.add_player(CHAT["id"], 2222 + i, name, 3000, now - 3600, now - 3600)
                storage.add_matches(player.id, [
                    dict(match_id=MATCH + j, player_slot=1, radiant_win=(i + j) % 2 == 0,
                         start_time=now - j * 100, hero_id=2, kills=2, deaths=4, assists=5, lobby_type=7)
                    for j in (1, 2, 3)])
                storage.touch_player(player.id, now, deep=True)
            await bot.command("/graph")
            _check_delivery(bot)
            assert "g:week:n" in _buttons(bot.outbox[-1])
            await bot.press("g:week:n")
            assert len(bot.photos) == 2 and "g:week" in _buttons(bot.outbox[-1])
            assert len(_sent(bot, EditMessageMedia)) == len(_sent(bot, SendPhoto)) == 1
            assert bot.outbox[-2].message_id == bot.outbox[-1].message_id
    asyncio.run(scenario())


def test_inline_result_uses_complete_original_profile_including_graph():
    from mmrbot import inline
    from scripts.chat_preview import ME

    async def scenario():
        async with demo() as (_, storage), asyncio.timeout(10):
            png = []

            async def upload(data, caption):
                png.append(data)
                return "file"

            with (patch.dict(inline._file_ids, clear=True),
                  patch.object(service, "render_player_image", wraps=service.render_player_image) as picture):
                result = await inline.build_results(storage, ME["id"], "Nova", upload)
            assert picture.call_count == 1 and picture.call_args.args[0]["series"]
            assert len(png) == len(result) == 1 and png[0].startswith(b"\x89PNG")
            assert result[0].photo_file_id == "file"
    asyncio.run(scenario())


def test_missing_side_timestamp_and_winner_do_not_block_render_or_invent_a_result():
    async def scenario():
        async with demo() as (bot, storage):
            bot.provider.match.update(start_time=None, radiant_win=None, duration=None,
                                      players=[None, {"name": "Seen", "account_id": 1001, "hero_id": 7},
                                               {"name": "Anon", "hero_id": 19}])
            board = await service.match_board(storage, bot.provider, CHAT["id"], None, MATCH, bot.provider)
            assert board.png and board.png.startswith(b"\xff\xd8\xff") and "Anon" in board.text
            for forbidden in ("01.01 00:00", "Победа", "Поражение", "Победитель: Dire", "0/0/0"):
                assert forbidden not in board.text and forbidden not in board.caption
    asyncio.run(scenario())


def test_physical_item_slots_and_original_purchase_times_survive_database(tmp_path):
    from mmrbot import items, opendota, tracker
    from mmrbot.storage import Storage

    store = Storage(str(tmp_path / "slots.sqlite"))
    store.get_or_create_chat(1)
    account = store.add_player(1, 12, "Test", None, 0, 0)
    raw = {"item_0": 63, "item_2": 1, "item_5": 116, "additional_units": [
        {"unitname": "bear", "item_1": 1, "item_4": 116, "item_neutral": 888}]}
    build = opendota._player_build(raw)
    assert build["items"] == [63, 1, 116]
    build.update(account_id=account.account_id, item_times=[106, 320, 519], bear_item_times=[240, 1282])
    tracker.persist_builds(store, MATCH, [build])
    row = {"account_id": account.account_id}
    tracker.restore_builds(store, MATCH, [row])
    expanded = items.with_slots(row)
    assert expanded["items"] == [63, None, 1, None, None, 116]
    assert expanded["item_times"] == [106, None, 320, None, None, 519]
    assert expanded["bear_items"] == [None, 1, None, None, 116, None]
    assert expanded["bear_item_times"] == [None, 240, None, None, 1282, None]
    assert expanded["bear_neutral"] == 888
    assert row["items"] == build["items"]


def test_partially_enriched_match_does_not_hide_items_for_other_nine_players():
    from mmrbot import tracker

    class OD:
        def get_match_builds(self, key):
            return {1: {"items": [1], "item_times": [None]},
                    2: {"items": [1, 63, 116], "item_times": [42], "bear_neutral": 780}}

    a = {"hero_id": 1, "items": [1], "item_times": [64]}
    b = {"hero_id": 2, "purchases": {1: 999, 63: 363, 116: 701}}
    tracker.enrich_match_builds(OD(), {"match_id": 2, "players": [a, b]})
    assert a["item_times"] == [64] and b["item_times"] == [42, 363, 701]
    assert b["bear_neutral"] == 780


def test_multi_player_alert_sends_one_photo_with_all_double_buttons():
    from mmrbot.keyboards import alert_buttons
    from scripts.render_samples import sample_alert

    async def scenario():
        async with demo() as (bot, storage):
            event = sample_alert()
            for i, row in enumerate(event["rows"]):
                row.update(account_id=1001 + i, avatar=None, items=[1, 116], item_times=[None, None])
            markup = alert_buttons(MATCH, [(row["account_id"], row["name"], False) for row in event["rows"]])
            board = await service.alert_board(event, "UTC", storage=storage)
            receipt = await scheduler.send_board(bot, CHAT["id"], board, markup)
            _check_delivery(bot)
            assert receipt.message_id == bot.outbox[-1].message_id
            assert "mx:" + str(MATCH) in _buttons(bot.outbox[-1])
            assert len([k for k in _buttons(bot.outbox[-1]) if k.startswith("dd:")]) == 3
    asyncio.run(scenario())
