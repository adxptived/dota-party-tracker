"""Одноразовая цифровая клавиатура вместо ForceReply.

Цифры никогда не берём из callback_data целиком. В чате кнопки видны всем,
но сессия привязана к автору, сообщению, чату и конкретной записи игрока.
После перезапуска старые клавиши не могут изменить MMR.
"""
from __future__ import annotations

import asyncio
import html
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from mmrbot.commands import MMR_MAX, parse_mmr_value
from mmrbot.formatting import render_mmr_set
from mmrbot.keyboards import main_menu, mmr_retry_menu, nav_menu
from mmrbot.texts import NOT_FOUND
from mmrbot.tracker import set_player_mmr

TTL = 300
CAPACITY = 512
EXPIRED = "Ввод закрыт. Откройте /setmmr ещё раз."


@dataclass
class Entry:
    chat: int
    owner: int
    account: int
    player_id: int
    message_id: int | None
    anchor: tuple[int, int | None] = (0, None)
    token: str = field(default_factory=lambda: secrets.token_urlsafe(9))
    until: float = field(default_factory=lambda: time.monotonic() + TTL)
    digits: str = ""
    revision: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_entries: OrderedDict[str, Entry] = OrderedDict()


def keyboard(entry: Entry) -> InlineKeyboardMarkup:
    def key(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=label, callback_data=f"mm:{entry.token}:{entry.revision}:{action}")

    rows = [[key(v, v) for v in digits] for digits in ("123", "456", "789")]
    rows.append([key("Стереть", "clear"), key("0", "0"), key("⌫", "del")])
    rows.append([key("Отмена", "cancel"), key("✓ Сохранить", "save")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def prompt(name: str, digits: str, previous: int | None = None) -> str:
    last = f"\nРанее задано: {previous}" if previous is not None else ""
    return f"<b>{html.escape(name)}</b> · Новый MMR{last}\n<code>{digits or '—'}</code>"


def forget(chat: int, owner: int) -> None:
    """При повторном входе тот же пользователь не оставляет старый активный экран."""
    now = time.monotonic()
    for token, item in list(_entries.items()):
        if item.until <= now or (item.chat == chat and item.owner == owner):
            _entries.pop(token, None)


async def open_pad(message, player, user) -> None:
    if not user or not getattr(user, "id", None):
        await message.answer("Введите /setmmr имя число", reply_markup=nav_menu())
        return
    chat = message.chat.id
    forget(chat, user.id)
    entry = Entry(chat, user.id, player.account_id, player.id, getattr(message, "message_id", None),
                  anchor=(player.anchor_ts, player.anchor_mmr))
    while len(_entries) >= CAPACITY:
        _entries.popitem(last=False)
    _entries[entry.token] = entry
    try:
        sent = await message.answer(prompt(player.display_name, "", player.anchor_mmr), parse_mode="HTML", reply_markup=keyboard(entry))
        entry.message_id = getattr(sent, "message_id", entry.message_id)
    except Exception:
        _entries.pop(entry.token, None)
        raise


def _advance(digits: str, action: str) -> str:
    if action == "del":
        return digits[:-1]
    if action == "clear":
        return ""
    if len(action) != 1 or action not in "0123456789":
        raise ValueError("Неизвестная кнопка.")
    value = int(digits + action)
    if value > MMR_MAX:
        raise ValueError(f"Максимум {MMR_MAX} MMR.")
    return str(value)


async def _ack(query, text=None) -> None:
    try:
        if text:
            await query.answer(text)
        else:
            await query.answer()
    except TelegramBadRequest:
        # Просроченный callback не должен мешать обновлению уже сохранённого результата.
        pass


async def handle(query, storage, screen) -> None:
    """screen умеет редактировать на месте и отправить новое сообщение при необходимости."""
    fields = (query.data or "").split(":")
    entry = _entries.get(fields[1]) if len(fields) == 4 else None
    if entry is None or screen is None or entry.chat != screen.chat.id:
        await _ack(query, EXPIRED)
        return
    if entry.owner != getattr(query.from_user, "id", None):
        await _ack(query, "Это чужой ввод. Ваш: /setmmr")
        return
    async with entry.lock:
        if _entries.get(entry.token) is not entry or entry.message_id != getattr(screen, "message_id", None):
            await _ack(query, EXPIRED)
            return
        if entry.until <= time.monotonic():
            _entries.pop(entry.token, None)
            await _ack(query, EXPIRED)
            await screen.answer("Время ввода истекло. MMR не изменён.", reply_markup=mmr_retry_menu())
            return
        if fields[2] != str(entry.revision):
            await _ack(query, "Экран уже обновлён.")
            return
        action = fields[3]
        if action == "cancel":
            _entries.pop(entry.token, None)
            await _ack(query)
            await screen.answer("Меню", reply_markup=main_menu())
            return
        player = storage.get_player_by_account_id(entry.chat, entry.account)
        if not player or player.id != entry.player_id:
            _entries.pop(entry.token, None)
            await _ack(query)
            await screen.answer(NOT_FOUND, reply_markup=nav_menu())
            return
        if entry.anchor != (player.anchor_ts, player.anchor_mmr):
            # Изменение другим участником, в том числе в ту же секунду: старая клавиатура больше не годится.
            _entries.pop(entry.token, None)
            await _ack(query)
            await screen.answer("MMR уже изменили. Ваш ввод не сохранён.", reply_markup=mmr_retry_menu())
            return
        if action == "save":
            try:
                value = parse_mmr_value(entry.digits)
            except ValueError:
                await _ack(query, "Сначала наберите MMR.")
                return
            # До первого await: параллельный повтор не создаст вторую запись в журнале.
            before, after = set_player_mmr(storage, entry.chat, player, value, int(time.time()))
            _entries.pop(entry.token, None)
            await _ack(query, "MMR сохранён")
            await screen.answer(render_mmr_set(player.display_name, value, before, after),
                                parse_mode="HTML", reply_markup=nav_menu())
            return
        try:
            updated = _advance(entry.digits, action)
        except ValueError as exc:
            await _ack(query, str(exc))
            return
        await _ack(query)
        if updated == entry.digits or _entries.get(entry.token) is not entry:
            return
        old = entry.digits
        entry.digits = updated
        entry.revision += 1
        try:
            sent = await screen.answer(prompt(player.display_name, updated, player.anchor_mmr), parse_mode="HTML",
                                       reply_markup=keyboard(entry))
            entry.message_id = getattr(sent, "message_id", entry.message_id)
        except Exception:
            entry.digits = old
            entry.revision -= 1
            raise
