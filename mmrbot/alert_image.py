"""Оповещение о конце матча картинкой. Цифры не толпятся наверху: шапка — только исход и лобби; в строке игрока
сверху — аватар, герой, ник, позиция и исход линии, ±MMR → ≈MMR, ранг и серия; ниже — билд со временем покупки
и подписанные ячейки (K/D/A, IMP, GPM; у коров нетворс, добито/не отдано, урон, здания; у саппортов — варды, стаки,
лечение, урон); под игроками — итог матча (счёт, золото, длительность, начало, ID) и «Сегодня вместе».

Чистая функция: иконки героев и аватары приходят готовыми байтами, сети и БД здесь нет.
"""
from __future__ import annotations

import html
import io
from functools import lru_cache
from typing import Optional

from mmrbot import cards
from mmrbot.boards import CAPTION_LIMIT
from mmrbot.cards import (
    ACCENT, BG, FG, GOLD, ICON_H, ICON_W, LOSS, MUTED, PAD, PANEL, WIDTH, WIN, clean, draw_text, signed,
)
from mmrbot.formatting import (
    _k, _thousands, fmt_local, gold_lead, is_support, lane_text, match_score, plural_games,
)
from mmrbot.heroes import hero_name
from mmrbot.ranks import rank_label
from mmrbot.talents import tree_rows
from mmrbot.upgrade_icons import paste_upgrade

TOP_H = 96  # верх строки игрока: аватар, герой, ник и ±MMR — без россыпи чисел
ROW_GAP = cards.ROW_GAP
AVATAR = 64
NAME_X = PAD + 22 + AVATAR + 14 + ICON_W + 20
RIGHT = WIDTH - PAD - 24
CELLS_X = PAD + 24
BUILD_H = 54  # линия билда под верхом строки (только если билд известен)
TIME_H = 20  # + подписи времени покупки под иконками предметов
CELLS_H = 66  # ряд подписанных ячеек: K/D/A, IMP, экономика, урон
TREE_W, TREE_H = 120, 60  # дерево талантов графикой — справа в линии билда
ITEM_W, ITEM_H, ITEM_GAP = 54, 40, 6
UPGRADE_SIZE = 32
SLOTS = 6  # основных слотов инвентаря: пустые рисуем приглушёнными ячейками — видно, что слот свободен
NEUTRAL_D = 40  # нейтралка — кружком, как в игре
LABEL_W = 104  # у Лон Друида слева от линий билда подписи «ГЕРОЙ» / «МЕДВЕДЬ»
BEAR_GAP = 10
CELL_MAX_W = 176
SUMMARY_H = 84  # итог матча внизу: счёт, золото, длительность, дата и ID
FOOT_H = 76
BANNER_H = 112
TIME_COLOR = cards.TIME_COLOR


def streak_word(kind, count) -> str:
    """Словоформа для подписи к числу в отдельной колонке серии."""
    if kind not in ("W", "L") or not _positive_int(count) or count < 2:
        return ""
    one, few, many = ("победа", "победы", "побед") if kind == "W" else ("поражение", "поражения", "поражений")
    if 11 <= count % 100 <= 14:
        return many
    return one if count % 10 == 1 else few if 2 <= count % 10 <= 4 else many


def _outcome(rows: list) -> tuple[str, str]:
    if not rows or any(r.get("won") is None for r in rows):
        return "МАТЧ", ACCENT
    if all(r.get("won") for r in rows):
        return "ПОБЕДА", WIN
    if not any(r.get("won") for r in rows):
        return "ПОРАЖЕНИЕ", LOSS
    return "РАЗНЫЕ СТОРОНЫ", ACCENT


def _delta(row: dict) -> Optional[int]:
    """Готовая дельта уже включает дабл-даун; для старых событий берём шаг."""
    if _number(row.get("delta")):
        return row["delta"]
    if row.get("won") is None or not _number(row.get("step")):
        return None
    step = row["step"] * (2 if row.get("double") or row.get("double_down") else 1)
    return step if row["won"] else -step


def clock(seconds) -> str:
    """Время игры м:сс (покупка до старта — 0:00); не число — пустая строка."""
    if not _number(seconds):
        return ""
    seconds = max(int(seconds), 0)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _slots(row: dict, prefix: str = "") -> list:
    """Удерживаем тайминг в исходном слоте: мусор/ноль не сдвигает следующие покупки."""
    items, times = row.get(prefix + "items"), row.get(prefix + "item_times")
    if not isinstance(items, (list, tuple)):
        return []
    if not isinstance(times, (list, tuple)):
        times = []
    return [(item, clock(times[i]) if i < len(times) else "") if _positive_int(item) else (None, "")
            for i, item in enumerate(items[:SLOTS])]


def _has_bear(row: dict) -> bool:
    return _positive_int(row.get("bear_neutral")) or any(item for item, _ in _slots(row, "bear_"))


def _has_build(row: dict) -> bool:
    return bool(_positive_int(row.get("neutral_item")) or any(item for item, _ in _slots(row))
                or row.get("shard") or row.get("scepter") or _talents(row) or _has_bear(row))


def _line_h(timed: bool) -> int:
    return ITEM_H + (TIME_H if timed else 0)


def _hero_line_h(row: dict) -> int:
    return _line_h(any(when for _, when in _slots(row)) or _upgrade_times(row))


def _build_h(row: dict) -> int:
    if not _has_build(row):
        return 0
    h = BUILD_H - ITEM_H + _hero_line_h(row)
    if _has_bear(row):
        h += BEAR_GAP + _line_h(any(when for _, when in _slots(row, "bear_")))
    return h


def _upgrade_times(row: dict) -> bool:
    return any(row.get(key) and clock(row.get(f"{key}_time")) for key in ("shard", "scepter"))


def _talents(row: dict) -> list:
    """Дерево талантов игрока (talents.tree_rows); пусто — талантов не знаем."""
    talents = row.get("talents")
    return tree_rows(talents) if isinstance(talents, (list, tuple)) else []


def _top_h(row: dict) -> int:
    return max(TOP_H, ICON_H + cards.hero_badges_height(row.get("level"), row.get("plus_xp")) + 16)


def _row_h(row: dict) -> int:
    return _top_h(row) + _build_h(row) + CELLS_H


@lru_cache(maxsize=512)
def _item_icon(data: Optional[bytes], w: int = ITEM_W, h: int = ITEM_H, radius: Optional[int] = None):
    """Иконка предмета со скруглением; нет/битая — тёмная плашка."""
    from PIL import Image
    icon = None
    if data:
        try:
            icon = Image.open(io.BytesIO(data)).convert("RGBA").resize((w, h), Image.LANCZOS)
        except Exception:
            icon = None
    if icon is None:
        icon = Image.new("RGBA", (w, h), cards.GRID)
    cards._round_alpha(icon, cards.corner(min(w, h)) if radius is None else radius)
    return icon


def _mvp(rows: list) -> Optional[int]:
    """Не выдаём MVP по отсутствующим данным. Индекс различает одинаковые ники."""
    if len(rows) < 2:
        return None
    if all(_number(r.get("imp")) for r in rows):
        return max(range(len(rows)), key=lambda i: rows[i]["imp"])
    if not all(_number(r.get(k)) for r in rows for k in ("kills", "deaths", "assists")):
        return None
    # Та же формула, что в текстовом оповещении; адресуем строку, а не ник.
    def kda(index: int) -> float:
        row = rows[index]
        return (row["kills"] + row["assists"]) / max(1, row["deaths"])

    return max(range(len(rows)), key=kda)


def render_alert_image(
    event: dict, tz: str = "UTC", icons: Optional[dict] = None, avatars: Optional[dict] = None,
    item_icons: Optional[dict] = None,
) -> bytes:
    """Событие `detect_new_games` (kind="match") → PNG-байты.

    Сверху — только исход и лобби; в строке игрока наверху — кто и на ком играл и ±MMR, цифры матча (K/D/A, IMP,
    экономика, урон) — подписанными ячейками внизу строки; счёт, золото, длительность, дата и ID — итогом под игроками.
    icons: {hero_id: PNG-байты}; avatars: {url: байты}; item_icons: {item_id: PNG-байты};
    отсутствующие рисуются заглушками.
    """
    icons, avatars, item_icons = icons or {}, avatars or {}, item_icons or {}
    rows = [r for r in event.get("rows") or [] if isinstance(r, dict)]
    label, color = _outcome(rows)
    summary = _summary_cells(dict(event, rows=rows), tz)
    height = (PAD + BANNER_H + 14 + sum(_row_h(r) + ROW_GAP for r in rows) + (SUMMARY_H + ROW_GAP if summary else 0)
              + FOOT_H + PAD)
    canvas = cards.Canvas(height, accent=color)
    img, draw = canvas.img, canvas.draw
    y = _draw_banner(img, draw, PAD, event, label, color) + 14

    mvp = _mvp(rows)
    mixed = label == "РАЗНЫЕ СТОРОНЫ"
    for i, row in enumerate(rows):
        _draw_row(img, draw, y, row, icons, avatars, i == mvp, item_icons, mixed)
        y += _row_h(row) + ROW_GAP

    if summary:
        _draw_summary(img, draw, y, summary, event)
        y += SUMMARY_H + ROW_GAP

    shared = event.get("shared")
    if shared and shared.get("games"):
        _draw_shared(img, draw, y, shared)
        y += FOOT_H
    return canvas.png(y)


def _draw_banner(img, draw, y: int, event: dict, label: str, color: str) -> int:
    """Шапка-плашка: исход крупно цветом (это главное в оповещении), справа — средний ранг лобби. Счёт, золото, дата и ID — в итоге под игроками: верх картинки не пестрит цифрами."""
    box = (PAD, y, WIDTH - PAD, y + BANNER_H)
    cards.gradient_panel(img, box, cards.mix(PANEL, color, 0.34), cards.mix(PANEL, color, 0.04), radius=cards.R_CARD,
                         outline=cards.mix(PANEL, color, 0.42))
    cards.edge_stripe(img, PAD, y, y + BANNER_H, color)
    right = WIDTH - PAD - 28
    rank = event.get("average_rank") if _positive_int(event.get("average_rank")) else None
    side_w = 300 if rank else 0
    room = WIDTH - 2 * PAD - 60 - side_w
    draw_text(draw, (PAD + 32, y + 48), label, 56, cards.mix(color, "#ffffff", 0.12), bold=True, anchor="lm",
              max_w=room, shrink=36)
    sub = "Матч завершён"  # длительность, дата и ID — в итоге внизу
    draw_text(draw, (PAD + 34, y + 90), sub, 21, cards.mix(MUTED, "#ffffff", 0.25), anchor="lm", max_w=room)
    if rank:
        mid = y + BANNER_H / 2
        cards.paste(img, cards.rank_badge(rank, 64), right - 64, mid - 32)
        draw_text(draw, (right - 78, mid - 13), "ЛОББИ", 18, cards.mix(MUTED, "#ffffff", 0.2), bold=True, anchor="rm")
        draw_text(draw, (right - 78, mid + 15), rank_label(rank), 24, FG, bold=True, anchor="rm", max_w=side_w - 90,
                  shrink=18)
    return y + BANNER_H


def _summary_cells(event: dict, tz: str) -> list:
    """Итог матча ячейками (подпись, значение[, цвет]): счёт, перевес по золоту, длительность, начало."""
    cells = []
    data = event.get("score")
    if isinstance(data, dict) and _number(data.get("radiant")) and _number(data.get("dire")):
        gold = data.get("gold")
        if not isinstance(gold, (tuple, list)) or len(gold) != 2 or not all(map(_number, gold)):
            data = dict(data, gold=None)
        score = match_score(dict(event, score=data))
        label = "Radiant : Dire" if score["mixed"] else "Счёт"
        cells.append((label, f"{score['left']} : {score['right']}"))
    else:
        score = None
    if _number(event.get("duration")) and event["duration"] > 0:
        cells.append(("Длительность", clock(event["duration"])))
    if score and score["lead"] is not None and not score["mixed"]:
        cells.append(("Золото", gold_lead(score["lead"]), cards.delta_color(score["lead"])))
    if _number(event.get("start_time")) and event["start_time"] > 0:
        try:
            cells.append(("Начало", fmt_local(event["start_time"], tz, "%d.%m %H:%M")))
        except (OverflowError, ValueError, OSError):
            pass  # битая дата не должна скрывать счёт
    return cells


def _draw_summary(img, draw, y: int, cells: list, event: dict) -> None:
    cards.panel(img, (PAD, y, WIDTH - PAD, y + SUMMARY_H), cards.PANEL_HI, radius=cards.R_CARD)
    mid = y + SUMMARY_H / 2
    match_id = f"матч {event.get('match_id')}" if event.get("match_id") else ""
    id_w = cards.text_width(match_id, 18) + 24 if match_id else 0
    cell_w = min(230, (RIGHT - CELLS_X - id_w) / max(len(cells), 1))
    # Время UTC длиннее местного; уменьшаем кегль только если суффикс не помещается.
    value_size = min(cards.fit_size(c[1], 26, True, cell_w - 10, 20, False) for c in cells)
    cards.stat_cells(draw, CELLS_X, mid, cells, cell_w, value_size=value_size)
    if match_id:
        draw_text(draw, (RIGHT, mid), match_id, 18, cards.mix(MUTED, "#ffffff", 0.1), anchor="rm")


def _draw_row(
    img, draw, y: int, row: dict, icons: dict, avatars: dict, mvp: bool, item_icons: Optional[dict] = None,
    mixed: bool = False,
) -> None:
    won = row.get("won")
    accent = (WIN if won else LOSS) if won is not None else ACCENT
    top_h = _top_h(row)
    fill = cards.mix(PANEL, accent, 0.05)
    row_h = _row_h(row)
    cards.gradient_panel(img, (PAD, y, WIDTH - PAD, y + row_h), cards.mix(PANEL, accent, 0.16), fill, radius=cards.R_CARD,
                         outline=cards.mix(fill, "#ffffff", 0.07))
    cards.stripe(img, PAD, y + 16, y + top_h - 12, accent)
    mid = y + top_h / 2

    name = clean(row.get("name")) or "Игрок"
    cards.paste(img, cards.avatar(avatars.get(row.get("avatar")), name, AVATAR), PAD + 22, mid - AVATAR / 2)
    icon_x = PAD + 22 + AVATAR + 14
    extra = cards.hero_badges_height(row.get("level"), row.get("plus_xp"))
    icon_y = mid - (ICON_H + extra) / 2
    cards.paste(img, cards.hero_icon(icons.get(row.get("hero_id")), row.get("hero_id")), icon_x, icon_y)
    cards.portrait_levels(img, draw, icon_x, icon_y, ICON_W, ICON_H, row.get("level"), row.get("plus_xp"))

    mmr_left = _draw_mmr(img, draw, mid, row, fill)
    name_room = mmr_left - 28 - NAME_X  # ник и строка героя не заходят на ±MMR справа

    tags = []
    if mvp:
        tags.append(("MVP", GOLD))
    if _number(row.get("leaver_status")) and row["leaver_status"] >= 2:
        tags.append(("вышел", LOSS))
    tags_w = sum(cards.text_width(t, 18, True) + 20 + 8 for t, _ in tags)
    name_max = max(name_room - tags_w, 120)
    size = cards.fit_size(name, 28, True, name_max, 22)
    draw_text(draw, (NAME_X, mid - 15), name, size, FG, bold=True, anchor="lm", max_w=name_max)
    tag_x = NAME_X + min(cards.text_width(name, size, True), name_max) + 12
    for text, tag_color in tags:
        tag_x += cards.pill(img, draw, tag_x, mid - 15, text, BG, tag_color, size=18, pad=10) + 8
    draw_text(draw, (NAME_X, mid + 17), _hero_line(row, mixed), 20, MUTED, anchor="lm", max_w=name_room, shrink=17)

    sep = y + top_h - 2
    img.paste(cards.mix(fill, "#ffffff", 0.07), (CELLS_X, sep, RIGHT, sep + 1))
    if _has_build(row):
        _draw_build_block(img, draw, y + top_h + 8, row, item_icons or {}, fill)
    if _talents(row):  # дерево талантов — справа в линии билда, по центру её высоты
        mid = y + top_h + _build_h(row) / 2 + 2
        cards.talent_tree(img, (RIGHT - TREE_W, mid - TREE_H / 2, RIGHT, mid + TREE_H / 2), _talents(row), fill)
    _draw_cells(draw, y + top_h + _build_h(row) + CELLS_H / 2 - 2, row)


def _hero_line(row: dict, mixed: bool = False) -> str:
    """Герой · позиция · исход линии; если пати играла за разные стороны — и сторона игрока."""
    hero = hero_name(row.get("hero_id")) + (f"  ·  P{row['position']}" if row.get("position") else "")
    if lane_text(row):
        hero += f"  ·  {lane_text(row)}"
    if mixed and row.get("is_radiant") is not None:
        hero += "  ·  " + ("Radiant" if row["is_radiant"] else "Dire")
    return hero


def _draw_mmr(img, draw, mid: float, row: dict, fill: str) -> float:
    """Справа в верхней части строки: «±MMR → ≈MMR», под ним ранг игрока и серия. Возвращает левый край блока."""
    delta = _delta(row)
    mmr = row.get("current_mmr")
    streak = row.get("streak_len")
    word = streak_word(row.get("streak_type"), streak)
    rank = row.get("rank_tier") if _positive_int(row.get("rank_tier")) else None
    second = rank or (word and streak >= 3)
    top = mid - 14 if second else mid
    x = RIGHT
    if _number(mmr):
        x -= cards.value_text(draw, (x, top), f"≈{mmr}", 34, FG) + 12
        if delta is not None:
            draw_text(draw, (x, top), "→", 22, cards.mix(MUTED, PANEL, 0.3), anchor="rm")
            x -= cards.text_width("→", 22) + 12
    if delta is not None:
        draw_text(draw, (x, top), signed(delta), 34, cards.delta_color(delta), bold=True, anchor="rm")
        x -= cards.text_width(signed(delta), 34, True)
    left = x
    if not second:
        return left
    low, x = mid + 22, RIGHT
    if rank:
        badge = 28
        cards.paste(img, cards.rank_badge(rank, badge), x - badge, low - badge / 2)
        text = rank_label(rank)
        draw_text(draw, (x - badge - 8, low), text, 18, cards.mix(FG, MUTED, 0.25), anchor="rm")
        x -= badge + 8 + cards.text_width(text, 18) + 14
    if word and streak >= 3:
        is_win = row.get("streak_type") == "W"
        text = f"{streak} {word} подряд"
        x -= cards.chip(img, draw, x, low, text, WIN if is_win else LOSS, size=16, pad=10, align="right", base=fill)
    return min(left, x)


def _number(value) -> bool:
    return cards.finite(value) is not None


def _strip_cells(row: dict) -> list:
    """Экономика и урон игрока ячейками с подписями; чего нет в данных — той ячейки нет.

    Кор — нетворс, крипы (добито/не отдано), урон, здания; саппорт (P4/P5) — то, чем он полезен: варды, стаки, лечение,
    и лишь затем урон и нетворс. Не больше четырёх: вместе с K/D/A, IMP и GPM ряд занимает ширину строки.
    """
    def k(key: str, fmt=_k) -> Optional[str]:
        return fmt(row[key]) if _number(row.get(key)) and row[key] else None

    hits = row.get("last_hits")
    net_worth, damage = ("Нетворс", k("net_worth")), ("Урон", k("hero_damage", _thousands))
    if is_support(row):
        cells = [
            ("Варды", str(row["wards"]) if _number(row.get("wards")) else None),
            ("Стаки", str(row["stacks"]) if _number(row.get("stacks")) else None),
            ("Лечение", k("hero_healing")), damage, net_worth,
        ]
        return [cell for cell in cells if cell[1]][:4]
    return [net_worth, ("Крипы", f"{hits}/{row.get('denies') or 0}" if _number(hits) else None), damage,
            ("Здания", k("tower_damage"))]


def _row_cells(row: dict) -> list:
    """Все ячейки ряда под строкой: IMP и GPM, затем экономика и урон (K/D/A рисуется первой отдельно)."""
    cells = []
    imp = row.get("imp")
    if _number(imp):
        cells.append(("IMP", signed(imp), cards.delta_color(imp)))
    if _number(row.get("gpm")) and row["gpm"]:
        cells.append(("GPM", str(round(row["gpm"]))))
    return cells + [cell for cell in _strip_cells(row) if cell[1]]


KDA_CELL_W = 190  # ширина ячейки K/D/A (и подписи «ТАЛАНТЫ» над талантами)


def _draw_cells(draw, mid: float, row: dict) -> None:
    """Ряд ячеек «подпись над значением»: K/D/A (смерти красным), IMP, GPM, экономика и урон."""
    label_color = cards.mix(MUTED, PANEL, 0.2)
    draw_text(draw, (CELLS_X, mid - 14), "K / D / A", 16, label_color, bold=True, anchor="lm")
    cards.kda(draw, CELLS_X, mid + 13, row.get("kills"), row.get("deaths"), row.get("assists"), 24, align="left")
    cells = _row_cells(row)
    if cells:
        x = CELLS_X + KDA_CELL_W
        cards.stat_cells(draw, x, mid, cells, min(CELL_MAX_W, (RIGHT - x) / len(cells)), value_size=22)


def _neutral_icon(data: Optional[bytes], d: int = NEUTRAL_D):
    """Нейтральный предмет кружком: середина иконки без искажения пропорций; нет иконки — тёмный круг."""
    return _neutral_cached(data, d)


@lru_cache(maxsize=256)
def _neutral_cached(data: Optional[bytes], d: int):
    from PIL import Image
    icon = None
    if data:
        try:
            src = Image.open(io.BytesIO(data)).convert("RGBA")
            side = min(src.size)
            left, top = (src.width - side) // 2, (src.height - side) // 2
            icon = src.crop((left, top, left + side, top + side)).resize((d, d), Image.LANCZOS)
        except Exception:
            icon = None
    if icon is None:
        icon = Image.new("RGBA", (d, d), cards.GRID)
    cards._round_alpha(icon, d // 2)
    return icon


def _draw_build_block(img, draw, top: float, row: dict, item_icons: dict, fill: str) -> None:
    """Линии билда: герой (и у Лон Друида — медведь второй линией, с подписями слева)."""
    bear = _has_bear(row)
    x = CELLS_X + (LABEL_W if bear else 0)
    mid = top + ITEM_H / 2
    if bear:
        draw_text(draw, (CELLS_X, mid), "ГЕРОЙ", 15, cards.mix(MUTED, PANEL, 0.15), bold=True, anchor="lm")
    _draw_items(img, draw, x, mid, _slots(row), row.get("neutral_item"), item_icons, fill)
    _draw_upgrades(img, draw, x + _items_w(), mid, row)
    if bear:
        bear_mid = top + _hero_line_h(row) + BEAR_GAP + ITEM_H / 2
        draw_text(draw, (CELLS_X, bear_mid), "МЕДВЕДЬ", 15, cards.mix(MUTED, PANEL, 0.15), bold=True, anchor="lm")
        _draw_items(img, draw, x, bear_mid, _slots(row, "bear_"), row.get("bear_neutral"),
                    item_icons, fill)


def _items_w() -> int:
    return SLOTS * (ITEM_W + ITEM_GAP) + 8 + NEUTRAL_D + 18


def _draw_items(img, draw, x: float, mid: float, slots: list, neutral, item_icons: dict, fill: str) -> None:
    """Шесть слотов (пустые — приглушённой ячейкой) и нейтралка кружком; под иконками — время покупки."""
    empty = cards.mix(fill, "#ffffff", 0.045)
    for i in range(SLOTS):
        item, when = slots[i] if i < len(slots) else (None, "")
        if item:
            cards.paste(img, _item_icon(item_icons.get(item)), x, mid - ITEM_H / 2)
            if when:
                draw_text(draw, (x + ITEM_W / 2, mid + ITEM_H / 2 + 12), when, 16, TIME_COLOR, anchor="mm",
                          track=False)
        else:
            cards.panel(img, (x, mid - ITEM_H / 2, x + ITEM_W, mid + ITEM_H / 2), empty, radius=cards.corner(ITEM_H))
        x += ITEM_W + ITEM_GAP
    x += 8
    if _positive_int(neutral):
        cards.paste(img, _neutral_icon(item_icons.get(neutral)), x, mid - NEUTRAL_D / 2)
    else:
        cards.panel(img, (x, mid - NEUTRAL_D / 2, x + NEUTRAL_D, mid + NEUTRAL_D / 2), empty, radius=NEUTRAL_D // 2)


def _draw_upgrades(img, draw, x: float, mid: float, row: dict) -> None:
    """Шард и скипетр после нейтралки; время покупки — подписью под иконкой."""
    for key, label, color in (("shard", "ШАРД", ACCENT), ("scepter", "СКИПЕТР", GOLD)):
        if row.get(key):
            when = clock(row.get(f"{key}_time"))
            icon_w = paste_upgrade(img, key, x, mid, UPGRADE_SIZE)
            if icon_w is None:
                x += cards.pill(img, draw, x, mid, f"{label} {when}".strip(), BG, color, size=16, pad=10) + 8
                continue
            if when:  # время покупки — подписью под иконкой, как у предметов
                draw_text(draw, (x + icon_w / 2, mid + ITEM_H / 2 + 12), when, 16, TIME_COLOR, anchor="mm", track=False)
            x += max(icon_w, cards.text_width(when, 16) if when else 0) + 12


def _draw_shared(img, draw, y: int, shared: dict) -> None:
    cards.panel(img, (PAD, y + 6, WIDTH - PAD, y + FOOT_H - 6), cards.PANEL_HI, radius=cards.R_CARD)
    mid = y + FOOT_H / 2
    draw_text(draw, (PAD + 24, mid), "СЕГОДНЯ ВМЕСТЕ", 18, MUTED, bold=True, anchor="lm")
    x = PAD + 24 + cards.text_width("СЕГОДНЯ ВМЕСТЕ", 18, True) + 20
    text = plural_games(shared["games"])
    draw_text(draw, (x, mid), text, 26, FG, bold=True, anchor="lm")
    score = f"{shared.get('wins', 0)}–{shared.get('losses', 0)}"
    draw_text(draw, (WIDTH - PAD - 24, mid), score, 30, FG, bold=True, anchor="rm")
    bar_x1 = WIDTH - PAD - 24 - cards.text_width(score, 30, True) - 24
    bar_x0 = x + cards.text_width(text, 26, True) + 28
    if bar_x1 - bar_x0 > 80:
        cards.winrate_bar(img, (bar_x0, mid - 6, bar_x1, mid + 6), shared.get("wins", 0), shared.get("losses", 0))


def alert_caption(event: dict) -> str:
    """Короткий пуш с теми же исходом и дельтами, что на изображении."""
    rows = [row for row in event.get("rows") or [] if isinstance(row, dict)]
    label, color = _outcome(rows)
    icon = "🏆" if color == WIN else "💀" if color == LOSS else "⚔️"
    seconds = event.get("duration")
    duration = f" · {int(seconds) // 60} мин" if _number(seconds) and seconds > 0 else ""
    head = f"{icon} <b>{label.capitalize()}</b>{duration}"
    parts = []
    for row in rows:
        name = html.escape(clean(row.get("name")) or "Игрок")
        delta = _delta(row)
        parts.append(f"{name} {signed(delta)}" if delta is not None else name)
    room = CAPTION_LIMIT - len(head) - 2
    line = " · ".join(parts)
    while parts and len(line) > room:  # не обрываем HTML-последовательность посередине
        parts.pop()
        line = " · ".join(parts) + " …"
    return head + ("\n" + line if parts else "")
