"""Картинка матча (PNG в памяти): шапка с исходом и таблица команд — иконка героя, ник, билд, K/D/A, экономика.

Шапка — табло: слева номер и время матча, по центру счёт по убийствам цветом сторон, справа исход.
под счётом — золото команд и перевес. В строке игрока под нетворсом — полоска доли от самого богатого в матче,
лучшие в матче GPM и урон — жирным, в последней колонке — дерево талантов (IMP в таблице нет).
Рисуем на Pillow (ставится вместе с matplotlib), шрифты — из cards.py.
Чистая функция: иконки приходят готовыми байтами (см. hero_icons.py), сети здесь нет.
Палитра — тёмная, как у графиков (charts.py). Ширина больше карточек (1840 против 1280): в строке рядом
с ником помещается билд, и колонки не наезжают друг на друга; Telegram держит фото до 2560 px.
"""
from __future__ import annotations

from typing import Optional

from mmrbot import cards
from mmrbot.alert_image import _item_icon, _neutral_icon, clock
from mmrbot.cards import (
    ACCENT, DIRE, FG, GOLD, ICON_H, ICON_W, LOSS, MINE_PANEL, MUTED, PAD, PANEL, RADIANT, WIN, clean, draw_text,
)
from mmrbot.charts import BG
from mmrbot.formatting import _k, fmt_local
from mmrbot.heroes import hero_name
from mmrbot.talents import tree_rows
from mmrbot.upgrade_icons import paste_upgrade

MATCH_WIDTH = 1840
TRACKED_PANEL, TRACKED_MARK = MINE_PANEL, GOLD  # строка своего игрока: светлее фон + золотая полоса

HEAD_H = 132
TEAM_HEAD_H = 58
ROW_H, ROW_GAP = 78, cards.ROW_GAP
ROW_BEAR_H = 132  # у Лон Друида две строки предметов: свои и медведя
TEAM_GAP = 22
NAME_X = PAD + 24 + ICON_W + 20
NAME_W = 250  # с билдом: до начала предметов
NAME_W_FREE = 640  # без билда ник может занять всё место до K/D/A
ITEMS_X = 452
LEVEL_R = 12  # сохраняем высоту классической строки для дополнительных подписей
SLOT_W, SLOT_H, SLOT_GAP = 44, 33, 3
TIME_COLOR = cards.TIME_COLOR
TAGS_X = 800
ITEMS_END = 878  # правее — K/D/A
UNTIMED_HEAD = "БИЛД · времена после разбора матча"  # иконки шарда и скипетра — после предметов и нейтралки
UPGRADE_SIZE = 26
# центры колонок (x) и их заголовки
COLUMNS = [("kda", 962, "K / D / A"), ("nw", 1096, "НЕТВОРС"), ("lh", 1220, "КРИПЫ"), ("gpm", 1360, "GPM / XPM"),
           ("dmg", 1506, "УРОН"), ("talents", 1636, "ТАЛАНТЫ"), ("rank", 1754, "РАНГ")]
RANK_BADGE = 52  # медаль ранга игрока — в последней колонке
TREE_W, TREE_H = 72, 52  # дерево талантов графикой в последней колонке


def _id(value) -> Optional[int]:
    return value if type(value) is int and value > 0 else None


def _sequence(value):
    return value if isinstance(value, (tuple, list)) else ()


def _side(value) -> Optional[bool]:
    return bool(value) if isinstance(value, int) and value in (0, 1) else None


def _stat(value):
    return value if cards.finite(value) is not None and 0 <= value < 10**12 else None


def _counter(value) -> str:
    return f"{value:.0f}" if _stat(value) is not None else "—"


def _pair(first, second, sep: str) -> str:
    if _stat(first) is None and _stat(second) is None:
        return "—"
    return _counter(first) + sep + _counter(second)


def _position(p: dict) -> int:
    position = _id(p.get("position"))
    return position if position and position <= 5 else 9


def _has_items(items) -> bool:
    return any(_id(i) for i in _sequence(items)[:6])


def _has_build(players: list[dict]) -> bool:
    return any(_has_items(p.get("items")) or _id(p.get("neutral_item")) or _has_bear(p)
               or p.get("shard") or p.get("scepter") for p in players)


def _has_times(players: list[dict]) -> bool:
    """Заголовок «время покупки» — только когда хотя бы один тайминг попадёт на карточку."""
    for p in players:
        for prefix in ("", "bear_"):
            items = _sequence(p.get(prefix + "items"))[:6]
            times = _sequence(p.get(prefix + "item_times"))
            if any(_id(item) and cards.finite(t) is not None for item, t in zip(items, times)):
                return True
        if any(p.get(key) and cards.finite(p.get(key + "_time")) is not None for key in ("shard", "scepter")):
            return True
    return False


def _has_bear(p: dict) -> bool:
    return bool(_has_items(p.get("bear_items")) or _id(p.get("bear_neutral")))


def _portrait_h(p: dict) -> int:
    return ICON_H + cards.hero_badges_height(p.get("level"), p.get("plus_xp"), level_r=LEVEL_R)


def _portrait(img, draw, x: float, mid: float, p: dict, icons: dict) -> None:
    hero = _id(p.get("hero_id"))
    top = round(mid - ICON_H / 2)
    cards.paste(img, cards.hero_icon(icons.get(hero), hero), x, top)


def _draw_kda(draw, cx: float, cy: float, p: dict, size: int, room: int = 148) -> None:
    """Ограничиваем полную ширину, включая тонкие разделители: даже 100/100/100 не заходит на соседей."""
    parts = [_counter(p.get(k)) for k in ("kills", "deaths", "assists")]
    while size >= 16:
        width = sum(cards.text_width(t, size, True, False) for t in parts)
        width += 2 * cards.text_width(" / ", max(size * 3 // 4, 14), False, False)
        if width <= room:
            cards.kda(draw, cx, cy, *parts, size)
            return
        size -= 1
    draw_text(draw, (cx, cy), "/".join(parts), 16, FG, bold=True, anchor="mm", max_w=room, track=False)


def _row_h(p: dict) -> int:
    return ROW_BEAR_H if _has_bear(p) else max(ROW_H, _portrait_h(p) + 9)


def _height(teams: list[list[dict]]) -> int:
    body = sum(TEAM_HEAD_H + sum(_row_h(p) + ROW_GAP for p in team) for team in teams) + TEAM_GAP * (len(teams) - 1)
    return HEAD_H + body + PAD


def render_match_image(match: dict, tracked: dict, focus=None, tz: str = "UTC",
                       icons: Optional[dict] = None, item_icons: Optional[dict] = None, fmt: str = "PNG") -> bytes:
    """Матч (формат Stratz.get_match: 1–10 игроков) → байты картинки (PNG, либо JPEG при fmt="JPEG").

    tracked: {account_id: имя в боте} — свои игроки подсвечены и подписаны именем из бота;
    focus — чей исход в шапке («ПОБЕДА»/«ПОРАЖЕНИЕ»); без него — какая сторона победила.
    icons: {hero_id: PNG-байты}, item_icons: {item_id: PNG-байты}; отсутствующие рисуются заглушкой.
    Игрок с известным билдом (items, item_times, neutral_item, shard, scepter) — предметы со временем покупки
    между ником и K/D/A; у Лон Друида вторая строка — инвентарь медведя (bear_items, bear_item_times, bear_neutral).
    """
    icons, item_icons = icons or {}, item_icons or {}
    players = [p for p in _sequence(match.get("players")) if isinstance(p, dict)]
    teams = [(side, sorted((p for p in players if _side(p.get("is_radiant")) is side), key=_position))
             for side in (True, False, None)]
    teams = [(side, team) for side, team in teams if team]
    me = next((p for p in players if focus is not None and p.get("account_id") == focus), None)
    build = _has_build(players)
    timed = _has_times(players)
    height = _height([team for _, team in teams]) if teams else HEAD_H + PAD

    radiant_win = _side(match.get("radiant_win"))
    my_side = _side(me.get("is_radiant")) if me else None
    if my_side is not None and radiant_win is not None:
        won = my_side == radiant_win
        label, color = ("ПОБЕДА", WIN) if won else ("ПОРАЖЕНИЕ", LOSS)
    elif radiant_win is not None:
        label, color = ("ПОБЕДА RADIANT", RADIANT) if radiant_win else ("ПОБЕДА DIRE", DIRE)
    else:
        label, color = None, None

    canvas = cards.Canvas(height, MATCH_WIDTH, accent=color or ACCENT)
    img, draw = canvas.img, canvas.draw

    # --- шапка: слева матч и время, по центру счёт по убийствам, справа исход ---
    title = "Матч " + clean(match.get("match_id"))
    draw_text(draw, (PAD, 26), title.rstrip(), 40, FG, bold=True, max_w=464, shrink=28)
    start = cards.finite(match.get("start_time"))
    try:
        when = fmt_local(start, tz, "%d.%m.%Y %H:%M") if start and start > 0 else ""
    except (OverflowError, ValueError, OSError):
        when = ""
    duration = clock(_stat(match.get("duration")))
    sub = "  ·  ".join(part for part in (when, duration) if part)
    draw_text(draw, (PAD, 82), sub, 22, MUTED, max_w=464, shrink=18)
    if label:
        cards.pill(img, draw, MATCH_WIDTH - PAD, 62, label, BG, color, size=28, align="right", pad=24)
    sides = [team for side, team in teams if side is not None]
    complete = len(sides) == 2 and all(len(team) == 5 for team in sides)
    gold = _team_gold(sides) if complete else None
    score = _score(match, sides if complete else [])
    if score or gold:
        _draw_score(draw, MATCH_WIDTH / 2, 62, *(score or ("—", "—")), gold=gold)
    top_nw = max((_stat(p.get("net_worth")) or 0 for p in players), default=0)
    best = {key: _best(players, key) for key in ("hero_damage", "gpm")}

    # --- команды ---
    y = HEAD_H
    for side, team in teams:
        team_color = MUTED if side is None else (RADIANT if side else DIRE)
        cards.stripe(img, PAD, y + 14, y + 42, team_color)
        title = "ИГРОКИ" if side is None else ("RADIANT" if side else "DIRE")
        draw_text(draw, (PAD + 20, y + 28), title, 26, team_color, bold=True, anchor="lm")
        tx = PAD + 20 + cards.text_width(title, 26, True) + 14
        if radiant_win is not None and bool(radiant_win) == side:
            cards.chip(img, draw, tx, y + 28, "победа", team_color, size=18, pad=12)
        if build:
            draw_text(draw, (ITEMS_X, y + 30), "БИЛД · ВРЕМЯ ПОКУПКИ" if timed else UNTIMED_HEAD, 18, MUTED,
                      anchor="lm", max_w=ITEMS_END - ITEMS_X)
        for _key, cx, head in COLUMNS:
            draw_text(draw, (cx, y + 30), head, 18, MUTED, anchor="mm")
        y += TEAM_HEAD_H
        for p in team:
            _draw_row(img, draw, y, p, tracked, icons, item_icons, build, top_nw, best)
            y += _row_h(p) + ROW_GAP
        y += TEAM_GAP

    return canvas.png(fmt=fmt)


def _score(match: dict, sides: list[list[dict]]) -> Optional[tuple[int, int]]:
    """Счёт из API приоритетнее суммы K/D/A. Неполные команды нельзя суммировать."""
    radiant, dire = match.get("radiant_score"), match.get("dire_score")
    if all(type(n) is int and 0 <= n < 10000 for n in (radiant, dire)):
        return radiant, dire
    if not sides or any(type(p.get("kills")) is not int or not 0 <= p["kills"] <= 999 for team in sides for p in team):
        return None
    return sum(p["kills"] for p in sides[0]), sum(p["kills"] for p in sides[1])


def _team_gold(teams: list[list[dict]]) -> Optional[tuple[float, float]]:
    """Суммарный нетворс сторон (radiant, dire); None — если он известен не у всех: неполная сумма обманывает."""
    if any(_stat(p.get("net_worth")) is None for team in teams for p in team):
        return None
    radiant, dire = (sum(p["net_worth"] for p in team) for team in teams)
    return radiant, dire


def _best(players: list[dict], key: str) -> Optional[float]:
    """Лучшее значение показателя в матче; None — сравнивать нечего (меньше двух игроков или у всех поровну)."""
    values = [p[key] for p in players if _stat(p.get(key)) is not None]
    return max(values) if len(values) >= 2 and max(values) > min(values) else None


def _draw_score(draw, cx: float, cy: float, radiant: int | str, dire: int | str,
                gold: Optional[tuple[float, float]] = None) -> None:
    """Счёт по убийствам, как на табло: числа цветом сторон, по бокам подписи команд; под подписями — золото
    команд (у богатой — золотом и с перевесом): кто вёл по экономике, видно без сложения десяти чисел."""
    gap = 26
    if gold:
        cy -= 8  # табло чуть выше: строка под ним стала содержательной
        lead = abs(gold[0] - gold[1])
        for side, anchor, mine, other in ((-1, "rm", gold[0], gold[1]), (1, "lm", gold[1], gold[0])):
            text = f"{_k(mine)} золота" + (f"  ·  +{_k(lead)}" if mine > other else "")
            edge = cx + side * (gap + cards.text_width(str(radiant if side < 0 else dire), 60, True) + 22)
            draw_text(draw, (edge, cy + 46), text, 18, GOLD if mine > other else cards.mix(MUTED, BG, 0.2),
                      bold=mine > other, anchor=anchor, max_w=330, track=False)
    draw_text(draw, (cx, cy - 2), ":", 44, cards.mix(MUTED, BG, 0.3), bold=True, anchor="mm")
    draw_text(draw, (cx - gap, cy), str(radiant), 60, RADIANT, bold=True, anchor="rm")
    draw_text(draw, (cx + gap, cy), str(dire), 60, DIRE, bold=True, anchor="lm")
    left = cx - gap - cards.text_width(str(radiant), 60, True) - 22
    right = cx + gap + cards.text_width(str(dire), 60, True) + 22
    draw_text(draw, (left, cy + 2), "RADIANT", 18, cards.mix(RADIANT, BG, 0.2), bold=True, anchor="rm")
    draw_text(draw, (right, cy + 2), "DIRE", 18, cards.mix(DIRE, BG, 0.2), bold=True, anchor="lm")
    draw_text(draw, (cx, cy + 46), "УБИЙСТВА", 18, cards.mix(MUTED, BG, 0.25), anchor="mm")


def _draw_items(img, draw, top: float, items, times, neutral, item_icons: dict) -> None:
    """Одна линия билда: 6 слотов (пустые — приглушённой ячейкой), под каждым время покупки, затем нейтралка кружком."""
    x = ITEMS_X
    # Время привязано к физическому слоту: нельзя уплотнять items отдельно от times.
    times, items = _sequence(times), _sequence(items)
    empty = cards.mix(PANEL, "#ffffff", 0.05)
    for i in range(6):
        if i >= len(items) or not _id(items[i]):
            cards.panel(img, (x, top, x + SLOT_W, top + SLOT_H), empty, radius=5)
            x += SLOT_W + SLOT_GAP
            continue
        cards.paste(img, _item_icon(item_icons.get(items[i]), SLOT_W, SLOT_H, 5), x, top)
        when = clock(cards.finite(times[i])) if i < len(times) else ""
        if when:  # мелким кеглем: «18:00» не налезает на соседний слот
            draw_text(draw, (x + SLOT_W / 2, top + SLOT_H + 11), when, 14, TIME_COLOR,
                      anchor="mm", track=False, max_w=SLOT_W, shrink=11)
        x += SLOT_W + SLOT_GAP
    if _id(neutral):
        cards.paste(img, _neutral_icon(item_icons.get(neutral), SLOT_H), x + 7, top)  # нейтралка — кружком, как в игре


def _draw_build(img, draw, y: int, p: dict, item_icons: dict) -> None:
    """Билд игрока между ником и K/D/A; Лон Друид — две линии (герой и медведь) с подписями."""
    mid = y + _row_h(p) / 2
    bear = _has_bear(p)
    top = y + 10 if bear else mid - SLOT_H / 2 - 7
    _draw_items(img, draw, top, p.get("items"), p.get("item_times"), p.get("neutral_item"), item_icons)
    if bear:
        bear_top = top + SLOT_H + 28
        _draw_items(img, draw, bear_top, p.get("bear_items"), p.get("bear_item_times"), p.get("bear_neutral"),
                    item_icons)
        draw_text(draw, (ITEMS_X - 10, top + SLOT_H / 2), "Герой", 14, MUTED, anchor="rm")
        draw_text(draw, (ITEMS_X - 10, bear_top + SLOT_H / 2), "Медведь", 14, MUTED, anchor="rm")
    for cy, key, tag, color in ((mid - 15, "shard", "Ш", ACCENT), (mid + 15, "scepter", "С", GOLD)):
        if not p.get(key):
            continue
        icon_w = paste_upgrade(img, key, TAGS_X, cy, UPGRADE_SIZE)
        if icon_w is None:
            icon_w = cards.pill(img, draw, TAGS_X, cy, tag, BG, color, size=13, pad=5)
        when = clock(cards.finite(p.get(f"{key}_time")))
        if when:  # время покупки шарда/скипетра — справа от значка, как у предметов
            draw_text(draw, (TAGS_X + icon_w + 6, cy), when, 15, TIME_COLOR, anchor="lm", track=False,
                      max_w=ITEMS_END - TAGS_X - icon_w - 6, shrink=12)


def _name_lines(name: str, width: float) -> tuple[str, ...]:
    """Используем свободную высоту строки, прежде чем обрезать значимую часть ника."""
    if cards.text_width(name, 20, True) <= width:
        return (name,)
    # В первой строке многоточие не нужно. Переносим целое слово, если остаётся место.
    cut = len(cards._fit(name, 20, True, width)) - 1
    space = name.rfind(" ", 2, cut + 1)  # не оставлять только звезду у отслеживаемого игрока
    if space > 0 and cards.text_width(name[space + 1:], 20, True) <= width:
        cut = space
    return name[:cut].rstrip(), name[cut:].lstrip()


def _draw_row(img, draw, y: int, p: dict, tracked: dict, icons: dict, item_icons: Optional[dict] = None,
              build: bool = False, top_nw: float = 0, best: Optional[dict] = None) -> None:
    best = best or {}
    account_id = _id(p.get("account_id"))
    mine = account_id is not None and account_id in tracked
    row_h = _row_h(p)
    box = (PAD, y, MATCH_WIDTH - PAD, y + row_h)
    if mine:  # свой игрок: золотой отсвет слева, полоса и звезда у ника
        cards.gradient_panel(img, box, cards.mix(TRACKED_PANEL, TRACKED_MARK, 0.2), TRACKED_PANEL, radius=cards.R_TILE,
                             outline=cards.mix(TRACKED_PANEL, TRACKED_MARK, 0.28))
        cards.edge_stripe(img, PAD, y, y + row_h, TRACKED_MARK)
    else:
        cards.panel(img, box, PANEL, radius=cards.R_TILE)
    mid = y + row_h / 2

    _portrait(img, draw, PAD + 24, mid, p, icons)
    name_w = NAME_W if build else NAME_W_FREE
    if _has_bear(p):
        name_w = ITEMS_X - 10 - cards.text_width("Медведь", 14) - 12 - NAME_X
    name = clean(tracked.get(account_id) or p.get("name"))[:160] or "Скрытый профиль"
    star = "★ " if mine else ""
    lines = _name_lines(star + name, name_w)
    wrapped = len(lines) == 2
    levels = cards.hero_level_text(p.get("level"), p.get("plus_xp"))
    first_y = mid - (34 if wrapped else 23) if levels else mid - (24 if wrapped else 14)
    for i, line in enumerate(lines):
        draw_text(draw, (NAME_X, first_y + i * 22), line, 20 if wrapped else 26,
                  GOLD if mine else FG, bold=True, anchor="lm", max_w=name_w, shrink=20)
    hero = hero_name(_id(p.get("hero_id")))
    if _position(p) != 9:
        hero += f"  ·  P{p['position']}"
    hero_y = mid + (12 if wrapped else 4) if levels else mid + (23 if wrapped else 18)
    draw_text(draw, (NAME_X, hero_y), hero, 20, MUTED, anchor="lm", max_w=name_w, shrink=15)
    if levels:
        cards.draw_hero_levels(img, draw, NAME_X, hero_y + 23, name_w, p.get("level"), p.get("plus_xp"))
    if build:
        _draw_build(img, draw, y, p, item_icons or {})

    cols = {key: cx for key, cx, _ in COLUMNS}
    _draw_kda(draw, cols["kda"], mid, p, 28)

    net_worth = _stat(p.get("net_worth"))
    if net_worth and top_nw > 0:
        # полоска — доля от самого богатого в матче: расклад по золоту виден без чтения десяти чисел
        draw_text(draw, (cols["nw"], mid - 8), _k(net_worth), 26, GOLD, bold=True, anchor="mm",
                  max_w=104, shrink=18)
        cards.bar(img, (cols["nw"] - 48, mid + 16, cols["nw"] + 48, mid + 22), net_worth / top_nw,
                  cards.mix(GOLD, PANEL, 0.25), track=cards.mix(PANEL, "#ffffff", 0.08))
    else:
        draw_text(draw, (cols["nw"], mid), _k(net_worth), 26, GOLD, bold=True, anchor="mm",
                  max_w=104, shrink=18)
    hits = _pair(p.get("last_hits"), p.get("denies"), "/")
    draw_text(draw, (cols["lh"], mid), hits, 22, MUTED if hits == "—" else FG, anchor="mm",
              track=False, max_w=112, shrink=16)
    gpm = _stat(p.get("gpm"))
    econ = _pair(gpm, p.get("xpm"), " / ")
    # лучший в матче GPM и урон — жирным и ярче, остальные чуть приглушены: лидер столбца находится взглядом
    calm = cards.mix(FG, MUTED, 0.3) if best.get("gpm") is not None else FG
    top = gpm is not None and gpm == best.get("gpm")
    draw_text(draw, (cols["gpm"], mid), econ, 24, FG if top else calm, bold=top, anchor="mm", max_w=144, shrink=17)
    tower = _stat(p.get("tower_damage"))
    calm = cards.mix(FG, MUTED, 0.3) if best.get("hero_damage") is not None else FG
    top = p.get("hero_damage") is not None and p.get("hero_damage") == best.get("hero_damage")
    draw_text(draw, (cols["dmg"], mid - (11 if tower is not None else 0)), _k(_stat(p.get("hero_damage"))),
              24, FG if top else calm, bold=top, anchor="mm", max_w=120, shrink=17)
    if tower is not None:  # урон по зданиям — вторым рядом: в колонке нет места для двух чисел в строку
        draw_text(draw, (cols["dmg"], mid + 15), f"{_k(tower)} здания", 17, MUTED, anchor="mm",
                  max_w=120, shrink=13)
    if _id(p.get("rank_tier")):  # ранг игрока (медаль) — справа от талантов
        cards.paste(img, cards.rank_badge(p["rank_tier"], RANK_BADGE), cols["rank"] - RANK_BADGE / 2,
                    mid - RANK_BADGE / 2)
    talents = tree_rows(_sequence(p.get("talents")))
    if talents:  # дерево талантов — в колонке, где раньше стоял IMP
        cx = cols["talents"]
        cards.talent_tree(img, (cx - TREE_W / 2, mid - TREE_H / 2, cx + TREE_W / 2, mid + TREE_H / 2), talents,
                          TRACKED_PANEL if mine else PANEL)
