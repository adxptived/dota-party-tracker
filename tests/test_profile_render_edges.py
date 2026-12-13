"""Регрессии коротких профилей, пропусков в API и скользящего окна сводки."""
import io

import pytest
from PIL import Image

from mmrbot import alert_image, cards, daily_image, player_image


def _check(data):
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "PNG" and image.width == cards.WIDTH
        image.verify()


@pytest.mark.parametrize("heroes", [[], [{"hero_id": 1, "games": 1, "wins": 1}]])
def test_one_match_does_not_overlap_the_stats(monkeypatch, heroes):
    positions = {}
    original_kda, original_cells = cards.kda, cards.stat_cells

    def kda(draw, x, y, *args, **kwargs):
        positions["kda"] = y
        return original_kda(draw, x, y, *args, **kwargs)

    def cells(draw, x, y, *args, **kwargs):
        positions["cells"] = y
        return original_cells(draw, x, y, *args, **kwargs)

    monkeypatch.setattr(cards, "kda", kda)
    monkeypatch.setattr(cards, "stat_cells", cells)
    last = {"hero_id": 1, "level": 30, "plus_xp": 72050, "kills": 10, "deaths": 2, "assists": 5,
            "stats": [("Время", "35 мин"), ("GPM", "600"), ("Урон", "22k")]}
    _check(player_image.render_player_image({"name": "Тест", "heroes": heroes, "last_game": last}))
    assert positions["cells"] - positions["kda"] >= 60


def test_public_profile_missing_result_and_invalid_series(drawn):
    card = {"name": "Тест", "headline_note": "винрейт за 1 игру", "mmr_text": "100%", "series": [None, float("nan")],
            "recent": [{"hero_id": 1, "won": None, "delta": 25}], "recent_mmr": False}
    _check(player_image.render_player_image(card))
    texts = [t for t, _, _ in drawn]
    assert {"100%", "НЕТ ИСХОДА"} <= set(texts)
    assert not {"Поражение", "MMR", "+25", "ТОП ГЕРОЕВ", "ПОСЛЕДНЯЯ ИГРА"}.intersection(texts)


@pytest.mark.parametrize("seconds", [float("inf"), float("-inf"), float("nan"), True, "300"])
def test_invalid_timing_not_rendered(seconds):
    assert alert_image.clock(seconds) == ""


def test_slot_holes_preserve_purchase_times_across_both_cards(drawn):
    build = {"items": [2, 0, 10, None, False, 12, 99], "item_times": [60, 120, 180, 240, 300, 360, 420],
             "bear_items": [None, 3], "bear_item_times": [480, 540]}
    _check(alert_image.render_alert_image({"rows": [dict(build, name="Друид", hero_id=80)]}))
    _check(daily_image.render_daily_image({"best_game": {"hero_id": 80, "build": build}}))
    times = [s for s, _, _ in drawn if s.endswith(":00")]
    assert times == ["1:00", "3:00", "6:00", "9:00"] * 2


def test_duplicate_player_names_do_not_get_two_mvp_tags(drawn):
    rows = [{"name": "Друг", "imp": 14, "won": True}, {"name": "Друг", "imp": 21, "won": True}]
    _check(alert_image.render_alert_image({"rows": rows}))
    assert sum(t == "MVP" for t, _, _ in drawn) == 1


def test_partial_rows_and_missing_gold_still_show_score(drawn):
    event = {"rows": [{"name": "А", "is_radiant": False}, {"name": "Б"}],
             "score": {"radiant": 16, "dire": 7, "gold": [None, 52000]}, "start_time": 10**16}
    _check(alert_image.render_alert_image(event))
    texts = [t for t, _, _ in drawn]
    assert "7 : 16" in texts and not {"ЗОЛОТО", "MVP", "ПОРАЖЕНИЕ"}.intersection(texts)
    assert "Поражение" not in alert_image.alert_caption(event)


def test_legacy_double_down_does_not_reapply_explicit_delta():
    event = {"rows": [{"name": "А", "won": False, "double": True, "step": 25},
                      {"name": "Б", "won": True, "double": True, "delta": 50, "step": 25}]}
    caption = alert_image.alert_caption(event)
    assert "А −50" in caption and "Б +50" in caption


def test_daily_timeline_clamps_visible_games_and_skips_outside_window():
    span = daily_image._game_span
    assert span(0, 100, 100, 200) is None
    assert span(200, 202, 100, 200) is None
    assert span(180, 130, 100, 200) is None
    assert span(180, None, 100, 200) is None
    assert span(95, 130, 100, 200)[0] == daily_image.LANE_X
    left, right = span(199.99, 201, 100, 200)
    assert daily_image.LANE_X <= left < right <= daily_image.RIGHT


def test_timeline_with_empty_window_is_omitted():
    view = {"title": "Итоги", "timeline": {"since": 100, "until": 100, "lanes": [{"name": "А"}]}}
    assert daily_image.render_daily_image(view) == daily_image.render_daily_image({"title": "Итоги"})


def test_build_icon_alpha_is_preserved():
    buf = io.BytesIO()
    Image.new("RGBA", (24, 24), (100, 200, 0, 0)).save(buf, "PNG")
    for func in (alert_image._item_icon, alert_image._neutral_icon):
        icon = func(buf.getvalue())
        assert icon.getchannel("A").getextrema() == (0, 0)


def test_classic_levels_below_portrait_and_no_streak_arrows(drawn, monkeypatch):
    badges = []
    draw_levels = cards.portrait_levels

    def remember(img, draw, x, y, w, h, level, xp, **kwargs):
        badges.append((w, level, xp, cards.hero_badges_height(level, xp, kwargs.get("level_r", 14))))
        return draw_levels(img, draw, x, y, w, h, level, xp, **kwargs)

    monkeypatch.setattr(cards, "portrait_levels", remember)
    row = {"name": "Тест", "hero_id": 12, "level": 26, "plus_xp": 72050, "won": True,
           "streak_type": "W", "streak_len": 3}
    _check(player_image.render_player_image({"name": "Тест", "streak": ("W", 3), "recent": [row], "last_game": row}))
    _check(daily_image.render_daily_image({"best_game": dict(row, player="Тест")}))
    _check(alert_image.render_alert_image({"rows": [row]}))
    texts = [t for t, _, _ in drawn]
    assert [height for *_, height in badges] == [28, 24, 28, 28]
    assert texts.count("3 победы подряд") == 2
    assert not any("▲" in t or "▼" in t for t in texts)


def test_missing_level_fields_are_independent():
    assert cards.hero_badges_height(19, None) == 28
    assert cards.hero_badges_height(None, 31050) == 28
    assert cards.hero_badges_height(float("nan"), -1) == 0
    assert alert_image.streak_word("W", 11) == "побед"
    assert alert_image.streak_word("L", 23) == "поражения"
    assert alert_image.streak_word("L", 1) == ""


def test_classic_alert_start_utc_is_not_clipped(drawn):
    event = {"match_id": 7812345678, "rows": [{"name": "А", "won": True, "is_radiant": True}],
             "score": {"radiant": 41, "dire": 27, "gold": (98400, 86000)},
             "start_time": 1791828720, "duration": 2280}
    _check(alert_image.render_alert_image(event, "UTC"))
    assert {"ЗОЛОТО", "+12.4k", "12.10 18:12 UTC"} <= {s for s, _, _ in drawn}


def test_classic_daily_seventh_stat_visible_and_unknown_outcome_neutral(drawn):
    best = {"hero_id": 12, "level": 26, "stats": [{"label": "Тест", "value": str(i)} for i in range(6)]}
    before = daily_image.render_daily_image({"best_game": best})
    best["stats"].append({"label": "Длительность", "value": "38:23"})
    after = daily_image.render_daily_image({"best_game": best})
    assert Image.open(io.BytesIO(after)).height > Image.open(io.BytesIO(before)).height
    texts = {s for s, _, _ in drawn}
    assert "38:23" in texts and "ПОРАЖЕНИЕ" not in texts
