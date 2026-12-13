"""Настоящий роутер aiogram + временная SQLite. Вместо Telegram записываем исходящие методы."""
import asyncio
from copy import deepcopy

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import (
    AnswerCallbackQuery, AnswerInlineQuery, DeleteMessage, EditMessageText, SendMessage,
)
from aiogram.types import InlineKeyboardMarkup, Message, Update

from mmrbot import bot as handlers
from mmrbot import mmr_pad
from mmrbot.storage import Storage

GROUP = {"id": -42, "type": "supergroup"}
ME = {"id": 7, "is_bot": False, "first_name": "Alex"}
BOT = {"id": 12, "is_bot": True, "first_name": "Demo", "username": "demo_bot"}
T0 = 1_780_000_000


class OfflineBot(Bot):
    def __init__(self):
        super().__init__("12:offline")
        self.calls = []
        self.dp = Dispatcher()
        self.dp.include_router(deepcopy(handlers.router))

    async def __call__(self, method, **kwargs):
        self.calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            assert method.reply_markup is None or isinstance(method.reply_markup, InlineKeyboardMarkup)
            return Message.model_validate(
                {"message_id": getattr(method, "message_id", 100), "chat": GROUP, "date": T0,
                 "from": BOT, "text": method.text, "reply_markup": method.reply_markup},
                context={"bot": self},
            )
        assert isinstance(method, (DeleteMessage, AnswerCallbackQuery, AnswerInlineQuery)), method
        return True

    def last(self, kind=(SendMessage, EditMessageText)):
        return next(item for item in reversed(self.calls) if isinstance(item, kind))

    def key(self, action):
        buttons = [b for row in self.last().reply_markup.inline_keyboard for b in row]
        assert all(len(b.callback_data.encode()) <= 64 for b in buttons if b.callback_data)
        return next(b.callback_data for b in buttons if b.callback_data and b.callback_data.endswith(f":{action}"))

    async def feed(self, **data):
        update = Update.model_validate({"update_id": len(self.calls) + 1, **data}, context={"bot": self})
        await self.dp.feed_update(self, update)

    async def command(self, text, **kwargs):
        await self.feed(message={"message_id": 5, "date": T0, "from": ME, "chat": GROUP, "text": text, **kwargs})

    async def press(self, data, *, user=7, chat=-42, message=100):
        await self.feed(callback_query={
            "id": f"q{len(self.calls)}", "chat_instance": "local",
            "message": {"message_id": message, "date": T0, "from": BOT,
                        "chat": dict(GROUP, id=chat), "text": "Меню"},
            "from": dict(ME, id=user), "data": data,
        })

    async def digits(self, digits):
        for digit in digits:
            await self.press(self.key(digit))


@pytest.fixture
def local(tmp_path):
    mmr_pad._entries.clear()
    store = Storage(str(tmp_path / "local.db"))
    store.get_or_create_chat(-42)
    p = store.add_player(-42, 15, "А&Б", None, T0, T0)
    store.link_user(-42, p.id, 7)
    store.add_player(-42, 22, "15", 1000, T0, T0)  # ник совпадает с ID другого
    offline = OfflineBot()
    offline.dp["storage"] = store
    offline.dp["od"] = None
    yield offline, store
    mmr_pad._entries.clear()
    asyncio.run(offline.session.close())


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("mmr", ["0", "5300", "20000"])
def test_setmmr_via_aiogram_update_and_double_save(local, mmr):
    client, store = local

    async def flow():
        await client.command("/setmmr")
        assert client.last().reply_markup.inline_keyboard[0][0].callback_data == "pp:setmmr:15"
        await client.press("pp:setmmr:15")
        assert "А&amp;Б" in client.last().text and "—" in client.last().text
        await client.digits(mmr)
        assert store.get_player_by_account_id(-42, 15).anchor_mmr is None
        save = client.key("save")
        await asyncio.gather(client.press(save), client.press(save))
        assert not mmr_pad._entries
        assert "MMR" in client.last().text and client.key("menu") == "m:menu"

    run(flow())
    player = store.get_player_by_account_id(-42, 15)
    assert [value for _, value in store.get_anchors(player.id)] == [int(mmr)]
    assert store.get_player_by_account_id(-42, 22).anchor_mmr == 1000


def test_bound_to_author_chat_message_and_revision(local):
    client, store = local
    run(client.press("pp:setmmr:15"))
    one = client.key("1")
    for kwargs in (dict(user=8), dict(chat=-43), dict(message=99)):
        run(client.press(one, **kwargs))
        assert client.last(AnswerCallbackQuery).text and "—" in client.last().text
    run(client.press(one))
    run(client.press(one))  # повтор уже применённого callback
    assert client.last().text.endswith("<code>1</code>")
    assert client.last(AnswerCallbackQuery).text
    run(client.press(client.key("cancel")))
    assert client.last().text == "Меню" and not mmr_pad._entries
    assert store.get_player_by_account_id(-42, 15).anchor_mmr is None


def test_limits_clear_and_backspace(local):
    client, _ = local
    run(client.press("pp:setmmr:15"))
    run(client.press(client.key("save")))
    assert "Сначала" in client.last(AnswerCallbackQuery).text
    run(client.digits("20001"))
    assert "20000" in client.last(AnswerCallbackQuery).text
    assert client.last().text.endswith("<code>2000</code>")
    run(client.press(client.key("del")))
    assert client.last().text.endswith("<code>200</code>")
    run(client.press(client.key("clear")))
    assert client.last().text.endswith("<code>—</code>")
    run(client.digits("007"))
    assert client.last().text.endswith("<code>7</code>")


@pytest.mark.parametrize("invalidator", ["expire", "restart", "reopen", "remove", "menu", "command"])
def test_old_click_cannot_write_value(local, invalidator):
    client, store = local
    run(client.press("pp:setmmr:15"))
    run(client.digits("5000"))
    save = client.key("save")
    if invalidator == "expire":
        next(iter(mmr_pad._entries.values())).until = 0
    elif invalidator == "restart":
        mmr_pad._entries.clear()
    elif invalidator == "reopen":
        run(client.press("pp:setmmr:22"))
    elif invalidator == "remove":
        store.remove_player(-42, "А&Б")
        store.add_player(-42, 15, "Другой", None, T0, T0)
    elif invalidator == "menu":
        run(client.command("/menu"))
    elif invalidator == "command":
        run(client.command("/setmmr А&Б 4700"))
    run(client.press(save))
    assert store.get_player_by_account_id(-42, 15).anchor_mmr == (4700 if invalidator == "command" else None)


def test_legacy_force_reply_and_other_bot_have_no_write_access(local):
    client, store = local
    prompt = {"message_id": 100, "date": T0, "chat": GROUP, "from": dict(BOT, id=13),
              "text": "✏️ Задать MMR игрока А&Б (id 15)"}
    run(client.command("5900", reply_to_message=prompt))
    assert not client.calls
    prompt["from"] = BOT
    run(client.command("5900", reply_to_message=prompt))
    assert "закрыт" in client.last().text
    assert store.get_player_by_account_id(-42, 15).anchor_mmr is None


def test_inline_command_search_and_start_hint(local):
    client, _ = local
    run(client.command("/inline"))
    assert client.last().reply_markup.inline_keyboard[0][0].switch_inline_query_current_chat == ""
    run(client.feed(inline_query={"id": "query", "from": ME, "query": "А&б", "offset": ""}))
    answer = client.last(AnswerInlineQuery)
    assert answer.is_personal
    assert answer.results[0].title == "А&Б"
    assert answer.results[0].reply_markup.inline_keyboard[0][0].url.endswith("/15")
    run(client.command("/start me"))
    assert "/me" in client.last().text
    run(client.command("/double"))
    assert "матч" in client.last().text


@pytest.mark.parametrize("command", ["add", "find", "hero", "matchid"])
def test_manual_prompts_are_not_force_reply(local, command):
    client, _ = local
    run(client.press("m:" + command))
    assert "Ответьте" in client.last().text
    assert client.key("close") == "x:close"


def test_callbacks_use_exact_id_not_other_players_numeric_nick(local, monkeypatch):
    client, store = local
    calls = []

    async def capture(message, db, od, name, *args, **kwargs):
        calls.append(name)

    for function, data in [("do_match", "pp:match:15"), ("do_player_card", "pp:player:15"),
                           ("do_player_heroes", "hp:15:all"), ("do_matchups", "mu:15:week")]:
        monkeypatch.setattr(handlers, function, capture)
        run(client.press(data))
    assert calls == ["А&Б"] * 4
    run(client.press("pp:rmyes:15"))
    assert store.get_player_by_account_id(-42, 15) is None
    assert store.get_player_by_account_id(-42, 22) is not None


@pytest.mark.parametrize("data", ["mx:999999999999999999999", "dd:999999999999999999999:15", "pp:setmmr:²",
                                  "mm:bad:bad:save", "dd:0:15", "md:15:999999999999999999999999:0"])
def test_invalid_buttons_do_not_mutate(local, data):
    client, store = local
    run(client.press(data))
    assert client.last(AnswerCallbackQuery)
    assert store.get_player_by_account_id(-42, 15).anchor_mmr is None and not mmr_pad._entries


def test_admin_access_is_opt_in(monkeypatch):
    from mmrbot import config
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv("BOT_TOKEN", "local")
    monkeypatch.delenv("OWNER_USER_IDS", raising=False)
    assert config.load_config().owner_user_ids == frozenset()
    monkeypatch.setenv("OWNER_USER_IDS", "7,8")
    assert config.load_config().owner_user_ids == {7, 8}


def test_profile_buttons_change_effective_private_chat_settings(local):
    from mmrbot.service import want_image
    client, store = local
    private = {"id": 7, "type": "private"}

    async def flow():
        await client.command("/profile", chat=private)
        for action in ("images", "steam", "games"):
            await client.feed(callback_query={
                "id": f"p:{action}", "chat_instance": "local", "from": ME, "data": f"pr:{action}",
                "message": {"message_id": 100, "date": T0, "from": BOT, "chat": private, "text": "Настройки"},
            })

    run(flow())
    assert not want_image(store, 7, None)
    assert want_image(store, -42, None)
    for preferences in (store.get_or_create_chat(7), store.get_or_create_user_settings(7)):
        assert preferences.prefer_text and not preferences.notify_steam and not preferences.notify_games


def test_me_button_lists_linked_player_and_unlink(local):
    client, _ = local
    run(client.command("/me"))
    assert "А&Б" in client.last().text and client.key("0") == "pp:meoff:0"


def test_me_cannot_displace_a_linked_player(local):
    client, store = local
    other = store.get_player_by_account_id(-42, 22)
    store.link_user(-42, other.id, 8)
    run(client.press("pp:me:15", user=8))
    assert "недоступен" in client.last().text
    run(client.command("/me 15"))  # у второго игрока ник «15»
    assert "недоступен" in client.last().text
    assert store.get_player_by_account_id(-42, 15).tg_user_id == 7
    assert store.get_player_by_account_id(-42, 22).tg_user_id == 8


def test_foreign_record_cannot_clear_current_binding(local):
    _, store = local
    store.get_or_create_chat(-40)
    other = store.add_player(-40, 99, "Другой", None, T0, T0)
    assert not store.link_user(-42, other.id, 7, replace=False)
    assert store.get_player_by_id(other.id).tg_user_id is None
    assert store.get_player_by_account_id(-42, 15).tg_user_id == 7


def test_concurrent_claim_has_one_winner(local):
    from concurrent.futures import ThreadPoolExecutor
    _, store = local
    free = store.get_player_by_account_id(-42, 22)
    owners = (55, 56)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda uid: store.link_user(-42, free.id, uid, replace=False), owners))
    assert sorted(results) == [False, True]
    assert store.get_player_by_id(free.id).tg_user_id == owners[results.index(True)]


def test_auto_link_never_moves_a_manual_choice(local):
    _, store = local
    free = store.get_player_by_account_id(-42, 22)
    assert not store.link_user(-42, free.id, 7, replace=False, automatic=True)
    assert store.get_player_by_account_id(-42, 15).tg_user_id == 7
    assert store.get_player_by_id(free.id).tg_user_id is None
