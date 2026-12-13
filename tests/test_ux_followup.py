"""Вторая проверка классической сборки: команды, реальные callback и смена состояния между ними."""
import asyncio
from types import SimpleNamespace

import pytest
from aiogram.methods import AnswerCallbackQuery, AnswerInlineQuery, EditMessageReplyMarkup, SendMediaGroup

from mmrbot import bot as handlers
from mmrbot import inline, mmr_pad
from mmrbot.ids import STEAMID64_BASE
from mmrbot.keyboards import confirm_remove, players_picker
from mmrbot.storage import Storage
from scripts.chat_preview import CHAT, MATCH, demo
from tests.test_mmr_pad import BOT, GROUP, ME, T0, OfflineBot


@pytest.fixture
def setup(tmp_path):
    mmr_pad._entries.clear()
    storage = Storage(str(tmp_path / "tests.sqlite"))
    storage.get_or_create_chat(-42)
    p = storage.add_player(-42, 15, "Mirage", 5100, T0, T0)
    storage.link_user(-42, p.id, 7)
    api = OfflineBot()
    api.dp["storage"] = storage
    api.dp["od"] = None
    yield api, storage, p
    mmr_pad._entries.clear()
    asyncio.run(api.session.close())


def buttons(message):
    return [b for row in message.reply_markup.inline_keyboard for b in row]


def actions(message):
    data = [b.callback_data for b in buttons(message) if b.callback_data]
    assert all(len(key.encode()) <= 64 for key in data)
    return data


async def press(api, data, markup):
    await api.feed(callback_query={
        "id": f"cb{len(api.calls)}", "chat_instance": "local", "from": ME, "data": data,
        "message": {"message_id": 100, "date": T0, "from": BOT, "chat": GROUP,
                    "text": "Подтверждение", "reply_markup": markup},
    })


@pytest.mark.parametrize("action", ["/setmmr", "m:setmmr", "m:menu"])
def test_reopening_picker_invalidates_previous_input(setup, action):
    api, db, p = setup

    async def run():
        await api.command("/setmmr @Mirage")
        assert "Ранее задано: 5100" in api.last().text
        await api.digits("5300")
        save = api.key("save")
        if action.startswith("/"):
            await api.command(action)
        else:
            await api.press(action)
        await api.press(save)
        assert "закрыт" in api.last(AnswerCallbackQuery).text
        assert db.get_player_by_id(p.id).anchor_mmr == 5100
        assert not mmr_pad._entries

    asyncio.run(run())


def test_mmr_another_editor_same_timestamp_cannot_lose_update(setup):
    api, db, p = setup

    async def run():
        await api.command("/setmmr Mirage")
        await api.digits("5300")
        save = api.key("save")
        db.set_player_anchor(p.id, 5480, p.anchor_ts)
        await api.press(save)
        assert db.get_player_by_id(p.id).anchor_mmr == 5480
        assert "не сохранён" in api.last().text and "m:setmmr" in actions(api.last())
        await api.press("m:setmmr")
        await api.press("pp:setmmr:15")
        assert "Ранее задано: 5480" in api.last().text

    asyncio.run(run())


def test_exact_nickname_with_number_does_not_change_someone_elses_mmr(setup):
    api, db, p = setup
    other = db.add_player(-42, 16, "Mirage 2", 0, T0, T0)
    asyncio.run(api.command("/setmmr Mirage 2"))
    assert "Ранее задано: 0" in api.last().text
    assert db.get_player_by_id(p.id).anchor_mmr == 5100
    assert next(iter(mmr_pad._entries.values())).player_id == other.id
    asyncio.run(api.command("/setmmr @Mirage 2 5400"))
    assert db.get_player_by_id(other.id).anchor_mmr == 5400


def test_timeout_offers_a_new_picker_without_saving(setup):
    api, db, p = setup

    async def run():
        await api.press("pp:setmmr:15")
        await api.digits("5300")
        next(iter(mmr_pad._entries.values())).until = 0
        await api.press(api.key("save"))
        assert "истекло" in api.last().text and "m:setmmr" in actions(api.last())
        assert db.get_player_by_id(p.id).anchor_mmr == 5100
        assert not mmr_pad._entries

    asyncio.run(run())


def test_delete_confirmation_bound_to_original_player(setup):
    api, db, p = setup

    async def run():
        await api.command("/remove Mirage")
        confirm = api.last()
        old = actions(confirm)[0]
        assert old == f"pp:rmyes:15:{p.id}"
        db.remove_player(-42, "Mirage")
        new = db.add_player(-42, 15, "Mirage", 4990, T0, T0)
        db.link_user(-42, new.id, 7)
        await press(api, old, confirm.reply_markup)
        assert "отменено" in api.last().text and db.get_player_by_id(new.id)
        await api.command("/remove Mirage")
        new_button = actions(api.last())[0]
        assert new_button != old
        await press(api, new_button, api.last().reply_markup)
        assert db.get_player_by_id(new.id) is None

    asyncio.run(run())


def test_legacy_delete_button_refreshes_confirmation(setup):
    api, db, p = setup
    asyncio.run(press(api, "pp:rmyes:15", confirm_remove(15)))
    assert db.get_player_by_id(p.id) and f"pp:rmyes:15:{p.id}" in actions(api.last())


def test_stale_button_cannot_override_new_keyboard(setup):
    api, db, p = setup
    asyncio.run(press(api, f"pp:rmyes:15:{p.id}", confirm_remove(30, 999)))
    assert db.get_player_by_id(p.id)
    assert "обновлён" in api.last(AnswerCallbackQuery).text


@pytest.mark.parametrize("command", ["/me", "/list", "/player", "/setmmr", "/matches"])
def test_empty_chat_exposes_only_working_actions(setup, command):
    api, db, _ = setup
    db.remove_player(-42, "Mirage")
    asyncio.run(api.command(command))
    assert set(actions(api.last())) == {"m:add", "m:find", "m:menu", "x:close"}


def test_long_player_picker_names_are_distinguishable():
    party = [SimpleNamespace(account_id=i, display_name=f"Одинаковое начало имени {i}")
             for i in (1100000001, 2100000001)]
    labels = [b.text for b in players_picker(party, "player").inline_keyboard[0]]
    assert labels[0] != labels[1] and all(len(name) <= 19 for name in labels)
    assert labels[1].endswith(str(party[1].account_id))


@pytest.mark.parametrize("text", ["15", str(STEAMID64_BASE + 15), "https://www.dotabuff.com/players/15",
                                  "https://stratz.com/players/15/matches", "https://opendota.com/players/15",
                                  f"https://steamcommunity.com/profiles/{STEAMID64_BASE + 15}"])
def test_inline_search_links_are_local_and_scoped(setup, text):
    api, db, _ = setup
    db.add_player(-42, 33, "15", None, T0, T0)
    asyncio.run(api.feed(inline_query={"id": "query", "from": ME, "query": text, "offset": ""}))
    answer = api.last(AnswerInlineQuery)
    assert answer.results[0].id == "p:15" and answer.is_personal
    assert inline.visible_players(db, 7, text, {-1222}) == []
    assert inline.visible_players(db, 9999, text) == []


def test_inline_search_miss_opens_hint_in_private_chat(setup):
    api, _, _ = setup

    async def run():
        await api.feed(inline_query={"id": "query", "from": ME, "query": "свободный ник", "offset": ""})
        result = api.last(AnswerInlineQuery)
        assert not result.results and result.button.start_parameter == "inline"
        await api.command("/start inline", chat={"id": 7, "type": "private"})
        page = api.last()
        assert "/me" in page.text and "m:me" not in actions(page)
        first, second = buttons(page)[:2]
        assert first.switch_inline_query_current_chat == "" and second.switch_inline_query == ""
        await api.press("m:inline")
        assert {"m:me", "m:find", "m:player"} <= set(actions(api.last()))

    asyncio.run(run())


def test_inline_one_failed_group_keeps_other_profiles(setup, monkeypatch):
    api, db, _ = setup
    db.get_or_create_chat(-9)
    new = db.add_player(-9, 22, "Other", None, T0, T0)
    db.link_user(-9, new.id, 7)
    original = inline.service.gather_summaries

    async def unstable(storage, od, chat_id, **kw):
        if chat_id == -42:
            raise ValueError("повреждённая запись")
        return await original(storage, od, chat_id, **kw)

    monkeypatch.setattr(inline.service, "gather_summaries", unstable)
    asyncio.run(api.feed(inline_query={"id": "q", "from": ME, "query": "", "offset": ""}))
    assert [r.id for r in api.last(AnswerInlineQuery).results] == ["p:22"]


@pytest.mark.parametrize("text_only", [False, True])
def test_history_not_shifted_to_another_game_during_click(text_only):
    async def run():
        async with demo() as (api, db):
            chat_id = CHAT["id"]
            db.set_chat_prefer_text(chat_id, text_only)
            await api.command("/matches Nova")
            previous = api.outbox[-1]
            initial = next(k for k in actions(previous) if k.startswith("ml:1001:0:"))
            p = db.get_player_by_account_id(chat_id, 1001)
            db.add_matches(p.id, [dict(match_id=MATCH + 1, start_time=api.provider.now - 2, hero_id=1,
                                       player_slot=0, radiant_win=True, lobby_type=7, duration=120,
                                       kills=1, deaths=1, assists=1)])
            await api.press("mv:1001:0:1", previous)
            changed = api.outbox[-1]
            assert changed.message_id == previous.message_id
            assert "Список обновился" in (changed.text if text_only else changed.caption)
            assert not api.provider.calls and initial not in actions(changed)
            refresh = next(k for k in actions(changed) if k.startswith("ml:1001:0:"))
            await api.press(refresh, changed)
            assert "Список обновился" not in (api.outbox[-1].text or api.outbox[-1].caption)
            await api.press("mv:1001:0:2")
            assert set(api.provider.calls) == {MATCH}
            assert not any(isinstance(method, SendMediaGroup) for method in api.log)
            if text_only:
                assert not api.photos
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["missing", "error"])
def test_text_button_remains_available_after_failure(failure, monkeypatch):
    async def run():
        async with demo() as (api, _):
            await api.command("/player Nova")
            message = api.outbox[-1]
            key = "tx:player:1001"
            assert key in actions(message)

            async def broken(*args, **kwargs):
                if failure == "error":
                    raise RuntimeError("таймаут")
                return None

            async def recovered(*args, **kwargs):
                return "Статистика игрока"

            monkeypatch.setitem(handlers.TEXT_VIEWS, "player", broken)
            await api.press(key, message)
            assert not any(isinstance(m, EditMessageReplyMarkup) for m in api.log)
            monkeypatch.setitem(handlers.TEXT_VIEWS, "player", recovered)
            await api.press(key, message)
            edits = [m for m in api.log if isinstance(m, EditMessageReplyMarkup)]
            assert len(edits) == 1 and key not in actions(edits[0])
            assert api.outbox[-1].text == "Статистика игрока"
    asyncio.run(run())


def test_refresh_on_open_history_match_keeps_the_selection():
    async def run():
        async with demo() as (api, db):
            await api.command("/matches Nova")
            await api.press("mv:1001:0:1")
            selected = api.outbox[-1]
            refresh = next(key for key in actions(selected) if key.startswith("ml:1001:0:"))
            await api.press(refresh)
            assert str(MATCH) in api.outbox[-1].caption
            assert "ml:1001:0" in actions(api.outbox[-1])
            assert api.outbox[-1].message_id == selected.message_id
            db.add_matches(db.get_player_by_account_id(CHAT["id"], 1001).id, [
                dict(match_id=MATCH + 1, start_time=api.provider.now - 1, hero_id=1, player_slot=0,
                     radiant_win=True, lobby_type=7, duration=131, kills=2, deaths=0, assists=4)])
            await api.press(refresh)
            assert "Список обновился" in api.outbox[-1].caption
            assert (MATCH + 1) not in api.provider.calls
    asyncio.run(run())


@pytest.mark.parametrize("command", ["/remove Пропал", "/me Пропал", "/roles Пропал", "/heroes Пропал",
                                        "/player Пропал", "/matches Пропал", "/matchups Пропал"])
def test_unknown_player_buttons_lead_to_roster_and_lookup(setup, command):
    api, _, _ = setup
    asyncio.run(api.command(command))
    assert {"m:list", "m:find", "m:menu"} <= set(actions(api.last()))


def test_same_card_text_request_while_loading_sends_one_result(monkeypatch):
    async def run():
        async with demo() as (api, _):
            await api.command("/player Nova")
            original = api.outbox[-1]
            key = "tx:player:1001"
            started, resume = asyncio.Event(), asyncio.Event()

            async def pending(*args):
                started.set()
                await resume.wait()
                return "Статистика игрока"

            monkeypatch.setitem(handlers.TEXT_VIEWS, "player", pending)
            task = asyncio.create_task(api.press(key, original))
            await asyncio.wait_for(started.wait(), timeout=2)
            try:
                await asyncio.wait_for(api.press(key, original), timeout=2)
            finally:
                resume.set()
                await task
            assert len([m for m in api.outbox if m.text == "Статистика игрока"]) == 1
            assert len([m for m in api.log if isinstance(m, EditMessageReplyMarkup)]) == 1
    asyncio.run(run())


def test_service_match_without_od_can_use_purchase_times(monkeypatch):
    from io import BytesIO
    from PIL import Image
    from mmrbot import service

    player = {"hero_id": 80, "account_id": 42, "is_radiant": True, "bear_items": [1, 116],
              "purchases": {1: 400, 116: 1700, 609: 1450, 108: 2050}}
    match = {"match_id": 37, "players": [player]}
    monkeypatch.setattr(service.hero_icons, "shared", lambda: None)
    monkeypatch.setattr(service.item_icons, "shared", lambda: None)
    image = service._render_match_png(match, {42: "Медведь"}, 42, "UTC", None, od=None)
    with Image.open(BytesIO(image)) as photo:
        assert photo.format == "JPEG" and photo.width == 1840
        photo.verify()
    assert player["bear_item_times"] == [400, 1700]
    assert player["shard_time"] == 1450 and player["scepter_time"] == 2050
    assert "purchases" not in player
