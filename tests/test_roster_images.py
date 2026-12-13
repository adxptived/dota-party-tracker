"""Пограничные данные в исходных однофайловых рендерах пати."""

from io import BytesIO

import pytest
from PIL import Image

from mmrbot import cards, records_image
from mmrbot.compare_image import render_compare_image
from mmrbot.contest_image import _places, render_contest_image
from mmrbot.heroes_image import game_results, render_hero_image, render_player_heroes_image
from mmrbot.matchups_image import render_matchups_image
from mmrbot.records_image import render_records_image
from mmrbot.together_image import _duo_names, _heat, _pairs, render_together_image


def _texts(drawn):
    return [text for text, _, _ in drawn]


def test_compare_original_table_retains_ranks_zero_and_slots(drawn):
    rows = [{"name": "А", "power": 0, "index_text": 0, "rank_tier": 75, "rank_text": "Divine 5",
             "cells": [{"value": 0}, {"value": "nan%"}, None, {"value": "607", "rank": 1}]},
            {"name": "Б", "power": None, "cells": []}]
    raw = render_compare_image(rows)
    with Image.open(BytesIO(raw)) as image:
        assert image.width == cards.WIDTH and image.format == "PNG"
    labels = _texts(drawn)
    assert {"ИГРОК", "ИНДЕКС", "ПЕРФ", "ВИНРЕЙТ", "KDA", "GPM", "Divine 5", "#1"}.issubset(labels)
    assert labels[labels.index("0"):labels.index("607") + 1] == ["0", "0", "—", "—", "607"]
    assert "nan%" not in labels


def test_unrated_players_get_neither_gold_stripe_nor_fake_first_place(monkeypatch):
    places, stripes = [], []
    monkeypatch.setattr(cards, "place_badge", lambda *args: places.append(args[4]))
    monkeypatch.setattr(cards, "edge_stripe", lambda *args: stripes.append(args[4]))
    render_compare_image([{"name": "Новый", "power": None}, {"power": float("nan")}])
    assert not places and not stripes
    render_compare_image([{"power": 1, "power_rank": 1}, {"power": 1, "power_rank": 1}])
    assert places == [1, 1] and stripes == [cards.GOLD, cards.GOLD]


@pytest.mark.parametrize(("data", "expected"), [
    ({"games": 7}, (7, None, None, None)),
    ({"games": 7, "winrate": 0.5}, (7, None, None, 0.5)),
    ({"games": 0, "winrate": 0}, (0, None, None, None)),
    ({"games": 5, "wins": 0}, (5, 0, 5, 0)),
    ({"games": 5, "losses": 1}, (5, 4, 1, 0.8)),
    ({"wins": 1, "losses": 1}, (2, 1, 1, 0.5)),
    ({"games": 5, "wins": 8, "winrate": float("inf")}, (5, None, None, None)),
])
def test_missing_outcomes_are_not_losses(data, expected):
    assert game_results(data) == expected


def test_matrix_disregards_stale_and_mirrored_pairs():
    pairs = _pairs([{}, {}, {}], [
        None, {"a": -1, "b": 2, "games": 99}, {"a": 2, "b": 3, "games": 99},
        {"a": 1, "b": 1, "games": 99}, {"a": 2, "b": 1, "games": 0},
        {"a": 1, "b": 0, "games": 4, "wins": 2}, {"a": 0, "b": 1, "games": 3, "wins": 2},
        {"a": 0, "b": 2, "games": 2},
    ])
    assert pairs == [{"a": 0, "b": 1, "games": 4, "rate": 0.5}, {"a": 0, "b": 2, "games": 2, "rate": None}]
    assert _heat(None) == _heat(0.5) == cards.PANEL_HI
    assert _heat(0) != _heat(0.5) != _heat(1)


def test_no_invented_duo_and_both_long_names_represented(drawn):
    render_together_image({"games": 1, "wins": 1}, {"names": ("X", "Y"), "games": 0}, [], [])
    assert "ЛУЧШАЯ ПАРА" not in _texts(drawn)
    label = _duo_names(("А" * 50, "Б" * 50), 332)
    assert "А" in label and " + Б" in label
    assert cards.font(21, True).getlength(label) <= 332


def test_heroes_keep_real_zero_but_no_nan_or_invented_losses(drawn):
    row = {"hero_id": 7, "games": 3, "wins": None, "kda": float("nan"), "imp": float("inf"), "gpm": 0}
    roles = [{"position": 1, "label": "Керри", "games": 1, "kda": None}]
    render_player_heroes_image("Герои", None, None, [row], roles)
    labels = _texts(drawn)
    assert {"0", "3 игры", "1 игра", "KDA —"}.issubset(labels)
    assert not {"nan", "inf", "0–3", "0%"}.intersection(labels)


def test_hero_slots_keep_zero_minute_and_absent_timings(drawn):
    render_hero_image(2, "Axe", "за месяц", [], timings=[{}, None, {"item_id": 3, "avg": 0, "n": 2}])
    assert {"—", "0:00", "×2"}.issubset(_texts(drawn))


def test_matchups_keep_four_original_headings_and_zero_percent(drawn):
    render_matchups_image({"hard": [{"hero_id": 1, "games": 2, "wins": 0}], "easy": []})
    assert {"0–2", "0%", "ТЯЖЁЛЫЕ СОПЕРНИКИ", "УДОБНЫЕ СОПЕРНИКИ", "С НИМИ ХУЖЕ",
            "С НИМИ ЛУЧШЕ"}.issubset(_texts(drawn))


def test_records_zero_is_valid_but_nan_and_single_win_streak_are_not(drawn):
    render_records_image("ЗА МЕСЯЦ", [{"value": 0}, {"value": float("nan")}], ("Игрок", 1))
    labels = _texts(drawn)
    assert {"0", "—"}.issubset(labels)
    assert "nan" not in labels and not any("подряд" in label for label in labels)


def test_record_badges_clear_portrait_without_enlarging_tile(monkeypatch):
    positions = {}
    paste, draw_levels = cards.paste, cards.draw_hero_levels

    def save_icon(img, sprite, x, y):
        if sprite.size == (records_image.ICON_W, records_image.ICON_H):
            positions["bottom"] = y + sprite.height
        paste(img, sprite, x, y)

    def save_levels(img, draw, x, cy, w, level, plus_xp, **kwargs):
        positions[cards.hero_level_text(level, plus_xp)] = cy - 9
        return draw_levels(img, draw, x, cy, w, level, plus_xp, **kwargs)

    monkeypatch.setattr(cards, "paste", save_icon)
    monkeypatch.setattr(cards, "draw_hero_levels", save_levels)
    raw = render_records_image("ЗА МЕСЯЦ", [{"hero_id": 2, "level": 26, "plus_xp": 72050}])
    assert positions["Ур. 26 · D+ 30"] > positions["bottom"]
    assert Image.open(BytesIO(raw)).size == Image.open(BytesIO(render_records_image("ЗА МЕСЯЦ", [{}]))).size


def test_competition_ties_use_gold_tiebreak_and_skip_shared_places():
    table = [{"points": points, "golds": golds} for points, golds in [(8, 2), (8, 2), (8, 1), (5, 1)]]
    assert _places(table) == [1, 1, 3, 4]


def test_competition_includes_all_thirteen_awards_and_three_anti_awards(drawn):
    titles = [f"Категория {i}" for i in range(16)]
    noms = [{"title": title, "anti": i >= 13, "entries": [{"text": "1"}]} for i, title in enumerate(titles)]
    render_contest_image("ЗА НЕДЕЛЮ", [{"name": "A", "points": 3}, {"name": "B", "points": 1}], noms)
    assert [text for text in _texts(drawn) if text in titles] == titles
