"""aiogram-хендлеры команд бота."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import time

import re
from collections import OrderedDict
from typing import Optional

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import BotCommand, BufferedInputFile, CallbackQuery, InaccessibleMessage, InlineKeyboardButton, InputMediaPhoto, Message

from mmrbot import commands as cmd
from mmrbot import doubles, mmr_pad, perf, seasons
from mmrbot.delivery import send_interactive
from mmrbot.boards import ImageBoard
from mmrbot.access import DENIED, is_chat_admin, may_manage
from mmrbot.formatting import fmt_local, render_match_card, render_mmr_set, render_player_list, render_settings, render_steam_profile, tz_label
from mmrbot.health import log_network_error
from mmrbot.heroes import find_hero, hero_name
from mmrbot.ids import resolve_account_id
from mmrbot.keyboards import (
    empty_party_menu, help_menu, inline_menu, missing_player_menu, mmr_retry_menu, timezone_menu, without_match_view,
)
from mmrbot.keyboards import CATEGORIES, STEPS, category_menu, category_title, TIMEZONES, confirm_remove, graph_buttons, list_actions, lookup_buttons, match_card_buttons, match_list_buttons, match_photo_buttons, MATCHES_PAGE, player_actions, with_text_button, without_text_button, stats_tabs, main_menu, nav_menu, records_buttons, contest_buttons, settings_menu, profile_menu, admin_menu, parse_callback, period_buttons, players_picker
from mmrbot.opendota import OpenDota
from mmrbot.progress import DeferredStatus
from mmrbot.service import (
    STATS_MODES,
    contest_board,
    stats_board,
    compare_board,
    render_compare_board,
    hero_board,
    render_hero_board,
    render_graph_board,
    records_board,
    render_contest_text,
    render_records_board,
    heroes_board,
    render_heroes_board,
    lookup_board,
    match_board,
    match_list_board,
    history_snapshot,
    player_page,
    matchups_board,
    player_lookup_board,
    season_board,
    season_end_board,
    player_board,
    player_heroes_board,
    render_match_board,
    render_player_board,
    render_matchups_board,
    render_player_heroes_board,
    render_roles_board,
    together_board,
    render_together_board,
    split_message,
)
from mmrbot.status import collect_status, render_status
from mmrbot.storage import Storage
from mmrbot.tags import auto_link_user, clear_member_tag, link_adder, sync_member_tags
from mmrbot.texts import FAILED, NOT_FOUND as NOT_FOUND_TEXT, NO_PLAYERS, TERMS, WAIT
from mmrbot.ranks import rank_label
from mmrbot.tracker import build_leaderboard, close_season, refresh_player, set_player_mmr

router = Router()
log = logging.getLogger(__name__)

PERIODS_KEYS = {"day", "week", "month", "year", "all"}


async def _can_manage(message, storage: Storage, user=None, bot=None) -> bool:
    """Право менять настройки/удалять игроков; при отказе отвечает сам. user — кто нажал кнопку (у команды — автор)."""
    actor = user if user is not None else getattr(message, "from_user", None)
    sender_chat = None if user is not None else getattr(message, "sender_chat", None)
    if await may_manage(bot or getattr(message, "bot", None), storage, message.chat, actor, sender_chat):
        return True
    await message.answer(DENIED)
    return False


class PerfMiddleware(BaseMiddleware):
    """Замер каждой команды/кнопки: строка `perf cmd=… total=… refresh=… build=… render=… send=…` в лог."""

    async def __call__(self, handler, event, data):
        trace = perf.begin()
        try:
            return await handler(event, data)
        finally:
            chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
            perf.finish(trace, perf.label(event), getattr(chat, "id", None))


class DeleteCommandMiddleware(BaseMiddleware):
    """После ответа на команду удаляет само сообщение с командой (/menu и т.п.), чтобы не засорять чат.

    Без права «удалять сообщения» (в группе) или у старых сообщений — молча пропускаем.
    """

    async def __call__(self, handler, event, data):
        try:
            return await handler(event, data)
        finally:
            if (getattr(event, "text", None) or "").startswith("/"):
                try:
                    await event.delete()
                except Exception:
                    pass


router.message.middleware(DeleteCommandMiddleware())


class AutoLinkMiddleware(BaseMiddleware):
    """В чатах с включёнными тегами привязывает автора сообщения к игроку с совпавшим ником (без /me)."""

    async def __call__(self, handler, event, data):
        try:
            storage = data.get("storage")
            user = getattr(event, "from_user", None)
            if (storage is not None and user is not None and event.chat.type != "private"
                    and storage.get_or_create_chat(event.chat.id).tag_mmr):
                auto_link_user(storage, event.chat.id, user)
        except Exception:
            logging.getLogger(__name__).warning("Автопривязка не удалась", exc_info=True)
        return await handler(event, data)


class ReportClickGuard(BaseMiddleware):
    """Два нажатия по карточке не должны одновременно менять её или дважды запрашивать матч."""

    def __init__(self):
        self.active: set[tuple] = set()

    async def __call__(self, handler, event, data):
        message = event.message
        action = event.data or ""
        if not message or not action.startswith(("tx:", "mt:", "mx:", "ms:", "ml:", "mv:", "hp:", "rp:", "mu:", "r:",
                                               "c:", "g:", "pp:", "m:")):
            return await handler(event, data)
        key = (message.chat.id, message.message_id)
        markup = getattr(message, "reply_markup", None)
        if markup and action.startswith(("tx:", "mt:", "mv:", "ml:", "pp:rmyes:")) and not any(
            button.callback_data == action for row in markup.inline_keyboard for button in row
        ):
            try:
                await event.answer("Экран уже обновлён. Нажмите на текущую кнопку.")
            except TelegramBadRequest:
                pass
            return None
        selected = action.startswith(("mv:", "hp:", "rp:", "mu:", "r:", "c:", "g:")) and markup and any(
            button.callback_data == action and button.text.startswith("• ")
            for row in markup.inline_keyboard for button in row
        )
        if key in self.active or selected:
            try:
                await event.answer("Уже отправляю." if key in self.active else "Уже показано.")
            except TelegramBadRequest:
                pass  # устаревшее нажатие
            return None
        self.active.add(key)
        try:
            return await handler(event, data)
        finally:
            self.active.discard(key)


router.message.middleware(AutoLinkMiddleware())
router.callback_query.middleware(ReportClickGuard())

# Меню команд (всплывает по «/», особенно полезно в группах).
BOT_COMMANDS = [
    BotCommand(command="menu", description="Меню"),
    BotCommand(command="inline", description="Поделиться профилем"),
    BotCommand(command="double", description="×2 Дабл-даун"),
    BotCommand(command="matches", description="Матчи игрока"),
    BotCommand(command="stats", description="🏆 Рейтинг и награды"),
    BotCommand(command="today", description="📅 Сегодня"),
    BotCommand(command="compare", description="⚡ Кто сильнее"),
    BotCommand(command="together", description="🤝 Игры вместе"),
    BotCommand(command="heroes", description="🦸 Герои и позиции"),
    BotCommand(command="roles", description="🧭 Позиции игрока"),
    BotCommand(command="last", description="🏁 Последний матч"),
    BotCommand(command="match", description="🎮 Разбор матча"),
    BotCommand(command="player", description="🪪 Карточка игрока"),
    BotCommand(command="find", description="🔎 Найти матч или игрока по ID"),
    BotCommand(command="matchups", description="⚔️ Против кого и с кем"),
    BotCommand(command="records", description="🌟 Рекорды пати"),
    BotCommand(command="graph", description="📈 График MMR"),
    BotCommand(command="achievements", description="🏅 Соревнование чата"),
    BotCommand(command="go", description="🎮 Позвать пати играть"),
    BotCommand(command="season", description="🏆 Сезон соревнования"),
    BotCommand(command="hall", description="🏛 Зал славы"),
    BotCommand(command="steam", description="🎭 Steam-профиль"),
    BotCommand(command="add", description="➕ Добавить игрока"),
    BotCommand(command="list", description="👥 Список игроков"),
    BotCommand(command="settings", description="⚙️ Настройки"),
    BotCommand(command="profile", description="👤 Мои настройки"),
    BotCommand(command="chatmatches", description="📚 История чата"),
    BotCommand(command="admin", description="🛠 Админ-панель"),
    BotCommand(command="setmmr", description="✏️ Задать MMR"),
    BotCommand(command="setstep", description="⚙️ Шаг MMR за игру"),
    BotCommand(command="settime", description="⏰ Час сводки"),
    BotCommand(command="me", description="🙋 Привязать себя к игроку"),
    BotCommand(command="tags", description="🏷️ Теги с MMR (вкл/выкл)"),
    BotCommand(command="remove", description="🗑️ Удалить игрока"),
    BotCommand(command="status", description="🩺 Состояние бота (админам)"),
    BotCommand(command="help", description="📖 Справка"),
]


async def set_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands(BOT_COMMANDS)

HELP_TEXT = (
    "Dota 2 · только ранкед\n\n"
    "/add ID [имя] [MMR] · /me имя\n"
    "/last · /match · /matches · /player · /heroes · /stats\n"
    "/setmmr имя число · /double · /settings\n"
    "/inline — поделиться профилем\n\n"
    "≈MMR — оценка. Для обновлений откройте историю матчей в Dota 2."
)


async def _delete(message) -> None:
    """Удалить сообщение бота (старше 48ч или без прав — молча пропускаем)."""
    if message is None:
        return
    try:
        await message.delete()
    except Exception:
        pass


class _InPlace:
    """Обёртка над сообщением с нажатой кнопкой: `answer` правит его на месте, а не шлёт новое.

    Так чат не засоряется — каждый клик меняет одно и то же сообщение. Не получилось отредактировать
    (фото, старое сообщение) — сначала шлём новое и лишь потом убираем старое. Дополнительные куски длинного
    текста — через `answer_new`.
    """

    def __init__(self, message: Message) -> None:
        self._m = message

    def __getattr__(self, name):
        return getattr(self._m, name)

    async def answer_new(self, *args, **kwargs):
        return await self._m.answer(*args, **kwargs)

    async def answer(self, text: str, **kwargs):
        markup = kwargs.get("reply_markup")
        if markup is None:
            kwargs["reply_markup"] = nav_menu()  # без кнопок сообщение стало бы тупиком
        if not getattr(self._m, "photo", None):
            try:
                await self._m.edit_text(text, **kwargs)
                return self._m
            except Exception as exc:
                if "not modified" in str(exc):
                    return self._m
        sent = await self._m.answer(text, **kwargs)
        await _delete(self._m)
        return sent

    async def answer_photo(self, *args, **kwargs):
        sent = await self._m.answer_photo(*args, **kwargs)
        await _delete(self._m)  # «Считаю…» убираем, когда картинка уже отправлена
        return sent


async def _progress(message: Message, text: str, action: str = "typing") -> DeferredStatus:
    """Отложенное «⏳ Считаю…»: быстрый ответ обходится без статуса вовсе (экономим 2 запроса к Telegram).

    Через ~0.7 с — индикатор действия (action: «печатает…» / «отправляет фото»), через ~2 с — само сообщение.
    На месте кнопки (_InPlace) статус правит это же сообщение и не удаляется — его заменит отчёт.
    """
    chat_id = message.chat.id

    async def send_action():
        await message.bot.send_chat_action(chat_id, action)

    in_place = isinstance(message, _InPlace)
    # Под картинкой (кнопка периода на карточке) текстовый статус затёр бы саму карточку — только индикатор действия.
    over_photo = in_place and bool(getattr(message, "photo", None))
    return DeferredStatus(send_action, None if over_photo else (lambda: message.answer(text)), delete_sent=not in_place)


async def _send_chunks(message: Message, text: str, markup=None) -> None:
    chunks = split_message(text)
    send_more = getattr(message, "answer_new", message.answer)
    for i, chunk in enumerate(chunks):
        send = message.answer if i == 0 else send_more
        keyboard = markup if i == len(chunks) - 1 else None
        await send_interactive(lambda send=send, chunk=chunk, keyboard=keyboard:
                                      send(chunk, parse_mode="HTML", reply_markup=keyboard))


async def _reply_board(message: Message, coro, status=None, markup=None) -> bool:
    """Общий помощник: собрать текст (с обработкой ошибок сети) и отправить чанками.

    status — временное сообщение «Формирование…» (удаляется); под отчётом кнопки «В меню»/«Закрыть».
    """
    try:
        text = await coro
    except Exception:
        logging.getLogger(__name__).exception("Ошибка сборки статистики для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return False
    await _delete(status)
    if not text:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return False
    await _send_chunks(message, text, markup or nav_menu())
    return True


async def _show_text(message: Message, text: str, markup, edit: bool) -> None:
    """Текстовый отчёт с кнопками. edit — нажата кнопка вкладки/периода: правим то же сообщение, а не плодим новые;
    под фото (картинки отключили настройкой) — шлём текст и убираем старую картинку."""
    if not isinstance(message, _InPlace):  # _InPlace и так правит сообщение на месте
        photo = bool(getattr(message, "photo", None))
        if edit and not photo and len(split_message(text)) == 1:
            try:
                await message.edit_text(text, parse_mode="HTML", reply_markup=markup)
                return
            except Exception as exc:
                if "not modified" in str(exc):
                    return
        await _send_chunks(message, text, markup)
        if edit and photo:
            await _delete(message)
        return
    await _send_chunks(message, text, markup)


_file_ids: OrderedDict = OrderedDict()  # бот + хэш картинки → file_id уже отправленной картинки (B7)
FILE_ID_LIMIT = 256


def _remember_file_id(digest: str, sent) -> None:
    """Запомнить file_id самого крупного размера из ответа Telegram (у фейков и True ответа нет — тогда ничего)."""
    try:
        file_id = sent.photo[-1].file_id
    except (AttributeError, IndexError, TypeError):
        return
    if isinstance(file_id, str) and file_id:
        _file_ids[digest] = file_id
        _file_ids.move_to_end(digest)
        while len(_file_ids) > FILE_ID_LIMIT:
            _file_ids.popitem(last=False)


async def _send_photo(message: Message, photo, caption, markup, edit: bool):
    """Показать картинку: edit — заменить на месте (не вышло — новая, прежняя убирается), иначе новое сообщение."""
    # _send_photo сам удаляет старое сообщение при замене. Не даём обёртке удалить его второй раз.
    if isinstance(message, _InPlace):
        message = message._m
    if edit and getattr(message, "photo", None):
        try:
            return await message.edit_media(InputMediaPhoto(media=photo, caption=caption, parse_mode="HTML"), reply_markup=markup)
        except TelegramRetryAfter:
            raise
        except Exception as exc:
            if "not modified" in str(exc):
                return None
            if isinstance(photo, str):  # file_id отвергнут — пусть вызывающий пробует загрузить PNG
                raise
            sent = await message.answer_photo(photo, caption=caption, parse_mode="HTML", reply_markup=markup)
            await _delete(message)
            return sent
    sent = await message.answer_photo(photo, caption=caption, parse_mode="HTML", reply_markup=markup)
    if edit:
        await _delete(message)
    return sent


async def _reply_image(message: Message, board: ImageBoard, markup, status=None, edit: Optional[bool] = None) -> None:
    """Картинка + подпись + кнопки; не собралась (или в чате выбраны отчёты текстом) или Telegram не принял —
    тот же отчёт текстом, с теми же вкладками/периодами, но без «📝 Текстом».

    edit=True — под сообщением-фото нажата кнопка (период и т.п.): картинка меняется на месте (edit_media);
    не вышло (старое сообщение) — шлём новую и убираем прежнюю.
    """
    if edit is None:
        edit = isinstance(message, _InPlace)  # кнопка на сообщении: правим его на месте
    if board.png is not None:
        owner = getattr(getattr(message, "bot", None), "id", None)
        digest = f"{owner}:{hashlib.sha256(board.png).hexdigest()}"
        known = _file_ids.get(digest)
        name = "card.jpg" if board.png.startswith(b"\xff\xd8\xff") else "card.png"
        for photo in ([known] if known else []) + [BufferedInputFile(board.png, filename=name)]:
            try:
                sent = await send_interactive(
                    lambda photo=photo: _send_photo(message, photo, board.caption, markup, bool(edit)))
            except TelegramRetryAfter:
                await _delete(status)
                raise  # не нарушать длительную паузу немедленной отправкой текста
            except Exception:
                if photo is known:  # Telegram не принял старый file_id — грузим картинку заново
                    _file_ids.pop(digest, None)
                    log.info("file_id картинки устарел — отправляем PNG заново")
                    continue
                log.warning("Не удалось отправить картинку — шлём текстом", exc_info=True)
                break
            _remember_file_id(digest, sent)
            await _delete(status)
            return
    await _delete(status)
    await _show_text(message, board.text, without_text_button(markup) if markup is not None else nav_menu(), bool(edit))


async def _image_report(message: Message, make_board, markup, what: str, edit: Optional[bool] = None) -> None:
    """Общий путь «отчёт картинкой»: индикатор → сборка борда → картинка с кнопками (не вышло — текстом).

    make_board — корутина, дающая ImageBoard; markup — кнопки под отчётом; what — для лога при сбое сборки.
    """
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await make_board
    except Exception:
        log.exception("Ошибка сборки %s для чата %s", what, message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    await _reply_image(message, board, markup, status, edit=edit)


@router.message(Command("profile"))
async def cmd_profile(message: Message, storage: Storage) -> None:
    if message.chat.type != "private":
        await message.answer("👤 Личные настройки доступны только в личном чате с ботом.")
        return
    settings = storage.get_or_create_chat(message.chat.id)
    await message.answer("Личные настройки", reply_markup=profile_menu(settings))


@router.message(Command("admin"))
async def cmd_admin(message: Message, storage: Storage, owner_user_ids=frozenset()) -> None:
    if message.chat.type != "private" or _presser(message) not in owner_user_ids:
        await message.answer("⛔ Нет доступа.")
        return
    await message.answer("🛠 Админ-панель", reply_markup=admin_menu())


@router.message(Command("chatmatches"))
async def cmd_chatmatches(message: Message, storage: Storage) -> None:
    rows = storage.get_chat_matches(message.chat.id, limit=10)
    if not rows:
        await message.answer("Матчей пока нет.", reply_markup=nav_menu())
        return
    tz = storage.get_or_create_chat(message.chat.id).tz
    lines = ["<b>Матчи пати</b>"]
    for row in rows:
        when = fmt_local(row["start_time"], tz, "%d.%m %H:%M") if row.get("start_time") else "—"
        names = html.escape(str(row.get("players") or "игрок")[:100])
        lines.append(f"<code>{row['match_id']}</code> · {when} · {names}")
    await _send_chunks(message, "\n".join(lines), nav_menu())


@router.message(Command("inline"))
async def cmd_inline(message: Message) -> None:
    private = getattr(message.chat, "type", None) == "private"
    await message.answer("Выберите чат, затем введите ник, ID или ссылку на игрока.\n"
                         "Нет вашей пати? Отправьте /me в группе.",
                         reply_markup=inline_menu(private=private))


@router.message(Command("matches"))
async def cmd_matches(message: Message, command: CommandObject, storage: Storage) -> None:
    name = (command.args or "").strip().lstrip("@")
    if name:
        await do_match_list(message, storage, name, 0)
    elif await _has_players(message, storage):
        await _ask_player(message, storage, "matches", PICK_PROMPTS["matches"], _presser(message))


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT, reply_markup=help_menu())


@router.message(Command("start"))
@router.message(Command("menu"))
async def cmd_menu(message: Message, command: Optional[CommandObject] = None) -> None:
    if command and command.command == "start":
        if command.args == "me":
            await message.answer("В группе с ботом отправьте /me и выберите себя. Затем откройте /inline.",
                                 reply_markup=inline_menu(private=message.chat.type == "private"))
            return
        if command.args == "inline":
            await cmd_inline(message)
            return
    mmr_pad.forget(message.chat.id, _presser(message))
    await message.answer("Меню", reply_markup=main_menu())


ADD_PROMPT = "Ответьте на это сообщение ссылкой или ID игрока."
ADD_EXAMPLE = "Или: /add 123456 Вася 5400"
HERO_PROMPT = "Ответьте на это сообщение названием героя, например Axe."
MATCHID_PROMPT = "Ответьте на это сообщение ID или ссылкой на матч."
FIND_PROMPT = "Ответьте на это сообщение ID игрока, матча или ссылкой."
_SETMMR_RE = re.compile(r"^✏️ Задать MMR игрока .+ \(id (\d+)\)")


async def _prompt_add(message: Message) -> None:
    await message.answer(f"{ADD_PROMPT}\n{ADD_EXAMPLE}", reply_markup=nav_menu())


async def _prompt_hero(message: Message) -> None:
    await message.answer(HERO_PROMPT, reply_markup=nav_menu())


async def _prompt_find(message: Message) -> None:
    await message.answer(FIND_PROMPT, reply_markup=nav_menu())


# Кнопка меню → вопрос над списком игроков (ответ — `pp:<действие>:<account_id>`).
PICK_PROMPTS = {
    "matches": "📜 Чьи матчи показать?",
    "player": "🪪 Чью карточку показать?",
    "heroes": "🦸 Чьих героев показать?",
    "roles": "🎯 Чьи позиции показать?",
    "steam": "🎭 Чей Steam-профиль показать?",
    "setmmr": "Чей MMR изменить?",
    "double": "Дабл-даун: чей последний матч?",
    "remove": "🗑️ Кого удалить из пати?",
}


async def _prompt_matchid(message: Message) -> None:
    await message.answer(MATCHID_PROMPT, reply_markup=nav_menu())


async def _ask_match(message: Message, storage: Storage, user_id: Optional[int] = None) -> None:
    extra = [
        [InlineKeyboardButton(text="🕘 Последний в чате", callback_data="pp:match:last")],
        [InlineKeyboardButton(text="🔢 По ID матча", callback_data="m:matchid")],
    ]
    players = storage.list_players(message.chat.id)
    await message.answer(
        "🎯 Чей последний матч разобрать?",
        reply_markup=players_picker(players, "match", extra=extra, me=_my_account(players, user_id)),
    )


@router.message(Command("add"))
async def cmd_add(
    message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None
) -> None:
    if not (command.args or "").strip():
        await _prompt_add(message)
        return
    await do_add(message, storage, od, command.args or "", stratz)


async def do_add(message: Message, storage: Storage, od: OpenDota, args: str, stratz=None, user=None) -> None:
    """Добавить игрока. user — кто добавляет (кнопка под карточкой: сообщение там от бота, а нажал человек)."""
    try:
        identifier, name, mmr = cmd.parse_add_args(args)
        account_id = await asyncio.to_thread(resolve_account_id, identifier)
    except ValueError as exc:
        await message.answer(f"⚠️ {exc}")
        return

    storage.get_or_create_chat(message.chat.id)
    now = int(time.time())
    if storage.count_players(message.chat.id) >= storage.max_players:
        await message.answer(f"⚠️ В чате уже {storage.max_players} игроков — это предел. Удалите кого-нибудь: /remove")
        return

    if not name:
        try:
            profile = await asyncio.to_thread(od.get_profile, account_id)
            name = profile.get("personaname") or f"id{account_id}"
        except Exception:
            name = f"id{account_id}"
        name = name[:cmd.NAME_MAX]
        if storage.nick_taken(message.chat.id, name):  # автоник совпал с чужим — делаем уникальным
            name = f"{name[:cmd.NAME_MAX - 5]}#{account_id % 10000}"

    try:
        player = storage.add_player(message.chat.id, account_id, name, mmr, now, now)
    except ValueError as exc:
        await message.answer(f"⚠️ {exc}")
        return

    if getattr(message.chat, "type", None) != "private":  # кто добавил — того и считаем этим игроком (если своего ещё нет)
        link_adder(storage, message.chat.id, player, user or getattr(message, "from_user", None))

    try:
        await asyncio.to_thread(refresh_player, storage, od, player, now, stratz)
    except Exception as exc:  # первичная подгрузка не критична — досчитается в /stats
        log_network_error(log, f"Первая загрузка истории игрока {account_id} не удалась", exc,
                          health=getattr(od, "health", None))

    try:  # история при добавлении — не «новые игры»: помечаем оповещённой, чтобы не завалить чат
        storage.mark_notified(player.id)
    except Exception:
        logging.getLogger(__name__).warning("Не удалось инициализировать оповещения игрока", exc_info=True)

    actor = user or getattr(message, "from_user", None)
    storage.record_action("player.added", chat_id=message.chat.id,
                          actor_user_id=getattr(actor, "id", None), actor_name=getattr(actor, "full_name", None),
                          target_type="player", target_id=str(player.account_id), metadata={"name": name})
    mmr_note = f", ≈{mmr} MMR" if mmr is not None else f". Задайте MMR: /setmmr {name} 5400"
    await message.answer(f"✅ {name} добавлен{mmr_note}")


async def _roster_text(storage: Storage, chat_id: int) -> str:
    """Список игроков из кэша БД (без запросов в сеть): текущий MMR считается по сохранённым матчам."""
    summaries = await asyncio.to_thread(build_leaderboard, storage, None, chat_id, int(time.time()), False)
    return render_player_list(summaries)


@router.message(Command("list"))
async def cmd_list(message: Message, storage: Storage) -> None:
    if await _has_players(message, storage):
        await message.answer(await _roster_text(storage, message.chat.id), parse_mode="HTML", reply_markup=list_actions())


@router.message(Command("remove"))
async def cmd_remove(message: Message, command: CommandObject, storage: Storage, bot: Optional[Bot] = None) -> None:
    name = (command.args or "").strip().lstrip("@").strip()
    if not name:
        if await _has_players(message, storage):
            await _ask_player(message, storage, "remove", "Кого удалить?")
        return
    player = storage.get_player(message.chat.id, name)
    if player is None:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    await _confirm_remove(message, player)


async def _confirm_remove(message, player) -> None:
    """Удаление стирает историю — всегда через подтверждение (права проверяются при нажатии «Да»)."""
    await message.answer(
        f"🗑️ Удалить игрока {player.display_name}? История игрока в чате будет удалена.",
        reply_markup=confirm_remove(player.account_id, player.id),
    )


async def _may_remove(message, storage: Storage, player, user, bot) -> bool:
    """Себя (привязанного через «Это я») может удалить сам игрок, остальных — тот, кто управляет чатом."""
    if user is not None and player.tg_user_id is not None and player.tg_user_id == getattr(user, "id", None):
        return True
    return await _can_manage(message, storage, user, bot)


@router.message(Command("setmmr"))
async def cmd_setmmr(message: Message, command: CommandObject, storage: Storage) -> None:
    mmr_pad.forget(message.chat.id, _presser(message))
    args = " ".join((command.args or "").split())
    if not args:
        if await _has_players(message, storage):
            await _ask_player(message, storage, "setmmr", PICK_PROMPTS["setmmr"], _presser(message))
        return
    # В том числе «Вася 2»: при совпадении полного ника не затираем MMR другого игрока числом 2.
    player = storage.get_player(message.chat.id, args)
    if player is None and args.startswith("@"):
        player = storage.get_player(message.chat.id, args[1:])
    if player is not None:
        await mmr_pad.open_pad(message, player, getattr(message, "from_user", None))
        return
    try:
        name, mmr = cmd.parse_name_and_mmr(args)
    except ValueError as exc:
        hint = NOT_FOUND_TEXT if " " not in args else f"⚠️ {exc}"
        await message.answer(hint, reply_markup=mmr_retry_menu())
        return
    player = storage.get_player(message.chat.id, name)
    if player is None and name.startswith("@"):
        player = storage.get_player(message.chat.id, name[1:])
    if player is None:
        await message.answer(NOT_FOUND_TEXT, reply_markup=mmr_retry_menu())
        return
    before, after = set_player_mmr(storage, message.chat.id, player, mmr, int(time.time()))
    await message.answer(render_mmr_set(player.display_name, mmr, before, after), parse_mode="HTML", reply_markup=nav_menu())


@router.message(Command("setstep"))
async def cmd_setstep(message: Message, command: CommandObject, storage: Storage, bot: Optional[Bot] = None) -> None:
    try:
        step = cmd.parse_step(command.args or "")
    except ValueError as exc:
        await message.answer(f"⚠️ {exc}")
        return
    if not await _can_manage(message, storage, bot=bot):
        return
    storage.set_chat_step(message.chat.id, step)
    await message.answer(f"✅ Шаг: ±{step} MMR за игру")


@router.message(Command("settime"))
async def cmd_settime(message: Message, command: CommandObject, storage: Storage, bot: Optional[Bot] = None) -> None:
    try:
        hour = cmd.parse_hour(command.args or "")
    except ValueError as exc:
        await message.answer(f"⚠️ {exc}")
        return
    if not await _can_manage(message, storage, bot=bot):
        return
    storage.set_chat_digest_hour(message.chat.id, hour)
    tz = storage.get_or_create_chat(message.chat.id).tz
    await message.answer(f"✅ Сводка в {hour:02d}:00 ({tz_label(tz)})")


async def _choose_me(message, storage: Storage, user_id: int):
    players = storage.list_players(message.chat.id)
    if not players:
        await message.answer(NO_PLAYERS, reply_markup=empty_party_menu())
        return
    mine = next((player for player in players if player.tg_user_id == user_id), None)
    hint = f"Вы: {mine.display_name}" if mine else "Выберите свой профиль."
    # Кнопкой в общей группе может воспользоваться и другой, уже привязанный участник.
    unlink = [[InlineKeyboardButton(text="Отвязать меня", callback_data="pp:meoff:0")]]
    await message.answer(hint, reply_markup=players_picker(players, "me", extra=unlink, me=mine.account_id if mine else None))


@router.message(Command("me"))
async def cmd_me(message: Message, command: CommandObject, storage: Storage, bot: Bot) -> None:
    """`/me ник` — привязать свой Telegram к игроку (для тега с MMR); `/me off` — отвязать."""
    user = message.from_user
    if user is None or message.chat.type == "private":
        await message.answer("Отправьте /me в группе с ботом и выберите себя.", reply_markup=inline_menu(private=True))
        return
    name = (command.args or "").strip()
    if name.lower() in {"off", "выкл"}:
        await _unlink_me(message, storage, bot, user)
        return
    if not name:
        await _choose_me(message, storage, user.id)
        return
    player = storage.get_player(message.chat.id, name.lstrip("@"))
    if player is None:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    await _link_me(message, storage, bot, user, player)


async def _link_me(message, storage: Storage, bot: Bot, user, player) -> None:
    """Привязать аккаунт `user` к игроку и сразу поставить тег, если теги в чате включены."""
    if user is None or getattr(user, "is_bot", False):
        await message.answer("Выберите профиль со своего аккаунта.", reply_markup=nav_menu())
        return
    if not storage.link_user(message.chat.id, player.id, user.id, replace=False):
        await message.answer("Профиль недоступен. Если он занят, его владелец может отвязаться через /me off.",
                             reply_markup=nav_menu())
        return
    note = ""
    if storage.get_or_create_chat(message.chat.id).tag_mmr:
        await sync_member_tags(bot, storage, message.chat.id, int(time.time()), retry_refused=True)
    else:
        note = " Теги с MMR включаются в ⚙️ Настройках (или /tags on)."
    await message.answer(f"✅ Вы — {player.display_name}.{note}", reply_markup=nav_menu())


async def _unlink_me(message, storage: Storage, bot: Bot, user) -> None:
    player = storage.unlink_user(message.chat.id, user.id)
    if player is None:
        await message.answer("Вы ни к кому не привязаны.", reply_markup=nav_menu())
        return
    await clear_member_tag(bot, message.chat.id, user.id)
    await message.answer(f"✅ Отвязал от {player.display_name}.", reply_markup=nav_menu())


@router.message(Command("tags"))
async def cmd_tags(message: Message, command: CommandObject, storage: Storage, bot: Bot) -> None:
    """`/tags on|off` — теги участников с их MMR (боту нужно право админа «Управлять тегами»)."""
    args = (command.args or "").strip()
    if not args:
        on = storage.get_or_create_chat(message.chat.id).tag_mmr
        await message.answer(
            f"🏷️ Теги с MMR: {'включены' if on else 'выключены'}.\n"
            "Каждый привязывает себя командой /me ник. Боту нужно право админа «Управлять тегами»; "
            "админам и владельцу чата Telegram тег поставить не даёт."
        )
        return
    try:
        enabled = cmd.parse_on_off(args)
    except ValueError as exc:
        await message.answer(f"⚠️ {exc}")
        return
    if not await _can_manage(message, storage, bot=bot):
        return
    storage.set_chat_tag_mmr(message.chat.id, enabled)
    if enabled:
        await sync_member_tags(bot, storage, message.chat.id, int(time.time()), retry_refused=True)
    await message.answer("✅ Теги с MMR включены." if enabled else "✅ Теги с MMR выключены (поставленные останутся).")




async def _has_players(message: Message, storage: Storage) -> bool:
    if storage.list_players(message.chat.id):
        return True
    await message.answer(NO_PLAYERS, reply_markup=empty_party_menu())
    return False


def _presser(query) -> Optional[int]:
    """Telegram id того, кто нажал кнопку (у колбэка без пользователя — None)."""
    return getattr(getattr(query, "from_user", None), "id", None)


def _my_account(players, user_id: Optional[int]) -> Optional[int]:
    """account_id игрока, к которому привязан этот пользователь Telegram (/me), иначе None."""
    return next((p.account_id for p in players if user_id and p.tg_user_id == user_id), None)


async def _ask_player(message: Message, storage: Storage, kind: str, prompt: str, user_id: Optional[int] = None) -> None:
    players = storage.list_players(message.chat.id)
    await message.answer(prompt, reply_markup=players_picker(players, kind, me=_my_account(players, user_id)))


# --- действия (общие для команд и кнопок) -------------------------------

async def do_stats(message: Message, storage: Storage, od: OpenDota, stratz=None, today_only: bool = False) -> None:
    await _stats_card(message, storage, od, "today" if today_only else "stats", stratz)


async def do_period_stats(message: Message, storage: Storage, od: OpenDota, period: str, stratz=None) -> None:
    await _stats_card(message, storage, od, period, stratz)


async def _stats_card(message: Message, storage: Storage, od: OpenDota, mode: str, stratz=None) -> None:
    """Рейтинг картинкой (stats | today | week | month) с вкладками периодов и «📝 Текстом»; не вышло — текстом."""
    if not await _has_players(message, storage):
        return
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await stats_board(storage, od, message.chat.id, mode, stratz)
    except Exception:
        log.exception("Ошибка сборки рейтинга для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    await _reply_image(message, board, with_text_button(stats_tabs(mode), "stats", mode), status)


async def do_together(message: Message, storage: Storage, od: OpenDota, stratz=None) -> None:
    """Совместные игры картинкой (плитки и матрица пар) с кнопкой «📝 Текстом»; не вышло — текстом."""
    if not await _has_players(message, storage):
        return
    await _image_report(message, together_board(storage, od, message.chat.id, stratz),
                        with_text_button(nav_menu(), "together"), "совместных игр")


async def do_compare(message: Message, storage: Storage, od: OpenDota, stratz=None) -> None:
    """Сравнение игроков картинкой (индекс и места по показателям) с кнопкой «📝 Текстом»; не вышло — текстом."""
    if not await _has_players(message, storage):
        return
    await _image_report(message, compare_board(storage, od, message.chat.id, stratz),
                        with_text_button(nav_menu(), "compare"), "сравнения")


async def do_heroes_board(message: Message, storage: Storage, od: OpenDota, stratz=None) -> None:
    """Любимые герои пати картинкой (под ней «📝 Текстом»); не вышло с картинкой — текстом."""
    if not await _has_players(message, storage):
        return
    await _image_report(message, heroes_board(storage, od, message.chat.id, stratz),
                        with_text_button(nav_menu(), "heroes"), "героев пати")


async def do_hero(message: Message, storage: Storage, od: OpenDota, query: str, period: str, stratz=None) -> None:
    """Герой и кто из пати на нём играл — картинкой; нет такого героя — подсказка текстом."""
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await hero_board(storage, od, message.chat.id, query, period, stratz)
    except Exception:
        log.exception("Ошибка сборки героя для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    markup = with_text_button(nav_menu(), "hero", board.hero_id, period) if board.hero_id else nav_menu()
    await _reply_image(message, board, markup, status)


async def _reply_with_period(message: Message, kind: str, prefix: str, storage: Storage, od: OpenDota, name: str,
                             period: str, stratz, edit: bool) -> None:
    """Герои/позиции игрока картинкой + ряд кнопок периода и «📝 Текстом» (edit=True — правим сообщение с кнопкой)."""
    player = storage.get_player(message.chat.id, name)
    if player is None:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await player_heroes_board(storage, od, message.chat.id, name, period, stratz, kind=kind)
    except Exception:
        log.exception("Ошибка сборки борда для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    if board is None:
        await _delete(status)
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    markup = with_text_button(period_buttons(prefix, player.account_id, period), prefix, player.account_id, period)
    await _reply_image(message, board, markup, status, edit=edit)


async def do_player_heroes(message: Message, storage: Storage, od: OpenDota, name: str, period: str,
                           stratz=None, edit: bool = False) -> None:
    await _reply_with_period(message, "heroes", "hp", storage, od, name, period, stratz, edit)


async def do_roles(message: Message, storage: Storage, od: OpenDota, name: str, period: str,
                   stratz=None, edit: bool = False) -> None:
    await _reply_with_period(message, "roles", "rp", storage, od, name, period, stratz, edit)


async def do_match(message: Message, storage: Storage, od: OpenDota, name, match_id, stratz=None) -> None:
    """Матч картинкой (иконки героев, ники, K/D/A…) с кнопкой «Текстом»; не вышло с картинкой — текстом."""
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await match_board(storage, od, message.chat.id, name, match_id, stratz)
    except Exception:
        log.exception("Ошибка сборки матча для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    full = board.png is None and board.match_id is not None  # одна карточка из кэша — даём путь к полной
    markup = match_photo_buttons(board.match_id, board.focus, full=full) if board.match_id else nav_menu()
    await _reply_image(message, board, markup, status)


async def do_match_list(message: Message, storage: Storage, account: str, offset: int, *, changed=False) -> None:
    """Матчи игрока картинкой (новые сверху, по 10): у строки номер, кнопка с той же цифрой открывает матч."""
    status = await _progress(message, WAIT, "upload_photo")
    try:
        page = await match_list_board(storage, message.chat.id, account, offset)
    except Exception:
        log.exception("Ошибка сборки истории матчей для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    if page is None:
        await _delete(status)
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    board, account_id, offset, total = page
    count = min(MATCHES_PAGE, max(total - offset, 0))
    if changed:
        note = "Список обновился. Выберите матч заново." if count else "Список обновился."
        board.text = f"{board.text}\n{note}"
        if board.caption:
            board.caption = f"{board.caption}\n{note}"
    markup = match_list_buttons(account_id, offset, count, total, snapshot=board.snapshot)
    await _reply_image(message, board, markup, status)


async def do_match_pick(message: Message, storage: Storage, od: OpenDota, account: str, offset: int, n: int,
                        stratz=None) -> None:
    """Цифра под списком матчей: матч с этим номером картинкой на месте, цифры остаются — можно переключаться."""
    page = await asyncio.to_thread(player_page, storage, message.chat.id, account, offset)
    if page is None:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    player, matches, offset, total = page
    snapshot = history_snapshot(player.id, matches)
    markup = getattr(message, "reply_markup", None)
    # В новой игре номера смещаются; старую раскладку без отпечатка тоже обновляем один раз.
    expected = f"ml:{player.account_id}:{offset}:{snapshot}"
    if markup and not any(button.callback_data == expected or (button.callback_data or "").startswith(expected + ":")
                          for row in markup.inline_keyboard for button in row):
        await do_match_list(message, storage, player.display_name, offset, changed=True)
        return
    if not 1 <= n <= len(matches):
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    match_id = matches[n - 1]["match_id"]
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await match_board(storage, od, message.chat.id, player.display_name, match_id, stratz)
    except Exception:
        log.exception("Ошибка сборки матча %s для чата %s", match_id, message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    markup = match_list_buttons(player.account_id, offset, len(matches), total, current=n, match_id=match_id,
                                snapshot=snapshot)
    await _reply_image(message, board, markup, status)


async def do_match_detail(message: Message, storage: Storage, account: str, match_id: int, offset: int) -> None:
    """Вся статистика игрока в матче (из БД, без сети) + «🎮 Весь матч»."""
    player = storage.get_player(message.chat.id, account)
    row = storage.get_match(player.id, match_id) if player else None
    if row is None:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    tz = storage.get_or_create_chat(message.chat.id).tz
    await message.answer(render_match_card({"player": player, "match": row}, tz), parse_mode="HTML",
                         reply_markup=match_card_buttons(player.account_id, match_id, offset))


# Текстовые версии карточек для кнопки «📝 Текстом»: вид → корутина (storage, od, chat_id, args, stratz) → текст.
async def _text_match(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:match:<match_id>:<account_id|0> — тот же матч текстом."""
    try:
        match_id, account = int(args[0]), int(args[1])
    except (IndexError, ValueError):
        return None
    if not 0 < match_id < 1 << 63 or not 0 <= account <= 0xFFFFFFFF:
        return None
    player = storage.get_player_by_account_id(chat_id, account) if account else None
    return await render_match_board(storage, od, chat_id, player.display_name if player else None, match_id, stratz)


async def _text_stats(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:stats:<stats|today|week|month> — тот же рейтинг текстом."""
    mode = args[0] if args else ""
    if mode not in STATS_MODES:
        return None
    return (await stats_board(storage, od, chat_id, mode, stratz, image=False)).text


async def _text_player(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:player:<account_id> — карточка игрока текстом."""
    return await render_player_board(storage, od, chat_id, args[0], stratz) if args else None


async def _text_player_heroes(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:hp:<account_id>:<period> — герои (и позиции) игрока текстом."""
    if len(args) != 2 or args[1] not in PERIODS_KEYS:
        return None
    return await render_player_heroes_board(storage, od, chat_id, args[0], args[1], stratz)


async def _text_roles(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:rp:<account_id>:<period> — позиции игрока текстом."""
    if len(args) != 2 or args[1] not in PERIODS_KEYS:
        return None
    return await render_roles_board(storage, od, chat_id, args[0], args[1], stratz)


async def _text_party_heroes(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:heroes — любимые герои пати текстом."""
    return await render_heroes_board(storage, od, chat_id, stratz)


async def _text_hero(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:hero:<hero_id>:<period> — герой и пати на нём текстом."""
    try:
        hero_id = int(args[0])
    except (IndexError, ValueError):
        return None
    if len(args) != 2 or args[1] not in PERIODS_KEYS:
        return None
    return await render_hero_board(storage, od, chat_id, hero_name(hero_id), args[1], stratz)


async def _text_contest(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:ach:<period> — соревнование чата текстом."""
    if len(args) != 1 or args[0] not in PERIODS_KEYS:
        return None
    return await render_contest_text(storage, od, chat_id, args[0], stratz)


async def _text_together(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:together — совместные игры текстом."""
    return await render_together_board(storage, od, chat_id, stratz)


async def _text_compare(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:compare — сравнение игроков текстом."""
    return await render_compare_board(storage, od, chat_id, stratz)


async def _text_records(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:records:<period> — рекорды пати текстом."""
    if len(args) != 1 or args[0] not in PERIODS_KEYS:
        return None
    return await render_records_board(storage, od, chat_id, args[0], stratz)


async def _text_matchups(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:mu:<account_id|0>:<period> — соперники и союзники текстом (0 — вся пати)."""
    if len(args) != 2 or args[1] not in PERIODS_KEYS:
        return None
    return await render_matchups_board(storage, od, chat_id, None if args[0] == "0" else args[0], args[1], stratz)


async def _text_lookup(storage: Storage, od: OpenDota, chat_id: int, args: list[str], stratz=None) -> Optional[str]:
    """tx:lookup:<account_id> — карточка игрока не из пати текстом."""
    try:
        account_id = int(args[0])
    except (IndexError, ValueError):
        return None
    if not 0 < account_id <= 0xFFFFFFFF:
        return None
    return (await player_lookup_board(storage, od, chat_id, account_id, stratz, image=False)).text


TEXT_VIEWS = {"lookup": _text_lookup, "together": _text_together, "compare": _text_compare, "records": _text_records, "match": _text_match, "stats": _text_stats, "player": _text_player, "hp": _text_player_heroes,
              "mu": _text_matchups, "rp": _text_roles, "heroes": _text_party_heroes, "hero": _text_hero, "ach": _text_contest}


async def on_text_view(message: Message, storage: Storage, od: OpenDota, args: list[str], stratz=None) -> None:
    """Кнопка «📝 Текстом» под картинкой: тот же отчёт текстом отдельным сообщением, кнопку под фото убираем."""
    view = TEXT_VIEWS.get(args[0]) if args else None
    if view is None:
        return
    values = args[1:]
    if args[0] in {"player", "hp", "rp", "mu"} and values and not (args[0] == "mu" and values[0] == "0"):
        player = _callback_player(storage, message.chat.id, values[0])
        if not player:
            await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
            return
        values[0] = player.display_name
    if not await _reply_board(message, view(storage, od, message.chat.id, values, stratz)):
        return  # Фотография и «Текстом» остаются доступны для повтора.
    try:
        await message.edit_reply_markup(reply_markup=without_text_button(getattr(message, "reply_markup", None)))
    except Exception:
        pass  # старое сообщение / уже изменено — не важно


async def do_player_card(message: Message, storage: Storage, od: OpenDota, name: str, stratz=None) -> None:
    """Карточка игрока картинкой (под ней кнопки игрока и «📝 Текстом»); не вышло — текстом."""
    status = await _progress(message, WAIT, "upload_photo")
    player = storage.get_player(message.chat.id, name)
    try:
        board = await player_board(storage, od, message.chat.id, name, stratz)
    except Exception:
        log.exception("Ошибка сборки карточки игрока для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    if board is None:
        await _delete(status)
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    markup = with_text_button(player_actions(player.account_id), "player", player.account_id) if player else nav_menu()
    await _reply_image(message, board, markup, status)


async def do_find(message: Message, storage: Storage, od: OpenDota, query: str, stratz=None) -> None:
    """Поиск по ID или ссылке: матч — разбор картинкой, игрок (любой, не только из пати) — карточка картинкой."""
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await lookup_board(storage, od, message.chat.id, query, stratz)
    except Exception:
        log.exception("Ошибка поиска по ID для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    if board.kind is None:
        await _delete(status)
        await message.answer(board.text, parse_mode="HTML", reply_markup=nav_menu())
        return
    if board.kind == "match":
        markup = match_photo_buttons(board.match_id, board.focus)
    elif board.tracked:
        markup = with_text_button(player_actions(board.account_id), "player", board.account_id)
    else:
        markup = lookup_buttons(board.account_id)
    await _reply_image(message, board, markup, status)


async def do_records(message: Message, storage: Storage, od: OpenDota, period: str, stratz=None,
                     edit: bool = False) -> None:
    """Рекорды пати картинкой (периоды меняют её на месте, «📝 Текстом» — текстом); не вышло — текстом."""
    await _image_report(message, records_board(storage, od, message.chat.id, period, stratz),
                        with_text_button(records_buttons(period), "records", period), "рекордов", edit=edit)


async def do_matchups(message: Message, storage: Storage, od: Optional[OpenDota], name: Optional[str], period: str,
                      stratz=None, edit: bool = False) -> None:
    """Против каких героев тяжело и с кем в команде лучше (игрок или вся пати) + периоды и «📝 Текстом»."""
    if name and storage.get_player(message.chat.id, name) is None:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await matchups_board(storage, od, message.chat.id, name, period, stratz)
    except Exception:
        log.exception("Ошибка сборки соперников и союзников для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    if board is None:
        await _delete(status)
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    markup = with_text_button(period_buttons("mu", board.account_id, period), "mu", board.account_id, period)
    await _reply_image(message, board, markup, status, edit=edit)


async def do_graph(
    message: Message, storage: Storage, od: OpenDota, period: str, stratz=None, by_games: bool = False
) -> None:
    """График ±MMR по игрокам за период (картинка + кнопки периодов)."""
    if not await _has_players(message, storage):
        return
    status = await _progress(message, WAIT, "upload_photo")
    try:
        result = await render_graph_board(storage, od, message.chat.id, period, stratz, by_games=by_games)
    except Exception:
        logging.getLogger(__name__).exception("Ошибка построения графика для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    if result is None:
        await message.answer("💤 За период игр не было.", reply_markup=graph_buttons(period, by_games))
        await _delete(status)
        return
    png, caption = result
    await _reply_image(message, ImageBoard(caption, png, caption), graph_buttons(period, by_games), status)


async def edit_graph(
    message: Message, storage: Storage, od: OpenDota, period: str, stratz=None, by_games: bool = False
) -> None:
    """Смена периода под графиком: подменяем картинку и подпись в том же сообщении."""
    try:
        result = await render_graph_board(storage, od, message.chat.id, period, stratz, refresh=False, by_games=by_games)
    except Exception:
        logging.getLogger(__name__).exception("Ошибка построения графика для чата %s", message.chat.id)
        return
    try:
        if result is None:
            await message.edit_caption(
                caption="💤 За период игр не было. На графике остался предыдущий период.", reply_markup=graph_buttons(period, by_games)
            )
            return
        png, caption = result
        await _reply_image(message, ImageBoard(caption, png, caption), graph_buttons(period, by_games), edit=True)
    except Exception as exc:
        if "not modified" in str(exc):
            return  # тот же период — картинка не изменилась
        logging.getLogger(__name__).exception("Не удалось сменить период графика")


async def do_contest(message: Message, storage: Storage, od: OpenDota, period: str, stratz=None,
                     edit: bool = False) -> None:
    """Соревнование чата картинкой (периоды меняют её на месте, «📝 Текстом» — текстом); не вышло — текстом."""
    await _image_report(message, contest_board(storage, od, message.chat.id, period, stratz),
                        with_text_button(contest_buttons(period), "ach", period), "соревнования", edit=edit)


async def do_steam(message: Message, storage: Storage, od: OpenDota, name: str) -> None:
    """Аватарка + текущий ник из профиля Steam (через OpenDota) одним сообщением."""
    player = storage.get_player(message.chat.id, name)
    if player is None:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    status = await _progress(message, WAIT)
    try:
        profile = await asyncio.to_thread(od.get_profile, player.account_id)
    except Exception:
        logging.getLogger(__name__).exception("Ошибка загрузки Steam-профиля %s", player.account_id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    await _delete(status)
    caption = render_steam_profile(
        player.display_name, player.account_id, profile,
        rank_label(profile.get("rank_tier"), profile.get("leaderboard_rank")),
    )
    avatar = profile.get("avatarfull")
    if avatar:
        try:
            await message.answer_photo(avatar, caption=caption, parse_mode="HTML", reply_markup=nav_menu())
            return
        except Exception:
            logging.getLogger(__name__).warning("Не удалось отправить аватар %s", avatar, exc_info=True)
    await message.answer(caption, parse_mode="HTML", reply_markup=nav_menu())


# --- команды ------------------------------------------------------------

@router.message(Command("stats"))
@router.message(Command("today"))
async def cmd_stats(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    """/stats — лидерборд; /stats сегодня|неделя|месяц — за период (/today — старый алиас)."""
    _, period = cmd.parse_target_period(command.args or "")
    if period in ("week", "month") and command.command != "today":
        await do_period_stats(message, storage, od, period, stratz)
        return
    today = period == "day" or command.command == "today"
    await do_stats(message, storage, od, stratz, today_only=today)


@router.message(Command("together"))
async def cmd_together(message: Message, storage: Storage, od: OpenDota, stratz=None) -> None:
    await do_together(message, storage, od, stratz)


@router.message(Command("compare"))
@router.message(Command("table"))
async def cmd_compare(message: Message, storage: Storage, od: OpenDota, stratz=None) -> None:
    await do_compare(message, storage, od, stratz)


@router.message(Command("heroes"))
async def cmd_heroes(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    if not await _has_players(message, storage):
        return
    name, period = cmd.parse_target_period(command.args or "")
    if name is None:
        await do_heroes_board(message, storage, od, stratz)
    elif storage.get_player(message.chat.id, name) is not None:
        await do_player_heroes(message, storage, od, name, period, stratz)  # герои + позиции игрока
    elif find_hero(name) is not None:
        await do_hero(message, storage, od, name, period, stratz)
    else:
        await message.answer("🔍 Не нашёл игрока или героя. Пример: /heroes Axe", reply_markup=missing_player_menu())


@router.message(Command("matchups"))
async def cmd_matchups(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    if not await _has_players(message, storage):
        return
    name, period = cmd.parse_target_period(command.args or "")
    await do_matchups(message, storage, od, name, period, stratz)


@router.message(Command("match"))
@router.message(Command("last"))  # /last [игрок] — последний матч: то же, что /match без id
async def cmd_match(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    match_id, name = cmd.parse_match_args(command.args or "")
    if match_id is None and not await _has_players(message, storage):
        return
    if command.command == "last" and match_id is None and name is None:  # /last без аргументов — игра того, кто спросил
        user = getattr(message, "from_user", None)
        mine = next((p for p in storage.list_players(message.chat.id) if user and p.tg_user_id == user.id), None)
        name = mine.display_name if mine else None  # не привязан (/me) — последний матч пати, как у /match
    await do_match(message, storage, od, name, match_id, stratz)


@router.message(Command("roles"))
async def cmd_roles(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    if not await _has_players(message, storage):
        return
    name, period = cmd.parse_target_period(command.args or "")
    if name is None:
        await _ask_player(message, storage, "roles", "Выберите игрока для просмотра позиций:")
    else:
        await do_roles(message, storage, od, name, period, stratz)


@router.message(Command("records"))
async def cmd_records(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    if not await _has_players(message, storage):
        return
    _, period = cmd.parse_target_period(command.args or "")
    await do_records(message, storage, od, period if (command.args or "").strip() else "week", stratz)


@router.message(Command("graph"))
async def cmd_graph(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    _, period = cmd.parse_target_period(command.args or "")
    await do_graph(message, storage, od, period if (command.args or "").strip() else "week", stratz)


@router.message(Command("achievements", "contest"))
async def cmd_achievements(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    if not await _has_players(message, storage):
        return
    _, period = cmd.parse_target_period(command.args or "")
    await do_contest(message, storage, od, period if (command.args or "").strip() else "week", stratz)


SEASON_USAGE = "🤔 Не понял. Формат: /season — зачёт сезона, /season start [дней 7–365], /season end"


async def do_season(message: Message, storage: Storage, od: Optional[OpenDota], stratz=None) -> None:
    """Зачёт идущего сезона картинкой (не вышло — текстом); сезона нет — подсказка, как начать."""
    status = await _progress(message, WAIT, "upload_photo")
    try:
        board = await season_board(storage, od, message.chat.id, stratz)
    except Exception:
        log.exception("Ошибка сборки сезона для чата %s", message.chat.id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    if board is None:
        await _delete(status)
        await message.answer("🏆 Сезона сейчас нет. Начать: /season start [дней] (по умолчанию 30). "
                             "Прошлые сезоны — /hall.", reply_markup=nav_menu())
        return
    await _reply_image(message, board, nav_menu(), status)


@router.message(Command("season"))
async def cmd_season(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    action, days = cmd.parse_season_args(command.args or "")
    chat_id = message.chat.id
    if action == "error":
        await message.answer(SEASON_USAGE)
        return
    if action == "show":
        await do_season(message, storage, od, stratz)
        return
    if not await _can_manage(message, storage):
        return
    tz = storage.get_or_create_chat(chat_id).tz
    now = int(time.time())
    if action == "start":
        season = storage.start_season(chat_id, now, days)
        if season is None:
            current = storage.current_season(chat_id)
            await message.answer(f"⏳ Сезон {current.number} уже идёт до {seasons.date_text(current.planned_end_ts, tz)}. "
                                 "Завершить досрочно: /season end", reply_markup=nav_menu())
            return
        await message.answer(seasons.render_start(season, tz), parse_mode="HTML", reply_markup=nav_menu())
        return
    current = storage.current_season(chat_id)  # action == "end"
    if current is None:
        await message.answer("🏆 Сезона нет — завершать нечего. Начать: /season start", reply_markup=nav_menu())
        return
    result = await asyncio.to_thread(close_season, storage, chat_id, current, now, False)
    if result is None:
        await message.answer("🏆 Сезон уже завершён.", reply_markup=nav_menu())
        return
    await _reply_image(message, await season_end_board(storage, chat_id, result), nav_menu())


@router.message(Command("hall"))
async def cmd_hall(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    tz = storage.get_or_create_chat(message.chat.id).tz
    await message.answer(seasons.render_hall(storage.list_seasons(message.chat.id), tz), parse_mode="HTML",
                         reply_markup=nav_menu())


@router.message(Command("steam"))
async def cmd_steam(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    name = (command.args or "").strip().lstrip("@").strip()
    if not name:
        if await _has_players(message, storage):
            await _ask_player(message, storage, "steam", "Выберите игрока для просмотра Steam-профиля:")
        return
    await do_steam(message, storage, od, name)


@router.message(Command("player"))
async def cmd_player(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    name = (command.args or "").strip().lstrip("@").strip()
    if not name:
        if await _has_players(message, storage):
            await _ask_player(message, storage, "player", "Выберите игрока для просмотра карточки:")
        return
    if storage.get_player(message.chat.id, name) is None and cmd.looks_like_player_id(name):
        await do_find(message, storage, od, f"игрок {name}", stratz)  # не из пати — карточка по ID из OpenDota
        return
    await do_player_card(message, storage, od, name, stratz)


@router.message(Command("find", "search", "id"))
async def cmd_find(message: Message, command: CommandObject, storage: Storage, od: OpenDota, stratz=None) -> None:
    query = (command.args or "").strip()
    if not query:
        await _prompt_find(message)
        return
    await do_find(message, storage, od, query, stratz)


# --- ответы на подсказки кнопок («Добавить», «Задать MMR») ---------------

def _is_reply_to_prompt(message: Message) -> bool:
    reply = message.reply_to_message
    if not (reply and reply.from_user and reply.from_user.is_bot and reply.text and message.text
            and not message.text.startswith("/")):
        return False
    if getattr(message, "bot", None) and reply.from_user.id != message.bot.id:
        return False
    return reply.text.startswith((ADD_PROMPT, HERO_PROMPT, FIND_PROMPT, MATCHID_PROMPT)) or bool(_SETMMR_RE.match(reply.text))


@router.message(F.reply_to_message, F.text, _is_reply_to_prompt)
async def on_prompt_reply(message: Message, storage: Storage, od: OpenDota, stratz=None) -> None:
    prompt = message.reply_to_message.text or ""
    if not _is_reply_to_prompt(message):
        return
    await _delete(message.reply_to_message)
    if prompt.startswith(ADD_PROMPT):
        await do_add(message, storage, od, message.text or "", stratz)
        return
    if prompt.startswith(HERO_PROMPT):
        await do_hero(message, storage, od, (message.text or "").strip(), "all", stratz)
        return
    if prompt.startswith(FIND_PROMPT):
        await do_find(message, storage, od, (message.text or "").strip(), stratz)
        return
    if prompt.startswith(MATCHID_PROMPT):
        match_id, name = cmd.parse_match_args(message.text or "")
        if match_id is None:
            await message.answer("⚠️ ID матча — число из 8+ цифр.")
            return
        await do_match(message, storage, od, name, match_id, stratz)
        return
    # Старый ForceReply не имеет владельца. Не принимаем произвольный ответ за подтверждение.
    await message.answer("Старый ввод закрыт. Новый: /setmmr", reply_markup=nav_menu())


# --- кнопки -------------------------------------------------------------

async def _on_settings(message: Message, storage: Storage, args: list[str], bot=None, user=None,
                       *, personal=False) -> None:
    """Кнопки настроек (`s:<что>:<значение>`): меняем значение и правим сообщение на месте."""
    chat_id = message.chat.id
    chat = storage.get_or_create_chat(chat_id)
    fields = ("mmr_step", "digest_hour", "tz", "notify_steam", "notify_start", "notify_games",
              "notify_weekly", "notify_leaders", "notify_digest", "prefer_text", "admin_only", "tag_mmr")
    before = {k: getattr(chat, k) for k in fields}
    what = args[0] if args else ""
    value = args[1] if len(args) > 1 else ""
    if what == "zones":
        await _InPlace(message).answer("Часовой пояс", reply_markup=timezone_menu(chat))
        return
    if what != "noop" and not await _can_manage(message, storage, user, bot):
        return
    try:
        if what == "step" and int(value) in STEPS:
            storage.set_chat_step(chat_id, int(value))
        elif what == "hour" and value in {"-1", "1"}:
            storage.set_chat_digest_hour(chat_id, (chat.digest_hour + int(value)) % 24)
        elif what == "tz" and 0 <= int(value) < len(TIMEZONES):
            storage.set_chat_tz(chat_id, TIMEZONES[int(value)][1])
        elif what == "steam":
            storage.set_chat_notify_steam(chat_id, not chat.notify_steam)
        elif what == "start":
            storage.set_chat_notify_start(chat_id, not chat.notify_start)
        elif what == "games":
            storage.set_chat_notify_games(chat_id, not chat.notify_games)
        elif what == "weekly":
            storage.set_chat_notify_weekly(chat_id, not chat.notify_weekly)
        elif what == "leaders":
            storage.set_chat_notify_leaders(chat_id, not chat.notify_leaders)
        elif what == "digest":
            storage.set_chat_notify_digest(chat_id, not chat.notify_digest)
        elif what == "images":
            storage.set_chat_prefer_text(chat_id, not chat.prefer_text)
        elif what == "admins":
            storage.set_chat_admin_only(chat_id, not chat.admin_only)
        elif what == "tags":
            storage.set_chat_tag_mmr(chat_id, not chat.tag_mmr)
            if not chat.tag_mmr and bot is not None:  # только что включили — ставим теги сразу
                await sync_member_tags(bot, storage, chat_id, int(time.time()), retry_refused=True)
        elif what != "noop":
            return
    except ValueError:
        return
    chat = storage.get_or_create_chat(chat_id)
    after = {k: getattr(chat, k) for k in fields}
    if what != "noop" and before != after:
        actor = user or getattr(message, "from_user", None)
        storage.record_action("chat.settings_changed", chat_id=chat_id,
                              actor_user_id=getattr(actor, "id", None), actor_name=getattr(actor, "full_name", None),
                              target_type="chat", target_id=str(chat_id), before=before, after=after)
    # Планировщик и команды читают флаги чата, а не таблицу user_settings. В личке держим их согласованными.
    if getattr(message.chat, "type", None) == "private" and user:
        field = {"images": "prefer_text", "steam": "notify_steam", "games": "notify_games"}.get(what)
        if field:
            storage.set_user_setting(user.id, field, getattr(chat, field))
    if personal:
        await _InPlace(message).answer("Личные настройки", reply_markup=profile_menu(chat))
    else:
        await _InPlace(message).answer(render_settings(chat), parse_mode="HTML", reply_markup=settings_menu(chat))


@router.message(Command("status"))
async def cmd_status(message: Message, storage: Storage, od: OpenDota, stratz=None, bot: Optional[Bot] = None) -> None:
    """Состояние бота: внешние сервисы, очереди дозагрузки, свежесть данных. Только админам чата."""
    await do_status(message, storage, od, stratz, bot, getattr(message, "from_user", None))


async def do_status(message: Message, storage: Storage, od: OpenDota, stratz, bot, actor) -> None:
    sender_chat = getattr(message, "sender_chat", None)
    if not await is_chat_admin(bot or getattr(message, "bot", None), message.chat, actor, sender_chat):
        await message.answer(DENIED)
        return
    data = await asyncio.to_thread(collect_status, storage, od, stratz)
    await message.answer(render_status(data), parse_mode="HTML")


@router.message(Command("settings"))
async def cmd_settings(message: Message, storage: Storage) -> None:
    chat = storage.get_or_create_chat(message.chat.id)
    await message.answer(render_settings(chat), parse_mode="HTML", reply_markup=settings_menu(chat))


def _callback_player(storage: Storage, chat_id: int, key: str):
    """У кнопки всегда account_id. В команде приоритет по-прежнему у ника, даже числового."""
    account = cmd.callback_number(key, maximum=0xFFFFFFFF)
    return storage.get_player_by_account_id(chat_id, account) if account else None


async def _on_player(query, message, storage, od, pick, key, stratz, expected_id=None):
    chat_id = message.chat.id
    if pick == "match" and key == "last":
        await do_match(message, storage, od, None, None, stratz)
        return
    if pick == "meoff" and key == "0":
        if message.chat.type == "private":
            await message.answer("Откройте /me в группе.", reply_markup=nav_menu())
        else:
            await _unlink_me(message, storage, query.bot, query.from_user)
        return
    selected = _callback_player(storage, chat_id, key)
    if not selected:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    name = selected.display_name
    if pick == "matches":
        await do_match_list(message, storage, name, 0)
    elif pick in {"heroes", "roles"}:
        action = do_player_heroes if pick == "heroes" else do_roles
        await action(message, storage, od, name, "all", stratz)
    elif pick == "player":
        await do_player_card(message, storage, od, name, stratz)
    elif pick == "steam":
        await do_steam(message, storage, od, name)
    elif pick == "remove":
        await _confirm_remove(message, selected)
    elif pick == "me":
        if message.chat.type == "private":
            await message.answer("Откройте /me в группе.", reply_markup=nav_menu())
        else:
            await _link_me(message, storage, query.bot, query.from_user, selected)
    elif pick == "match":
        await do_match(message, storage, od, name, None, stratz)
    elif pick == "rmyes":
        if expected_id is not None and selected.id != expected_id:
            await message.answer("Профиль добавили заново. Удаление отменено.", reply_markup=nav_menu())
            return
        # Старое подтверждение в чате не содержало ID записи. Запросим новое вместо удаления вслепую.
        date = getattr(message, "date", None)
        if expected_id is None and (getattr(message, "reply_markup", None)
                                    or (date is not None and date.timestamp() < selected.created_ts)):
            await _confirm_remove(message, selected)
            return
        actor = getattr(query, "from_user", None)
        if not await _may_remove(message, storage, selected, actor, getattr(query, "bot", None)):
            return
        # Пока Telegram проверял права, игрок мог быть удалён либо заменён.
        current = _callback_player(storage, chat_id, key)
        if not current or current.id != selected.id or not storage.remove_player(chat_id, current.display_name):
            await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
            return
        storage.record_action("player.removed", chat_id=chat_id, actor_user_id=getattr(actor, "id", None),
                              actor_name=getattr(actor, "full_name", None), target_type="player",
                              target_id=str(current.account_id), metadata={"name": current.display_name})
        await message.answer(f"🗑️ {current.display_name} удалён.", reply_markup=nav_menu())
    elif pick == "setmmr":
        await mmr_pad.open_pad(message, selected, getattr(query, "from_user", None))
    elif pick == "double":
        result = doubles.toggle(storage, chat_id, selected, None, int(time.time()))
        text = doubles.describe(name, result) if result else doubles.NO_MATCH
        await message.answer(text, parse_mode="HTML", reply_markup=nav_menu())


async def _on_page(message, storage, od, stratz, kind, args):
    if kind == "ml" and len(args) in {3, 4} and re.fullmatch(r"[0-9a-f]{12}", args[2]):
        # На открытом матче «Обновить» повторяет его запрос; «Список» по-прежнему возвращает к истории.
        if len(args) == 4:
            kind = "mv"
        args = [*args[:2], *args[3:]]
    if len(args) != (2 if kind == "ml" else 3):
        return
    values = [cmd.callback_number(value, minimum=0) for value in args[1:]]
    if None in values:
        return
    player = _callback_player(storage, message.chat.id, args[0])
    if not player:
        await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
        return
    if kind == "ml":
        await do_match_list(message, storage, player.display_name, values[0])
    elif kind == "mv":
        await do_match_pick(message, storage, od, player.display_name, *values, stratz)
    elif kind == "md" and values[0]:
        await do_match_detail(message, storage, player.display_name, *values)


async def _switch_match(query, storage, od, stratz, args):
    """Поддержка старой кнопки ms: открывает полную карточку именно этого матча."""
    if len(args) != 3 or args[2] not in {"0", "1"}:
        return
    match_id = cmd.callback_number(args[0])
    account = cmd.callback_number(args[1], minimum=0, maximum=0xFFFFFFFF)
    if not match_id or account is None:
        return
    message = query.message
    chat = message.chat.id
    previous = getattr(message, "reply_markup", None)
    if previous and not any(b.callback_data == query.data for row in previous.inline_keyboard for b in row):
        return  # старый callback после перехода на другой матч
    who = storage.get_player_by_account_id(chat, account) if account else None
    status = await _progress(_InPlace(message), WAIT, "upload_photo")
    try:
        board = await match_board(storage, od, chat, who.display_name if who else None, match_id, stratz,
                                  image=True)
    except Exception:
        log.exception("Не удалось переключить вид матча %s", match_id)
        await _delete(status)
        await message.answer(FAILED, reply_markup=nav_menu())
        return
    if board.png is None:
        # При сбое сохраняем уже открытое табло и кнопку повтора. Не удаляем его ради сообщения об ошибке.
        await _delete(status)
        await _send_chunks(message, board.text, nav_menu())
        return
    base = previous or match_photo_buttons(match_id, board.focus)
    markup = without_match_view(base)
    await _reply_image(message, board, markup, status, edit=True)


@router.callback_query(lambda c: bool(c.data) and c.data.split(":")[0] in {"ms", "mm", "m", "pp", "hp", "rp", "mu", "x", "s", "g", "r", "c", "mt", "tx", "mx", "ml", "md", "mv", "lk", "pr", "ad"})
async def on_callback(query: CallbackQuery, storage: Storage, od: OpenDota, stratz=None, owner_user_ids=frozenset()) -> None:
    message = query.message
    kind, args = parse_callback(query.data)
    if message is None or isinstance(message, InaccessibleMessage):
        await query.answer("Сообщение недоступно. Откройте /menu.")
        return
    if kind == "mm":
        await mmr_pad.handle(query, storage, _InPlace(message))
        return
    await query.answer()
    if kind == "x":
        if args != ["close"]:
            return
        await _delete(message)
        return

    if kind == "pr":
        if message.chat.type != "private" or query.from_user is None:
            return
        what = args[0] if len(args) == 1 else ""
        if what in {"steam", "games", "images"}:
            await _on_settings(message, storage, args, getattr(query, "bot", None), query.from_user, personal=True)
        return

    if kind == "ad":
        if message.chat.type != "private" or query.from_user is None or query.from_user.id not in owner_user_ids:
            return
        message = _InPlace(message)
        what = args[0] if args else ""
        if what == "logs":
            rows = storage.list_audit_events(20)
            text = "🧾 <b>Последние действия</b>\n" + "\n".join(
                f"• {time.strftime('%d.%m %H:%M', time.localtime(r['ts']))} {html.escape(str(r['action']))} · {r['actor_user_id'] or 'система'}"
                for r in rows
            ) if rows else "🧾 Журнал действий пуст."
            await message.answer(text, parse_mode="HTML", reply_markup=admin_menu())
        elif what == "chats":
            chats = storage.list_chats()
            await message.answer(f"Активных чатов: <b>{len(chats)}</b>", parse_mode="HTML", reply_markup=admin_menu())
        elif what == "status":
            total = len(storage.list_chats(include_inactive=True))
            await message.answer(f"База доступна · чатов: <b>{total}</b>", parse_mode="HTML", reply_markup=admin_menu())
        else:
            await message.answer("Админ-панель", reply_markup=admin_menu())
        return

    if kind == "s":
        await _on_settings(message, storage, args, getattr(query, "bot", None), getattr(query, "from_user", None))
        return

    if kind == "r":
        period = args[0] if args else "week"
        if period in {"day", "week", "month", "year", "all"}:
            await do_records(message, storage, od, period, stratz, edit=True)  # меняем период на месте
        return

    if kind == "c":
        period = args[0] if args else "week"
        if period in PERIODS_KEYS:
            await do_contest(message, storage, od, period, stratz, edit=True)  # меняем период на месте
        return

    if kind == "ms":
        await _switch_match(query, storage, od, stratz, args)
        return

    if kind == "mx":  # «🎮 Весь матч» под оповещением: тот же разбор, что и /match <id>
        match_id = cmd.callback_number(args[0]) if len(args) in (1, 2) else None
        if not match_id:
            return
        focus = _callback_player(storage, message.chat.id, args[1]) if len(args) == 2 else None
        await do_match(message, storage, od, focus.display_name if focus else None, match_id, stratz)
        return

    if kind == "lk":  # кнопки под карточкой игрока не из пати: «➕ Добавить в пати»
        if len(args) == 2 and args[0] == "add" and args[1].isascii() and args[1].isdigit() and 0 < int(args[1]) <= 0xFFFFFFFF:
            if storage.get_player_by_account_id(message.chat.id, int(args[1])) is not None:
                await message.answer("Этот игрок уже в пати.", reply_markup=nav_menu())
            else:
                await do_add(message, storage, od, args[1], stratz, user=getattr(query, "from_user", None))
        return

    if kind in {"ml", "md", "mv"}:  # список матчей игрока, его матч и карточка — правят то же сообщение
        await _on_page(_InPlace(message), storage, od, stratz, kind, args)
        return

    if kind in {"tx", "mt"}:  # mt — прежний формат кнопки «Текстом» под матчем (сообщения уже в чатах)
        await on_text_view(message, storage, od, args if kind == "tx" else ["match", *args], stratz)
        return

    if kind == "g":
        period = args[0] if args else "week"
        by_games = "n" in args[1:]
        if period in {"day", "week", "month", "year", "all"}:
            if getattr(message, "photo", None):
                await edit_graph(message, storage, od, period, stratz, by_games)  # график меняется на месте
            else:
                await do_graph(_InPlace(message), storage, od, period, stratz, by_games)
        return

    # переход в другой раздел и смена периода правят то же сообщение на месте — чат не засоряется
    if kind in {"m", "pp"}:
        message = _InPlace(message)

    if kind == "m":
        action = args[0] if args else "menu"
        if action in {"menu", "setmmr"}:
            mmr_pad.forget(message.chat.id, _presser(query))
        if action in {"go", "status", "last"}:  # отвечают новым сообщением и зависят от того, кто нажал
            raw, user = query.message, query.from_user
            if action == "go":
                await gather.start(raw, storage, user)
            elif action == "status":
                await do_status(raw, storage, od, stratz, query.bot, user)
            elif await _has_players(raw, storage):
                mine = next((p for p in storage.list_players(raw.chat.id) if p.tg_user_id == user.id), None)
                await do_match(raw, storage, od, mine.display_name if mine else None, None, stratz)
            return
        if action == "menu":
            await message.answer("Меню", reply_markup=main_menu())
        elif action == "c":
            key = args[1] if len(args) > 1 else ""
            if key in CATEGORIES:
                await message.answer(category_title(key), reply_markup=category_menu(key))
            else:
                await message.answer("Меню", reply_markup=main_menu())
        elif action == "season":
            await do_season(message, storage, od, stratz)
        elif action == "hall":
            await message.answer(seasons.render_hall(storage.list_seasons(message.chat.id),
                                                     storage.get_or_create_chat(message.chat.id).tz),
                                 parse_mode="HTML", reply_markup=nav_menu())
        elif action == "matchups":
            if await _has_players(message, storage):
                await do_matchups(message, storage, od, None, "all", stratz)
        elif action == "records":
            if await _has_players(message, storage):
                await do_records(message, storage, od, "week", stratz)
        elif action == "graph":
            if await _has_players(message, storage):
                await do_graph(message, storage, od, "week", stratz)
        elif action == "achv":
            if await _has_players(message, storage):
                await do_contest(message, storage, od, "week", stratz)
        elif action == "profile":
            if message.chat.type != "private":
                await message.answer("👤 Личные настройки доступны только в личном чате с ботом.")
            else:
                await message.answer("Личные настройки", reply_markup=profile_menu(storage.get_or_create_chat(message.chat.id)))
        elif action in {"settings", "tags"}:
            chat = storage.get_or_create_chat(message.chat.id)
            await message.answer(render_settings(chat), parse_mode="HTML", reply_markup=settings_menu(chat))
        elif action == "help":
            await cmd_help(message)
        elif action == "terms":
            await message.answer(TERMS, reply_markup=nav_menu())
        elif action == "inline":
            await cmd_inline(message)
        elif action == "chatmatches":
            await cmd_chatmatches(message, storage)
        elif action == "list":
            await cmd_list(message, storage)
        elif action == "stats":
            await do_stats(message, storage, od, stratz)
        elif action == "today":
            await do_stats(message, storage, od, stratz, today_only=True)
        elif action in {"week", "month"}:
            await do_period_stats(message, storage, od, action, stratz)
        elif action == "compare":
            await do_compare(message, storage, od, stratz)
        elif action == "together":
            await do_together(message, storage, od, stratz)
        elif action == "match":
            await _ask_match(message, storage, _presser(query))
        elif action == "matchid":
            await _prompt_matchid(message)
        elif action == "find":
            await _prompt_find(message)
        elif action == "hero":
            await _prompt_hero(message)
        elif action == "add":
            await _prompt_add(message)
        elif action == "me":
            if message.chat.type == "private":
                await message.answer("Откройте /me в группе.", reply_markup=nav_menu())
            else:
                await _choose_me(message, storage, query.from_user.id)
        elif action in PICK_PROMPTS:
            if await _has_players(message, storage):
                await _ask_player(message, storage, action, PICK_PROMPTS[action], _presser(query))
        return

    if kind == "pp" and len(args) == 3 and args[0] == "rmyes":
        expected_id = cmd.callback_number(args[2])
        if expected_id:
            await _on_player(query, message, storage, od, *args[:2], stratz, expected_id)
        return
    if kind == "pp" and len(args) == 2:
        await _on_player(query, message, storage, od, *args, stratz)
        return

    if kind in {"hp", "rp", "mu"} and len(args) == 2:
        key, period = args
        if period not in {"day", "week", "month", "all"}:
            return
        player = _callback_player(storage, message.chat.id, key)
        if not player and not (kind == "mu" and key == "0"):
            await message.answer(NOT_FOUND_TEXT, reply_markup=missing_player_menu())
            return
        action = {"hp": do_player_heroes, "rp": do_roles, "mu": do_matchups}[kind]
        await action(message, storage, od, player.display_name if player else None, period, stratz, edit=True)


# --- разделы в своих модулях ------------------------------------------------
# Подключаются к этому роутеру: на них действуют те же middleware (удаление сообщения с командой, автопривязка).
from mmrbot import gather, inline  # noqa: E402

router.include_router(doubles.router)
router.include_router(gather.router)
router.include_router(inline.router)
