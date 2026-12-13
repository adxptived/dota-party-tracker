"""Регрессии табло и страницы истории: частичные данные, инвентарь и исходы."""
from io import BytesIO

from PIL import Image

from mmrbot import match_image as match
from mmrbot.match_list_image import render_match_list_image


def _side(radiant):
    return [{"is_radiant": radiant, "kills": 3, "net_worth": 11000} for _ in range(5)]


def _text(drawn):
    return [text for text, _, _ in drawn]


def test_partial_lineups_never_invent_team_totals_or_timestamp(drawn):
    players = _side(True) + _side(False)[:4]
    match.render_match_image({"players": players}, {})
    labels = _text(drawn)
    assert "15" not in labels and "12" not in labels
    assert not any("золота" in s or "1970" in s or "None" in s for s in labels)


def test_explicit_score_takes_precedence_over_sum_of_kills(drawn):
    players = _side(True) + _side(False)
    match.render_match_image({"players": players, "radiant_score": 19, "dire_score": 21}, {})
    assert "19" in _text(drawn) and "21" in _text(drawn)
    assert "15" not in _text(drawn)


def test_bad_scores_do_not_turn_missing_statistics_into_zero(drawn):
    players = _side(True) + _side(False)
    players[0].update(kills=None, net_worth=float("nan"))
    match.render_match_image({"players": players, "radiant_score": True, "dire_score": 9}, {})
    assert not any(s in {"0", "9", "12", "15"} or "золота" in s for s in _text(drawn))


def test_item_holes_keep_times_aligned_and_seventh_slot_is_not_drawn(drawn):
    row = {"items": [1, None, 3, False, 0, 6, 7], "item_times": (0, 60, 120, 180, 240, 300, 360)}
    match.render_match_image({"players": [row]}, {})
    assert {"0:00", "2:00", "5:00"} <= set(_text(drawn))
    assert not {"1:00", "3:00", "4:00", "6:00"}.intersection(_text(drawn))


def test_shard_and_bear_neutral_do_not_require_normal_items(drawn):
    row = {"is_radiant": True, "shard": True, "shard_time": 1250}
    base = Image.open(BytesIO(match.render_match_image({"players": [row]}, {})))
    assert "20:50" in _text(drawn)
    bear = Image.open(BytesIO(match.render_match_image({"players": [dict(row, bear_neutral=100)]}, {})))
    assert bear.height > base.height and "Медведь" in _text(drawn)


def test_broken_player_payload_and_cache_do_not_crash_or_guess_a_side(drawn):
    row = {"name": "🎮" + "Имя" * 50, "position": "BAD", "talents": 42, "hero_id": {}, "items": 123,
           "item_times": float("nan"), "net_worth": "123", "xpm": float("inf"), "level": float("nan"),
           "gpm": "bad", "hero_damage": "100", "rank_tier": "60", "last_hits": 3, "denies": "bad"}
    raw = match.render_match_image({"players": [None, row], "duration": float("inf"), "start_time": 10**40},
                                   {}, fmt="JPEG")
    assert Image.open(BytesIO(raw)).format == "JPEG"
    assert "ИГРОКИ" in _text(drawn) and "DIRE" not in _text(drawn)


def test_history_unknown_result_neutral_only_and_zero_minutes(drawn):
    row = {"n": 1, "hero_id": 1, "name": "Anti-Mage", "won": None, "delta": float("nan"), "minutes": 0}
    plain = render_match_list_image("Матчи", None, [row])
    assert plain != render_match_list_image("Матчи", None, [dict(row, neutral_item=55)])
    labels = _text(drawn)
    assert "0 мин" in labels and "—" in labels
    assert not {"поражение", "победа", "0"}.intersection(labels)


def test_numeric_zero_is_distinct_from_missing_in_all_stat_pairs(drawn):
    row = dict(kills=0, deaths=None, assists=2, last_hits=0, denies=None, gpm=None, xpm=500, tower_damage=0)
    match.render_match_image({"players": [row], "start_time": 0, "duration": 0}, {})
    assert {"0", "—", "2", "0:00", "0/—", "— / 500", "0 здания"} <= set(_text(drawn))
    assert not any("1970" in text for text in _text(drawn))


def test_triple_digit_kda_does_not_overlap_build_or_gold(monkeypatch):
    widths = []
    draw_kda = match.cards.kda

    def checked(*args, **kwargs):
        width = draw_kda(*args, **kwargs)
        widths.append(width)
        return width

    monkeypatch.setattr(match.cards, "kda", checked)
    row = dict(kills=105, deaths=110, assists=118, net_worth=48000, shard=True, shard_time=6500, items=[1] * 6)
    match.render_match_image({"players": [row]}, {})
    render_match_list_image("Матчи", None, [dict(row, double_down=True, delta=100)])
    assert len(widths) == 2 and all(width <= 148 for width in widths)


def test_druid_long_name_and_timings_stay_inside_their_columns(monkeypatch):
    calls = {}
    draw_text = match.draw_text

    def checked(draw, xy, text, size, fill, *args, **kwargs):
        calls[text] = (xy, kwargs.get("max_w"))
        return draw_text(draw, xy, text, size, fill, *args, **kwargs)

    monkeypatch.setattr(match, "draw_text", checked)
    name = "Очень длинное имя" * 6
    row = dict(name=name, hero_id=80, level=30, plus_xp=73000, items=[1], item_times=[6500],
               bear_items=[2], bear_item_times=[6750], scepter=True, scepter_time=6800)
    match.render_match_image({"players": [row]}, {})
    names = [calls[text] for text in calls if text and text in name]
    assert len(names) == 2
    for (x, _), room in names:
        assert x + room < calls["Медведь"][0][0] - match.cards.text_width("Медведь", 14)
    assert calls["108:20"][1] == calls["112:30"][1] == match.SLOT_W
    (x, _), room = calls["113:20"]
    assert x + room <= match.ITEMS_END
    bottom = match.HEAD_H + match.TEAM_HEAD_H + match.ROW_BEAR_H
    assert calls["112:30"][0][1] + 8 <= bottom


def test_level_row_is_reserved_only_when_a_badge_exists():
    from mmrbot import match_list_image as history

    row = dict(level=30, plus_xp=73000)
    for renderer in (match, history):
        assert renderer._row_h(row) >= match.ICON_H + 24 + 8
        assert renderer._row_h({"level": None, "plus_xp": 0}) == renderer.ROW_H


def test_history_long_utc_details_show_the_full_creep_count(monkeypatch):
    from mmrbot import match_list_image as history
    from mmrbot.card_data import match_list_rows

    captured = []
    original = history.draw_text

    def checked(draw, xy, text, size, fill, *args, **kwargs):
        limit = kwargs.get("max_w")
        if limit and ("UTC" in text or "GPM" in text):
            size = match.cards.fit_size(text, size, False, limit, kwargs["shrink"], track=False)
            assert match.cards.text_width(text, size, track=False) <= limit
            captured.append((xy[1], text))
        return original(draw, xy, text, size, fill, *args, **kwargs)

    monkeypatch.setattr(history, "draw_text", checked)
    game = dict(match_id=42, hero_id=11, start_time=1796990100, duration=6300, position=2, gpm=1111, last_hits=1150)
    rows = match_list_rows([game], 0, 25, tz="UTC")
    raw = history.render_match_list_image("Матчи", None, rows)
    assert len(captured) == 2 and captured[1][0] - captured[0][0] >= 20
    assert captured[0][1].endswith("UTC · 105 мин") and captured[1][1] == "P2 · 1111 GPM · 1150 крипов"
    short = history.render_match_list_image("Матчи", None, [dict(rows[0], when="", extra="")])
    assert Image.open(BytesIO(raw)).size == Image.open(BytesIO(short)).size


def test_tracked_names_can_be_told_apart_without_hiding_hero_or_role(drawn):
    names = {1: "Последний поезд до Москвы", 2: "Последний поезд до Минска"}
    players = [dict(account_id=i, hero_id=i, items=[1], position=i, is_radiant=True) for i in names]
    with_names = match.render_match_image({"players": players}, names)
    labels = _text(drawn)
    for name in names.values():
        lines = match._name_lines("★ " + name, match.NAME_W)
        assert len(lines) == 2 and " ".join(lines) == "★ " + name
        assert all(line in labels and match.cards.text_width(line, 20, True) <= match.NAME_W for line in lines)
    assert {"Anti-Mage  ·  P1", "Axe  ·  P2"} <= set(labels)
    short = match.render_match_image({"players": players}, {1: "A", 2: "B"})
    assert Image.open(BytesIO(with_names)).size == Image.open(BytesIO(short)).size


def test_item_times_fit_six_slots_without_distorting_three_digit_minutes(monkeypatch):
    ticks = []
    original = match.draw_text

    def checked(draw, xy, text, size, fill, *args, **kwargs):
        if kwargs.get("max_w") == match.SLOT_W:
            actual = match.cards.fit_size(text, size, False, match.SLOT_W, kwargs["shrink"], track=False)
            assert match.cards.text_width(text, actual, track=False) <= match.SLOT_W
            ticks.append((text, actual))
        return original(draw, xy, text, size, fill, *args, **kwargs)

    monkeypatch.setattr(match, "draw_text", checked)
    player = dict(items=[1] * 6, item_times=[0, None, 900, 3599, 5999, 6500])
    match.render_match_image({"players": [player]}, {})
    assert [t for t, _ in ticks] == ["0:00", "15:00", "59:59", "99:59", "108:20"]
    assert all(size >= 14 for _, size in ticks[:-1]) and ticks[-1][1] >= 13
