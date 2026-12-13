"""Рекорды пати картинкой (/records): плитки 2 в ряд — иконка героя, показатель, значение, игрок и дата;
внизу широкая плитка «Лучшая серия побед».

Чистая функция: данные — словарями (их собирает card_data.record_tiles), иконки героев — готовыми байтами;
сети и БД нет. Рекорд: label, value, player, hero_id, date, anti (антирекорд — красным).
"""
from __future__ import annotations

from typing import Optional

from mmrbot import cards
from mmrbot.cards import ACCENT, FG, GOLD, ICON_H, ICON_W, LOSS, MUTED, PAD, PANEL, WIDTH, clean, draw_text

TILE_H, GAP = 128, cards.GAP
PER_ROW = 2
LIMIT = 12
TILE_W = (WIDTH - 2 * PAD - GAP * (PER_ROW - 1)) / PER_ROW


def render_records_image(
    period_label: str, records: list, streak: Optional[tuple[str, int]] = None, icons: Optional[dict] = None,
    note: Optional[str] = None,
) -> bytes:
    """Рекорды пати → PNG-байты. streak: (имя, длина); нет рекордов — шапка и пояснение."""
    icons = icons or {}
    records = records[:LIMIT]
    rows = (len(records) + PER_ROW - 1) // PER_ROW
    canvas = cards.Canvas(260 + rows * (TILE_H + GAP) + 140 + (60 if note else 0))
    img, draw = canvas.img, canvas.draw
    y = cards.header(img, draw, "Рекорды пати", "лучшая отдельная игра по каждому показателю", (clean(period_label).upper(), ACCENT))

    has_streak = bool(streak and len(streak) == 2 and type(streak[1]) is int and streak[1] >= 2)
    if not records and not has_streak:
        cards.panel(img, (PAD, y, WIDTH - PAD, y + 110), PANEL, radius=cards.R_CARD)
        draw_text(draw, (PAD + 28, y + 55), "За период нет данных — нужны сыгранные игры.", 26, MUTED, anchor="lm",
                  max_w=WIDTH - 2 * PAD - 56)
        y += 126
    for i, rec in enumerate(records):
        x0 = PAD + (i % PER_ROW) * (TILE_W + GAP)
        y0 = y + (i // PER_ROW) * (TILE_H + GAP)
        _draw_tile(img, draw, x0, y0, rec, icons)
    y += rows * (TILE_H + GAP)

    if has_streak:
        y = _draw_streak(img, draw, y, streak)
    if note:
        y = cards.footer(draw, y, note)
    return canvas.png(y)


def _draw_tile(img, draw, x0: float, y0: float, rec: dict, icons: dict) -> None:
    anti = bool(rec.get("anti"))
    cards.panel(img, (x0, y0, x0 + TILE_W, y0 + TILE_H), cards.mix(PANEL, LOSS, 0.08) if anti else PANEL, radius=cards.R_CARD)
    if anti:
        cards.edge_stripe(img, x0, y0, y0 + TILE_H, LOSS)
    mid = y0 + TILE_H / 2
    hero_id = rec.get("hero_id")
    level, plus = rec.get("level"), rec.get("plus_xp")
    top = mid - (ICON_H + cards.hero_badges_height(level, plus)) / 2
    cards.paste(img, cards.hero_icon(icons.get(hero_id), hero_id), x0 + 20, top)
    cards.portrait_levels(img, draw, x0 + 20, top, ICON_W, ICON_H, level, plus)
    tx = x0 + 20 + ICON_W + 20
    room = TILE_W - (tx - x0) - 18
    cards.caption(draw, (tx, y0 + 28), rec.get("label"), max_w=room)
    value = rec.get("value")
    label = clean(value) if isinstance(value, str) or cards.finite(value) is not None else ""
    draw_text(draw, (tx, y0 + 66), label or "—", 34, LOSS if anti else GOLD, bold=True, anchor="lm", max_w=room, shrink=24)
    date = clean(rec.get("date"))
    date_w = min(cards.text_width(date, 20) + 16, room / 2) if date else 0
    draw_text(draw, (tx, y0 + 105), clean(rec.get("player")), 20, FG, anchor="lm", max_w=room - date_w)
    if date:
        draw_text(draw, (x0 + TILE_W - 18, y0 + 105), date, 20, MUTED, anchor="rm", max_w=date_w - 16)


def _draw_streak(img, draw, y: int, streak: tuple[str, int]) -> int:
    name, length = streak
    h = 96
    cards.panel(img, (PAD, y, WIDTH - PAD, y + h), cards.mix(PANEL, GOLD, 0.12), radius=cards.R_CARD)
    cards.edge_stripe(img, PAD, y, y + h, GOLD)
    draw_text(draw, (PAD + 32, y + h / 2), "ЛУЧШАЯ СЕРИЯ ПОБЕД", 20, GOLD, bold=True, anchor="lm")
    draw_text(draw, (PAD + 330, y + h / 2), clean(name) or "Игрок", 32, FG, bold=True, anchor="lm", max_w=520)
    draw_text(draw, (WIDTH - PAD - 32, y + h / 2), f"▲ {length} подряд", 36, GOLD, bold=True, anchor="rm", max_w=300, shrink=24)
    return y + h + 8
