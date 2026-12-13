"""Карточки про героев: герои игрока (+ позиции), любимые герои пати, герой и кто из пати на нём играл.

Чистые функции: данные — словарями (их собирает card_data), иконки героев и аватары — готовыми байтами;
сети и БД нет. Строка героя (`rows`): hero_id, name, games, wins, losses, winrate, kda, imp, gpm.
Позиция (`roles`): position, label, games, wins, losses, winrate, kda.
"""
from __future__ import annotations

from typing import Optional

from mmrbot import cards
from mmrbot.cards import (
    ACCENT, FG, GOLD, ICON_H, ICON_W, MUTED, PAD, PANEL, WIDTH, clean, draw_text, signed,
)
from mmrbot.formatting import plural_games, plural_heroes
from mmrbot.heroes import hero_name

ROW_H, ROW_GAP = 84, cards.ROW_GAP
HEAD_ROW_H = 34
LIMIT = 10
COL_WL, COL_BAR_W = 600, 200
COL_KDA, COL_IMP, COL_GPM = 930, 1038, 1150


def game_results(row: dict) -> tuple[Optional[int], Optional[int], Optional[int], Optional[float]]:
    """Сводка строки. При пропусках не считаем все игры поражениями и не рисуем мнимые 0%."""
    def count(key):
        value = row.get(key)
        return value if type(value) is int and value >= 0 else None

    games, wins, losses = (count(key) for key in ("games", "wins", "losses"))
    if games is None and wins is not None and losses is not None:
        games = wins + losses
    if games == 0:
        return 0, None, None, None
    rate = cards.finite(row.get("winrate"))
    if rate is not None and not 0 <= rate <= 1:
        rate = None
    if games:
        if wins is not None and wins <= games:
            return games, wins, games - wins, rate if rate is not None else wins / games
        if losses is not None and losses <= games:
            return games, games - losses, losses, rate if rate is not None else (games - losses) / games
    return games, None, None, rate


def _percent(rate):
    return f"{round(rate * 100)}%" if rate is not None else "—"


def _games(value):
    return plural_games(value) if type(value) is int and value >= 0 else "—"


def _heads(draw, y: int, first: str, first_x: int) -> int:
    draw_text(draw, (first_x, y + 12), first, 18, MUTED, anchor="lm")
    draw_text(draw, (COL_WL, y + 12), "ПОБЕДЫ · ВИНРЕЙТ", 18, MUTED, anchor="lm")
    for x, text in ((COL_KDA, "KDA"), (COL_IMP, "IMP"), (COL_GPM, "GPM")):
        draw_text(draw, (x, y + 12), text, 18, MUTED, anchor="mm")
    return y + HEAD_ROW_H


def _stat_columns(img, draw, mid: float, row: dict) -> None:
    """Общие колонки строки: победы–поражения с полоской, KDA, IMP, GPM."""
    _, wins, losses, rate = game_results(row)
    score = f"{wins}–{losses}" if wins is not None else "—"
    draw_text(draw, (COL_WL, mid - 14), score, 26, FG, bold=True, anchor="lm", max_w=COL_BAR_W)
    cards.winrate_bar(img, (COL_WL, mid + 10, COL_WL + COL_BAR_W, mid + 22), wins or 0, losses or 0)
    draw_text(draw, (COL_WL + COL_BAR_W + 14, mid + 16), _percent(rate), 22, MUTED, anchor="lm", max_w=66, shrink=18)
    kda, imp, gpm = (cards.finite(row.get(key)) for key in ("kda", "imp", "gpm"))
    draw_text(draw, (COL_KDA, mid), f"{kda:.1f}" if kda is not None else "—", 28, FG, bold=True, anchor="mm",
              max_w=94, shrink=21)
    draw_text(draw, (COL_IMP, mid), signed(imp), 26, cards.delta_color(imp), bold=True, anchor="mm", max_w=96, shrink=21)
    draw_text(draw, (COL_GPM, mid), f"{gpm:.0f}" if gpm is not None else "—", 26, FG, anchor="mm", max_w=106, shrink=21)


def render_player_heroes_image(
    title: str, subtitle: Optional[str], badge: Optional[tuple[str, str]], rows: list, roles: Optional[list] = None,
    icons: Optional[dict] = None, hidden_note: Optional[str] = None, extra_heroes: int = 0, note: Optional[str] = None,
) -> bytes:
    """Герои игрока (до 10) и его позиции → PNG-байты. Без героев и без позиций — шапка и пояснение."""
    icons = icons or {}
    roles = roles or []
    canvas = cards.Canvas(300 + len(rows[:LIMIT]) * (ROW_H + ROW_GAP) + 120 + len(roles) * 64 + 160)
    img, draw = canvas.img, canvas.draw
    y = cards.header(img, draw, title, subtitle, badge)

    if rows:
        y = _heads(draw, y, "ГЕРОЙ", PAD + 60)
        for place, row in enumerate(rows[:LIMIT], start=1):
            cards.panel(img, (PAD, y, WIDTH - PAD, y + ROW_H), PANEL, radius=cards.R_CARD)
            if place == 1:
                cards.edge_stripe(img, PAD, y, y + ROW_H, GOLD)
            mid = y + ROW_H / 2
            cards.place_badge(img, draw, PAD + 30, mid, place, 36)
            hid = row.get("hero_id")
            cards.paste(img, cards.hero_icon(icons.get(hid), hid), PAD + 60, mid - ICON_H / 2)
            tx = PAD + 60 + ICON_W + 20
            draw_text(draw, (tx, mid - 14), clean(row.get("name")) or hero_name(hid), 26, FG, bold=True, anchor="lm",
                      max_w=COL_WL - tx - 20, shrink=21)
            draw_text(draw, (tx, mid + 18), _games(row.get("games")), 20, MUTED, anchor="lm", max_w=354)
            _stat_columns(img, draw, mid, row)
            y += ROW_H + ROW_GAP
        extra_heroes = max(extra_heroes, len(rows) - LIMIT)
        if extra_heroes > 0:
            draw_text(draw, (PAD + 10, y + 16), f"и ещё {extra_heroes} {plural_heroes(extra_heroes)} — полный список текстом", 20, MUTED, anchor="lm")
            y += 40
    elif not roles:
        cards.panel(img, (PAD, y, WIDTH - PAD, y + 110), PANEL, radius=cards.R_CARD)
        draw_text(draw, (PAD + 28, y + 55), "За указанный период игр нет.", 28, MUTED, anchor="lm")
        y += 126
    if hidden_note:
        draw_text(draw, (PAD + 10, y + 18), clean(hidden_note), 20, GOLD, anchor="lm", max_w=WIDTH - 2 * PAD - 20)
        y += 44

    if roles:
        y = _draw_roles(img, draw, y + cards.GAP - ROW_GAP if rows else y, roles, titled=bool(rows))
    if note:
        y = cards.footer(draw, y, note)
    return canvas.png(y)


def _draw_roles(img, draw, y: int, roles: list, titled: bool = True) -> int:
    """Панель позиций. titled=False — без подписи «ПОЗИЦИИ» (карточка и так называется «Позиции · …»)."""
    head = 62 if titled else 14
    h = head + len(roles) * 64 + 8
    cards.panel(img, (PAD, y, WIDTH - PAD, y + h), PANEL, radius=cards.R_CARD)
    if titled:
        draw_text(draw, (PAD + 24, y + 30), "ПОЗИЦИИ", 18, MUTED, bold=True, anchor="lm")
    top = max((game_results(r)[0] or 0 for r in roles), default=1) or 1
    for i, role in enumerate(roles):
        cy = y + head + i * 64 + 26
        games, _, _, rate = game_results(role)
        kda = cards.finite(role.get("kda"))
        position = role.get("position")
        draw_text(draw, (PAD + 24, cy), f"P{position}" if position else "—", 26, GOLD, bold=True, anchor="lm", max_w=60)
        draw_text(draw, (PAD + 90, cy), clean(role.get("label")), 22, FG, anchor="lm", max_w=230)
        cards.bar(img, (PAD + 330, cy - 9, PAD + 630, cy + 9), (games or 0) / top, ACCENT)
        draw_text(draw, (PAD + 652, cy), _games(games), 22, MUTED, anchor="lm", max_w=130, shrink=18)
        draw_text(draw, (COL_KDA - 20, cy), _percent(rate), 26, cards.winrate_color(rate) if rate is not None else MUTED,
                  bold=True, anchor="rm", max_w=85)
        draw_text(draw, (COL_KDA + 10, cy), f"KDA {kda:.1f}" if kda is not None else "KDA —", 22, MUTED,
                  anchor="lm", max_w=250)
    return y + h + 8


# --- любимые герои пати --------------------------------------------------------------------------

PARTY_ROW_H = 112
CELL_X = (330, 640, 950)
CELL_ICON_W, CELL_ICON_H = 80, 45


def render_party_heroes_image(rows: list, icons: Optional[dict] = None, avatars: Optional[dict] = None,
                              note: Optional[str] = None) -> bytes:
    """Любимые герои пати: строка на игрока — аватар, ник и до трёх героев с иконкой, играми и винрейтом.

    rows: name, avatar, heroes [{hero_id, name, games, winrate}].
    """
    icons, avatars = icons or {}, avatars or {}
    canvas = cards.Canvas(260 + len(rows) * (PARTY_ROW_H + ROW_GAP) + 100)
    img, draw = canvas.img, canvas.draw
    y = cards.header(img, draw, "Любимые герои", "топ-3 по числу игр с начала отслеживания")
    for row in rows:
        cards.panel(img, (PAD, y, WIDTH - PAD, y + PARTY_ROW_H), PANEL, radius=cards.R_CARD)
        mid = y + PARTY_ROW_H / 2
        name = clean(row.get("name")) or "Игрок"
        cards.paste(img, cards.avatar(avatars.get(row.get("avatar")), name, 64), PAD + 24, mid - 32)
        draw_text(draw, (PAD + 24 + 64 + 16, mid), name, 26, FG, bold=True, anchor="lm", max_w=170)
        heroes = row.get("heroes") or []
        if not heroes:
            draw_text(draw, (CELL_X[0], mid), "пока нет игр", 22, MUTED, anchor="lm")
        for hero, x in zip(heroes, CELL_X):
            hid = hero.get("hero_id")
            cards.paste(img, cards.hero_icon(icons.get(hid), hid, CELL_ICON_W, CELL_ICON_H, 8), x,
                        mid - CELL_ICON_H / 2)
            tx = x + CELL_ICON_W + 12
            room = WIDTH - PAD - 16 - tx if x == CELL_X[-1] else 205
            draw_text(draw, (tx, mid - 18), clean(hero.get("name")) or hero_name(hid), 20, FG, bold=True, anchor="lm",
                      max_w=room, shrink=18)
            games, _, _, wr = game_results(hero)
            draw_text(draw, (tx, mid + 10), _games(games), 19, MUTED, anchor="lm", max_w=room)
            draw_text(draw, (tx, mid + 34), _percent(wr), 20, cards.winrate_color(wr) if wr is not None else MUTED,
                      bold=True, anchor="lm")
        y += PARTY_ROW_H + ROW_GAP
    if not rows:
        y = cards.empty_panel(img, draw, y, "Игроков пока нет.")
    if note:
        y = cards.footer(draw, y, note)
    return canvas.png(y)


# --- герой и игроки пати на нём -------------------------------------------------------------------

TIMING_H = 150


def _draw_timings(img, draw, y: int, timings: list, item_icons: dict) -> int:
    """Панель «Ключевые предметы»: иконка, средний тайминг покупки и число игр, по которым он посчитан."""
    from mmrbot.alert_image import _item_icon, clock
    cards.panel(img, (PAD, y, WIDTH - PAD, y + TIMING_H), PANEL, radius=cards.R_CARD)
    draw_text(draw, (PAD + 28, y + 30), "КЛЮЧЕВЫЕ ПРЕДМЕТЫ  ·  СРЕДНИЙ ТАЙМИНГ ПОКУПКИ", 20, MUTED, bold=True, anchor="lm")
    cell = (WIDTH - 2 * PAD - 56) / 6
    for i, row in enumerate(timings[:6]):
        if not isinstance(row, dict):
            continue
        x = PAD + 28 + i * cell
        cards.paste(img, _item_icon(item_icons.get(row.get("item_id")), 64, 48, 7), x, y + 58)
        timing = clock(cards.finite(row.get("avg"))) or "—"
        draw_text(draw, (x, y + 124), timing, 26, FG, bold=True, anchor="lm", track=False, max_w=106, shrink=20)
        n = row.get("n")
        if type(n) is int and n >= 0:
            offset = min(cards.text_width(timing, 26, True, False), 106) + 10
            draw_text(draw, (x + offset, y + 126), f"×{n}", 18, MUTED, anchor="lm", track=False,
                      max_w=cell - offset - 8)
    return y + TIMING_H + ROW_GAP


def render_hero_image(
    hero_id, hero_title: str, period_label: str, rows: list, icons: Optional[dict] = None,
    avatars: Optional[dict] = None, note: Optional[str] = None, timings: Optional[list] = None,
    item_icons: Optional[dict] = None,
) -> bytes:
    """Герой: крупная иконка и таблица игроков пати на нём. rows: name, avatar, games, wins, losses, winrate, kda, imp, gpm."""
    icons, avatars = icons or {}, avatars or {}
    canvas = cards.Canvas(420 + len(rows) * (ROW_H + ROW_GAP) + 100 + (TIMING_H + ROW_GAP if timings else 0))
    img, draw = canvas.img, canvas.draw
    big_w, big_h = 224, 126
    cards.paste(img, cards.hero_icon(icons.get(hero_id), hero_id, big_w, big_h, 14), PAD, PAD)
    draw_text(draw, (PAD + big_w + 28, PAD + 38), clean(hero_title), 44, FG, bold=True, anchor="lm", max_w=640)
    draw_text(draw, (PAD + big_w + 28, PAD + 90), "кто из пати играл на этом герое", 24, MUTED, anchor="lm")
    cards.chip(img, draw, WIDTH - PAD, PAD + 30, clean(period_label).upper(), ACCENT, size=22, align="right", pad=18)
    y = PAD + big_h + 28
    if not rows:
        cards.panel(img, (PAD, y, WIDTH - PAD, y + 110), PANEL, radius=cards.R_CARD)
        draw_text(draw, (PAD + 28, y + 55), "На этом герое участники пати не играли.", 26, MUTED, anchor="lm")
        y += 126
    else:
        y = _heads(draw, y, "ИГРОК", PAD + 60)
    for place, row in enumerate(rows, start=1):
        cards.panel(img, (PAD, y, WIDTH - PAD, y + ROW_H), PANEL, radius=cards.R_CARD)
        if place == 1:
            cards.edge_stripe(img, PAD, y, y + ROW_H, GOLD)
        mid = y + ROW_H / 2
        cards.place_badge(img, draw, PAD + 30, mid, place, 36)
        name = clean(row.get("name")) or "Игрок"
        cards.paste(img, cards.avatar(avatars.get(row.get("avatar")), name, 60), PAD + 60, mid - 30)
        draw_text(draw, (PAD + 60 + 60 + 18, mid - 14), name, 26, FG, bold=True, anchor="lm", max_w=COL_WL - 214,
                  shrink=20)
        draw_text(draw, (PAD + 60 + 60 + 18, mid + 18), _games(row.get("games")), 20, MUTED, anchor="lm", max_w=354)
        _stat_columns(img, draw, mid, row)
        y += ROW_H + ROW_GAP
    if timings:
        y = _draw_timings(img, draw, y + 6, timings, item_icons or {})
    if note:
        y = cards.footer(draw, y, note)
    return canvas.png(y)
