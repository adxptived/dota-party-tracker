"""Inline-клавиатуры бота (чистые билдеры, без обработчиков).

Схема callback_data (до 64 байт): `m:<действие>` — главное меню, `m:c:<категория>` — его подменю; `pp:<вид>:<account_id>` —
выбор игрока; `x:close` — удалить сообщение; `r:<период>` — рекорды; `c:<период>` — соревнование чата; `hp:<account_id>:<период>` / `rp:<account_id>:<период>` — герои/позиции с периодом;
`tx:<вид>:<аргументы>` — тот же отчёт текстом (кнопка «📝 Текстом» под любой карточкой-картинкой;
старое `mt:<match_id>:<account_id|0>` = `tx:match:…` понимается для уже отправленных сообщений);
`mx:<match_id>[:<account_id>]` — весь матч картинкой (кнопка под оповещением и под текстовой карточкой матча);
`ml:<account_id>:<смещение>` — список матчей игрока картинкой, `mv:<account_id>:<смещение>:<номер>` — матч
с этим номером на странице (картинкой, на месте), `md:<account_id>:<match_id>:<смещение>` — карточка его матча;
`ms:<match_id>:<account_id|0>:<1|0>` — поддержка кнопок старой сборки;
`lk:add:<account_id>` — добавить в пати игрока, найденного по ID.
"""
from __future__ import annotations

from collections import Counter
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

PERIODS = [("day", "День"), ("week", "Неделя"), ("month", "Месяц"), ("all", "Всё")]

# Главное меню: сверху самое частое (последний матч, матчи игрока, рейтинг) — в одно нажатие, ниже разделы
# (`m:c:<ключ>`, подписаны «›» — за ними подменю). Каждое действие `m:<действие>` — ровно в одном месте.
CATEGORIES = {
    "stats": ("Статистика", [
        [("Сегодня", "today"), ("Неделя", "week"), ("Месяц", "month")],
        [("Сравнить", "compare"), ("Вместе", "together")],
        [("Динамика MMR", "graph")],
    ]),
    "players": ("Игроки", [
        [("Профиль", "player"), ("Steam", "steam")],
        [("Герои и позиции", "heroes")],
        [("Матчапы", "matchups"), ("Найти героя", "hero")],
        [("Разбор матча", "match"), ("Поиск по ID", "find")],
    ]),
    "records": ("Достижения", [
        [("Рекорды", "records"), ("Зачёт", "achv")],
        [("Сезон", "season"), ("Зал славы", "hall")],
    ]),
    "party": ("Пати", [
        [("Собрать пати", "go"), ("Состав", "list")],
        [("Добавить", "add"), ("Удалить", "remove")],
        [("Изменить MMR", "setmmr"), ("×2 Дабл-даун", "double")],
        [("Это я", "me"), ("История", "chatmatches")],
        [("Состояние бота", "status")],
    ]),
}


def _section(key: str) -> tuple[str, str]:
    return f"{CATEGORIES[key][0]} ›", f"c:{key}"


_MAIN = [
    [("Последний матч", "last"), ("Матчи игрока", "matches")],
    [("Рейтинг", "stats"), _section("stats")],
    [_section("players"), _section("records")],
    [_section("party"), ("Настройки", "settings")],
    [("Справка", "help")],
]
_CLOSE = ("Закрыть ×", "x:close")


STEPS = [10, 20, 25, 30, 50]
TIMEZONES = [
    ("Москва", "Europe/Moscow"), ("Киев", "Europe/Kyiv"), ("Минск", "Europe/Minsk"), ("Алматы", "Asia/Almaty"),
    ("Самара", "Europe/Samara"), ("Екатеринбург", "Asia/Yekaterinburg"),
    ("Новосибирск", "Asia/Novosibirsk"), ("Владивосток", "Asia/Vladivostok"),
]


def settings_menu(chat) -> InlineKeyboardMarkup:
    """Настройки чата: шаг MMR, час сводки, часовой пояс, оповещения Steam (`s:<что>:<значение>`)."""
    def btn(text, data):
        return InlineKeyboardButton(text=text, callback_data=data)

    rows = [
        [btn(f"• ±{n}" if n == chat.mmr_step else f"±{n}", f"s:step:{n}") for n in STEPS],
        [btn("◀️ −1 ч", "s:hour:-1"), btn(f"⏰ {chat.digest_hour:02d}:00", "s:noop"), btn("+1 ч ▶️", "s:hour:1")],
    ]
    city = next((name for name, zone in TIMEZONES if zone == chat.tz), chat.tz)
    rows.append([btn(f"Часовой пояс · {city} ›", "s:zones")])

    def toggle(label, action, state):
        return btn(f"{'✓' if state else '○'} {label}", f"s:{action}")

    rows += [
        [toggle("Имя и аватар Steam", "steam", chat.notify_steam)],
        [toggle("Итог матча", "games", chat.notify_games), toggle("Лидеры", "leaders", chat.notify_leaders)],
        [toggle("За день", "digest", chat.notify_digest), toggle("За неделю", "weekly", chat.notify_weekly)],
        [btn(f"🖼 Отчёты: {'текстом' if chat.prefer_text else 'картинками'}", "s:images")],
        [btn("Теги MMR: " + ("вкл" if chat.tag_mmr else "выкл"), "s:tags"), btn("Только админы" if chat.admin_only else "Все участники", "s:admins")],
    ]
    rows.append(nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def timezone_menu(chat) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text=("• " if zone == chat.tz else "") + label, callback_data=f"s:tz:{i}")
               for i, (label, zone) in enumerate(TIMEZONES)]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text="‹ Настройки", callback_data="m:settings"), nav_row()[1]])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def inline_menu(*, private: bool = False) -> InlineKeyboardMarkup:
    """Нативный выбор адресата: бот ничего не отправляет за пользователя."""
    rows = [[InlineKeyboardButton(text="В этом чате", switch_inline_query_current_chat=""),
             InlineKeyboardButton(text="В другом чате ↗", switch_inline_query="")]]
    if not private:
        rows.append([InlineKeyboardButton(text="Мой профиль в пати", callback_data="m:me"),
                     InlineKeyboardButton(text="Игроки", callback_data="m:player")])
    rows.append([InlineKeyboardButton(text="Поиск по ID", callback_data="m:find"),
                 InlineKeyboardButton(text="Команды", callback_data="m:help")])
    rows.append(nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def empty_party_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Добавить игрока", callback_data="m:add"),
         InlineKeyboardButton(text="Поиск по ID", callback_data="m:find")],
        nav_row(),
    ])


def missing_player_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Список пати", callback_data="m:list"),
         InlineKeyboardButton(text="Поиск по ID", callback_data="m:find")],
        nav_row(),
    ])


def mmr_retry_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Начать ввод заново", callback_data="m:setmmr")],
        nav_row(),
    ])


def inline_result_buttons(account_id: int) -> InlineKeyboardMarkup:
    # У inline-сообщения нет идентификатора чата. Не вешаем на него callback чужого чата.
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="OpenDota ↗", url=f"https://www.opendota.com/players/{account_id}"),
         InlineKeyboardButton(text="Dotabuff ↗", url=f"https://www.dotabuff.com/players/{account_id}")],
        [InlineKeyboardButton(text="Найти другого", switch_inline_query_current_chat="")],
    ])


def help_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Термины", callback_data="m:terms"),
         InlineKeyboardButton(text="Поделиться", callback_data="m:inline")],
        nav_row(),
    ])


PERIODS_RECORDS = [("day", "День"), ("week", "Неделя"), ("month", "Месяц"), ("year", "Год"), ("all", "Всё")]
GRAPH_PERIODS = PERIODS_RECORDS  # у графика те же периоды, что у рекордов (включая год)


def _period_row(prefix: str, current: str, labels=PERIODS_RECORDS, suffix: str = "") -> list[InlineKeyboardButton]:
    """Все переключатели используют одну отметку выбора и одинаковые заголовки."""
    return [
        InlineKeyboardButton(text=f"• {label}" if key == current else label, callback_data=f"{prefix}:{key}{suffix}")
        for key, label in labels
    ]


def records_buttons(current: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[_period_row("r", current), nav_row()])


def contest_buttons(current: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[_period_row("c", current), nav_row()])


def graph_buttons(current: str, by_games: bool = False) -> InlineKeyboardMarkup:
    """Периоды графика (текущий отмечен «•») + переключатель оси X (время/игры) + навигация."""
    suffix = ":n" if by_games else ""
    row = _period_row("g", current, GRAPH_PERIODS, suffix)
    toggle = InlineKeyboardButton(
        text="🕒 По времени" if by_games else "🔢 По играм",
        callback_data=f"g:{current}" if by_games else f"g:{current}:n",
    )
    return InlineKeyboardMarkup(inline_keyboard=[row, [toggle], nav_row()])


def nav_row() -> list[InlineKeyboardButton]:
    """Навигация под отчётом: назад в меню (старое сообщение удаляется) и закрыть."""
    return [
        InlineKeyboardButton(text="‹ Меню", callback_data="m:menu"),
        InlineKeyboardButton(text=_CLOSE[0], callback_data=_CLOSE[1]),
    ]


def nav_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[nav_row()])


def profile_menu(settings) -> InlineKeyboardMarkup:
    def btn(text, data):
        return InlineKeyboardButton(text=text, callback_data=data)
    rows = [
        [btn(f"🔔 Смена Steam-авы: {'вкл' if settings.notify_steam else 'выкл'}", "pr:steam")],
        [btn(f"🎮 Новые матчи: {'вкл' if settings.notify_games else 'выкл'}", "pr:games")],
        [btn(f"🖼 Отчёты: {'текстом' if settings.prefer_text else 'картинками'}", "pr:images")],
        nav_row(),
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Состояние", callback_data="ad:status"),
         InlineKeyboardButton(text="🧾 Логи", callback_data="ad:logs")],
        [InlineKeyboardButton(text="👥 Чаты", callback_data="ad:chats")],
        nav_row(),
    ])


def main_menu() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=t, callback_data=f"m:{a}") for t, a in row] for row in _MAIN]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def category_title(key: str) -> str:
    return CATEGORIES[key][0]


def category_menu(key: str) -> InlineKeyboardMarkup:
    """Подменю раздела: его действия + «В меню»/«Закрыть»."""
    rows = [[InlineKeyboardButton(text=t, callback_data=f"m:{a}") for t, a in row] for row in CATEGORIES[key][1]]
    rows.append(nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _button_name(text: str) -> str:
    label = " ".join(text.split()) or "Игрок"
    return label if len(label) <= 19 else label[:18] + "…"


def players_picker(players, kind: str, per_row: int = 2, extra=None, me: Optional[int] = None) -> InlineKeyboardMarkup:
    """Кнопки с именами игроков → `pp:<kind>:<account_id>`; extra — доп. ряды; внизу «В меню».

    me — account_id того, кто нажал (если он привязан через /me): его кнопка первая и с «🙋», чтобы не искать себя."""
    players = sorted(players, key=lambda p: p.account_id != me) if me else list(players)
    labels = [_button_name(p.display_name) for p in players]
    counts = Counter(labels)
    buttons = []
    for p, label in zip(players, labels):
        if counts[label] > 1:  # одинаковые начала длинных ников не должны вести к случайному выбору
            suffix = f"… #{p.account_id}"
            label = label[:19 - len(suffix)] + suffix
        buttons.append(InlineKeyboardButton(text=("🙋 " if p.account_id == me else "") + label,
                                           callback_data=f"pp:{kind}:{p.account_id}"))
    per_row = min(4, max(1, per_row))
    rows = [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]
    rows += extra or []
    rows.append(nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_remove(account_id: int, player_id: Optional[int] = None) -> InlineKeyboardMarkup:
    """Для новых подтверждений привязываем кнопку к конкретной записи, не только к Steam ID."""
    target = f"pp:rmyes:{account_id}" + (f":{player_id}" if player_id is not None else "")
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Удалить навсегда", callback_data=target),
        InlineKeyboardButton(text="Отмена", callback_data="m:menu"),
    ]])


def period_buttons(prefix: str, account_id: int, current: str) -> InlineKeyboardMarkup:
    """Ряд периодов (текущий отмечен «•») + «К игрокам»/«В меню»."""
    rows = [_period_row(f"{prefix}:{account_id}", current, PERIODS)]
    other = {"hp": ("rp", "Позиции"), "rp": ("hp", "Герои")}.get(prefix)
    if other:
        rows.append([InlineKeyboardButton(text=other[1], callback_data=f"{other[0]}:{account_id}:{current}")])
    rows.append(nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


STATS_TABS = [("stats", "Топ"), ("today", "День"), ("week", "Неделя"), ("month", "Месяц")]


def stats_tabs(current: str) -> InlineKeyboardMarkup:
    """Переключатель отчётов под рейтингом (текущий отмечен «•») + навигация; `m:<действие>`."""
    row = _period_row("m", current, STATS_TABS)
    return InlineKeyboardMarkup(inline_keyboard=[row, nav_row()])


def player_actions(account_id: int) -> InlineKeyboardMarkup:
    """Под карточкой игрока: матчи (чаще всего нужны — первыми), герои, позиции, Steam (`pp:<вид>:<account_id>`)."""
    def btn(text, kind):
        return InlineKeyboardButton(text=text, callback_data=f"pp:{kind}:{account_id}")

    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("Матчи", "matches"), btn("Герои", "heroes")],
        [btn("Позиции", "roles"), btn("Steam", "steam")],
        [btn("Изменить MMR", "setmmr"), btn("Последний матч", "match")],
        nav_row(),
    ])


TEXT_BUTTON = "📝 Текстом"


def text_button(kind: str, *args) -> InlineKeyboardButton:
    """«📝 Текстом»: `tx:<вид>:<аргументы>` (≤ 64 байт — иначе Telegram отклонит всю клавиатуру)."""
    data = ":".join(["tx", kind, *(str(a) for a in args)])
    if len(data.encode("utf-8")) > 64:
        raise ValueError(f"callback_data длиннее 64 байт: {data}")
    return InlineKeyboardButton(text=TEXT_BUTTON, callback_data=data)


def _is_text_button(button) -> bool:
    return (getattr(button, "callback_data", None) or "").startswith(("tx:", "mt:"))


def with_text_button(markup: Optional[InlineKeyboardMarkup], kind: str, *args) -> InlineKeyboardMarkup:
    """Добавляет ряд «📝 Текстом» перед последним (навигационным) рядом; без клавиатуры — отдельный ряд."""
    rows = [list(row) for row in markup.inline_keyboard] if markup is not None else []
    rows.insert(max(len(rows) - 1, 0), [text_button(kind, *args)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def without_text_button(markup: Optional[InlineKeyboardMarkup]) -> Optional[InlineKeyboardMarkup]:
    """Убирает «📝 Текстом» (новый и старый формат) и опустевшие ряды: текст уже отправлен, второй раз не нужен."""
    if markup is None:
        return None
    rows = [[b for b in row if not _is_text_button(b)] for row in markup.inline_keyboard]
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


def without_match_view(markup):
    """Старая кнопка ms: больше не нужна: у матча одна полная карточка."""
    if not markup:
        return markup
    rows = [[b for b in row if not (b.callback_data or "").startswith("ms:")] for row in markup.inline_keyboard]
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


def match_photo_buttons(match_id: int, focus, text_shown: bool = False, full: bool = False) -> InlineKeyboardMarkup:
    """Под картинкой матча: «Текстом» (`tx:match:<match_id>:<account_id|0>`), ссылка на Dotabuff, навигация.

    text_shown — текст уже отправлен: кнопку «Текстом» убираем, чтобы не плодить дубли.
    full — под карточкой одного игрока (картинки нет): добавляем «🎮 Весь матч».
    """
    row = [InlineKeyboardButton(text="Dotabuff ↗", url=f"https://www.dotabuff.com/matches/{match_id}")]
    if not text_shown:
        row.insert(0, text_button("match", match_id, focus or 0))
    rows = [row, nav_row()]
    if full:
        rows.insert(0, [full_match_button(match_id, focus)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def lookup_buttons(account_id: int) -> InlineKeyboardMarkup:
    """Под карточкой игрока не из пати: «Текстом», «➕ Добавить в пати», ссылки на OpenDota и Dotabuff, навигация."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [text_button("lookup", account_id),
         InlineKeyboardButton(text="В пати +", callback_data=f"lk:add:{account_id}")],
        [InlineKeyboardButton(text="OpenDota ↗", url=f"https://www.opendota.com/players/{account_id}"),
         InlineKeyboardButton(text="Dotabuff ↗", url=f"https://www.dotabuff.com/players/{account_id}")],
        nav_row(),
    ])


MATCHES_PAGE = 10


def full_match_button(match_id: int, focus=None) -> InlineKeyboardButton:
    """«🎮 Весь матч» (`mx:<match_id>[:<account_id>]`): все 10 игроков картинкой, игрок focus подсвечен."""
    return InlineKeyboardButton(text="Весь матч", callback_data=f"mx:{match_id}" + (f":{focus}" if focus else ""))


def match_list_buttons(account_id: int, offset: int, count: int, total: int, current: Optional[int] = None,
                       match_id: Optional[int] = None, *, snapshot: Optional[str] = None) -> InlineKeyboardMarkup:
    """Под картинкой матчей игрока: цифры 1…N (`mv:<account_id>:<смещение>:<номер>`) открывают матч с этим номером
    на месте; «◀️ ▶️» листают страницы (`ml:`). current/match_id — открыт матч: его цифра отмечена «•», рядом
    «📝 Текстом», Dotabuff и «📋 Список»."""
    numbers = [InlineKeyboardButton(text=f"• {n}" if n == current else str(n),
                                    callback_data=f"mv:{account_id}:{offset}:{n}") for n in range(1, count + 1)]
    rows = [numbers[i:i + 5] for i in range(0, len(numbers), 5)]
    if current is not None and match_id is not None:
        rows.append([text_button("match", match_id, account_id),
                     InlineKeyboardButton(text="Dotabuff ↗", url=f"https://www.dotabuff.com/matches/{match_id}"),
                     InlineKeyboardButton(text="Список", callback_data=f"ml:{account_id}:{offset}")])
    pager = []
    if offset > 0:
        pager.append(InlineKeyboardButton(text="‹ Новее", callback_data=f"ml:{account_id}:{max(offset - MATCHES_PAGE, 0)}"))
    if snapshot:
        refresh = f"ml:{account_id}:{offset}:{snapshot}" + (f":{current}" if current else "")
        pager.append(InlineKeyboardButton(text="↻ Обновить", callback_data=refresh))
    if offset + MATCHES_PAGE < total:
        pager.append(InlineKeyboardButton(text="Старше ›", callback_data=f"ml:{account_id}:{offset + MATCHES_PAGE}"))
    if pager:
        rows.append(pager)
    rows.append(nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def match_card_buttons(account_id: int, match_id: int, offset: int = 0) -> InlineKeyboardMarkup:
    """Под карточкой матча игрока: весь матч, Dotabuff, назад к списку."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [full_match_button(match_id, account_id),
         InlineKeyboardButton(text="Dotabuff ↗", url=f"https://www.dotabuff.com/matches/{match_id}")],
        [InlineKeyboardButton(text="‹ К списку", callback_data=f"ml:{account_id}:{offset}")],
        nav_row(),
    ])


DOUBLE_ON, DOUBLE_OFF = "✅ ×2", "×2"


def double_button(match_id: int, account_id: int, name: str, on: bool) -> InlineKeyboardButton:
    """«×2 Вася» — игра с дабл-дауном (`dd:<match_id>:<account_id>`); отмечена — «✅ ×2 Вася»."""
    label = name if len(name) <= 14 else name[:13] + "…"
    return InlineKeyboardButton(text=f"{DOUBLE_ON if on else DOUBLE_OFF} {label}", callback_data=f"dd:{match_id}:{account_id}")


def alert_buttons(match_id: int, doubles: Optional[list] = None) -> InlineKeyboardMarkup:
    """Под оповещением о матче: весь матч картинкой (`mx:<match_id>`), ссылка на Dotabuff и «×2» по игрокам.

    doubles — [(account_id, имя, отмечен ли дабл-даун)]: по кнопке на игрока, по две в ряд.
    """
    rows = [[
        InlineKeyboardButton(text="🎮 Весь матч", callback_data=f"mx:{match_id}"),
        InlineKeyboardButton(text="🔗 Dotabuff", url=f"https://www.dotabuff.com/matches/{match_id}"),
    ]]
    buttons = [double_button(match_id, account, name, on) for account, name, on in doubles or []]
    rows += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def list_actions() -> InlineKeyboardMarkup:
    """Под списком игроков: управление составом."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить", callback_data="m:add"),
         InlineKeyboardButton(text="Изменить MMR", callback_data="m:setmmr")],
        [InlineKeyboardButton(text="🗑️ Удалить", callback_data="m:remove")],
        nav_row(),
    ])


def parse_callback(data: str) -> tuple[str, list[str]]:
    parts = (data or "").split(":")
    return parts[0], parts[1:]
