"""Личные inline-результаты @бот: одна сводка на чат, без запроса статистики к API."""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
from collections import OrderedDict
from typing import Awaitable, Callable, Optional
from weakref import WeakValueDictionary

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BufferedInputFile, InlineQuery, InlineQueryResultArticle, InlineQueryResultCachedPhoto,
    InlineQueryResultsButton, InputTextMessageContent,
)

from mmrbot import service
from mmrbot.card_data import player_caption, player_card
from mmrbot.ids import parse_account_id
from mmrbot.keyboards import inline_result_buttons
from mmrbot.storage import Player, Storage

log = logging.getLogger(__name__)
router = Router()

MAX_RESULTS = 10
MAX_FILES = 256
CACHE_TIME = 15
IMAGE_BUDGET = 2.5
HINT = "Как привязать профиль"
Upload = Callable[[bytes, str], Awaitable[str]]
_file_ids: OrderedDict[str, str] = OrderedDict()
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def visible_players(storage: Storage, user_id: int, query: str, allowed_chats=frozenset()) -> list[tuple[int, Player]]:
    """Точное имя или ID → начало имени → подстрока. Дубли аккаунта схлопываем после ранжирования."""
    needle = query.strip().lstrip("@").casefold()
    try:
        # Только локальный разбор. Ник Steam (/id/…) никогда не вызывает сетевой запрос.
        account = parse_account_id(needle)
    except ValueError:
        account = None
    ranked = []
    for chat_id in storage.user_chats(user_id):
        if allowed_chats and chat_id not in allowed_chats:
            continue
        for player in storage.list_players(chat_id):
            name = player.display_name.casefold()
            if not needle:
                rank = 0 if player.tg_user_id == user_id else 1
            elif player.account_id == account:
                rank = -1
            elif needle == name:
                rank = 0
            elif name.startswith(needle):
                rank = 1
            elif needle in name:
                rank = 2
            else:
                continue
            ranked.append((rank, chat_id, player))

    seen: set[int] = set()
    found = []
    for _, chat_id, player in sorted(ranked, key=lambda item: item[0]):
        if player.account_id in seen:
            continue
        seen.add(player.account_id)
        found.append((chat_id, player))
        if len(found) == MAX_RESULTS:
            break
    return found


def _article(summary) -> InlineQueryResultArticle:
    if summary.games_total:
        stats = (f"{summary.wins_total}–{summary.losses_total} · {summary.winrate:.0%} побед"
                 f" · KDA {summary.kda_ratio:.2f}")
    else:
        stats = "Пока нет рейтинговых матчей"
    caption = player_caption(summary)
    return InlineQueryResultArticle(
        id=f"p:{summary.account_id}", title=summary.display_name, description=stats,
        reply_markup=inline_result_buttons(summary.account_id),
        input_message_content=InputTextMessageContent(message_text=f"{caption}\n{html.escape(stats)}", parse_mode="HTML"),
    )


async def _photo(storage: Storage, player: Player, summary, tz: str, upload: Upload):
    series = await asyncio.to_thread(service._mmr_values, storage, player.chat_id, player.id)
    card = player_card(summary, series=series, absolute=True, tz=tz)
    # Хэш данных, а не PNG: повторный запрос не тратит время на отрисовку и загрузку.
    key = hashlib.sha256(json.dumps(card, sort_keys=True).encode()).hexdigest()
    caption = player_caption(summary)
    async with _locks.setdefault(key, asyncio.Lock()):
        file_id = _file_ids.get(key)
        if not file_id:
            png = await asyncio.to_thread(service._player_png, card)
            file_id = await upload(png, caption)
            if not file_id:
                raise ValueError("Пустой file_id")
            _file_ids[key] = file_id
            if len(_file_ids) > MAX_FILES:
                _file_ids.popitem(last=False)
        else:
            _file_ids.move_to_end(key)
    return InlineQueryResultCachedPhoto(
        id=f"p:{player.account_id}", photo_file_id=file_id, caption=caption, parse_mode="HTML",
        reply_markup=inline_result_buttons(player.account_id),
    )


async def build_results(storage: Storage, user_id: int, query: str, upload: Optional[Upload] = None,
                        allowed_chats=frozenset()) -> list:
    players = await asyncio.to_thread(visible_players, storage, user_id, query, allowed_chats)
    summaries, zones = {}, {}
    for chat_id, _ in players:
        if chat_id not in summaries:
            try:
                data = await service.gather_summaries(storage, None, chat_id, refresh=False, command="player")
                zones[chat_id] = storage.get_or_create_chat(chat_id).tz
                summaries[chat_id] = {s.account_id: s for s in data}
            except Exception:
                log.warning("Inline: не удалось собрать одну из групп", exc_info=True)
                summaries[chat_id] = {}  # не повторять для каждого игрока; другие группы доступны

    entries = [(player, summaries[chat][player.account_id]) for chat, player in players
               if player.account_id in summaries[chat]]
    results = [_article(summary) for _, summary in entries]
    if upload is None:
        return results

    # Не даём одной медленной картинке задержать все остальные. Если времени не хватило,
    # готовые PNG сохраняются, остальные результаты уже собраны как текстовые карточки.
    limit = asyncio.Semaphore(2)

    async def add_photo(index, player, summary):
        async with limit:
            try:
                results[index] = await _photo(storage, player, summary, zones[player.chat_id], upload)
            except Exception:
                log.warning("Inline: фото недоступно, отправляем текст", exc_info=True)

    try:
        async with asyncio.timeout(IMAGE_BUDGET):
            await asyncio.gather(*(add_photo(i, *entry) for i, entry in enumerate(entries)))
    except TimeoutError:
        log.info("Inline: исчерпан бюджет времени на фото")
    return results


@router.inline_query()
async def on_inline(query: InlineQuery, bot: Bot, storage: Storage, inline_cache_chat: Optional[int] = None,
                    allowed_chats=frozenset()) -> None:
    async def upload(png: bytes, caption: str) -> str:
        sent = await bot.send_photo(inline_cache_chat, BufferedInputFile(png, filename="card.png"),
                                    disable_notification=True)
        return sent.photo[-1].file_id

    user_id = query.from_user.id
    results = await build_results(storage, user_id, query.query, upload if inline_cache_chat is not None else None,
                                  allowed_chats)
    button = None
    if not results:
        # Не читаем все составы заново при каждом неполном запросе.
        chats = await asyncio.to_thread(storage.user_chats, user_id)
        if any(not allowed_chats or chat in allowed_chats for chat in chats):
            button = InlineQueryResultsButton(text="Нет результатов. Как искать?", start_parameter="inline")
        else:
            button = InlineQueryResultsButton(text=HINT, start_parameter="me")
    try:
        await query.answer(results, cache_time=CACHE_TIME, is_personal=True, button=button)
    except TelegramBadRequest as exc:
        files = {r.photo_file_id for r in results if isinstance(r, InlineQueryResultCachedPhoto)}
        if not files or "query is too old" in str(exc).lower():
            raise
        for key, file_id in list(_file_ids.items()):
            if file_id in files:
                _file_ids.pop(key, None)
        fallback = await build_results(storage, user_id, query.query, allowed_chats=allowed_chats)
        await query.answer(fallback, cache_time=0, is_personal=True)
