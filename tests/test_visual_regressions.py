"""Проверки геометрии и пограничных значений, не зависящие от пиксель-в-пиксель снимков."""
import io

from PIL import Image

from mmrbot import cards, charts
from mmrbot.stats_image import render_stats_image


def test_fitting_handles_tiny_controls_and_long_names_in_logarithmic_steps():
    calls = []

    def measure(text):
        calls.append(len(text))
        return len(text)

    assert cards._ellipsize("Я" * 16_000, measure, 5) == "ЯЯЯЯ…"
    assert len(calls) < 20
    assert cards.fit("За неделю", cards.font(18), 1) == ""
    assert cards.text_width("", 18, track=True) == 0
    assert cards.clean(0) == "0" and cards.clean("😀\ufe0f") == ""
    canvas = cards.Canvas(height=80, width=200)
    before = canvas.img.tobytes()
    for width in (-1, 0, 1):
        cards.draw_text(canvas.draw, (0, 0), "Игрок", 20, max_w=width)
    assert canvas.img.tobytes() == before


def test_text_fit_measures_the_same_spacing_that_gets_drawn():
    label = "АБВ ГДЕ ЖЗИ КЛМ"
    exact = cards.text_width(label, 18, True, False)
    assert cards._fit(label, 18, True, exact, track=False) == label
    fitted = cards._fit(label, 18, True, exact, track=True)
    assert fitted.endswith("…") and cards.text_width(fitted, 18, True, True) <= exact
    assert cards._text_mask(fitted, 18, True, True)[3] == cards.text_width(fitted, 18, True, True)


def test_resized_icons_and_avatars_preserve_source_transparency():
    data = cards.to_png(Image.new("RGBA", (64, 64), (72, 12, 73, 80)))
    assert cards.hero_icon(data, 1, 64, 64).getpixel((32, 32))[3] == 80
    assert cards.avatar(data, "А", 64).getpixel((32, 32))[3] == 80


def test_narrow_winrate_bar_does_not_paint_a_mixed_result_as_a_loss():
    canvas = cards.Canvas(height=36, width=40, accent=None)
    cards.winrate_bar(canvas.img, (0, 0, 20, 12), 3, 1)
    assert canvas.img.getpixel((6, 6)) == cards._rgb(cards.WIN)
    assert canvas.img.getpixel((18, 6)) != cards._rgb(cards.WIN)


def test_one_column_header_and_empty_numeric_values(drawn):
    render_stats_image("Неделя", None, ("НЕДЕЛЯ", cards.ACCENT), [
        {"name": "Первый", "big": 0, "streak": ("W",), "form": []},
        {"name": "Новый игрок", "big": None, "streak": ("Q", 9)},
    ])
    labels = [text for text, _, _ in drawn]
    assert "0" in labels and "—" in labels
    assert sum(s.lower() == "неделя" for s in labels) == 1
    assert not any("подряд" in s for s in labels)


def test_thinning_preserves_equal_timestamp_order_and_hard_cap():
    points = [(3, i % 7 - 3) for i in range(1000)]
    for limit in (0, 1, 2, 3, 4, 5, 80, 300):
        result = charts._thin(points, limit)
        assert len(result) <= limit
        if limit >= 2:
            assert result[0] == points[0] and result[-1] == points[-1]
        if limit >= 4:
            assert max(v for _, v in result) == 3
    # Первый пик предшествует минимуму несмотря на одинаковое время.
    assert charts._thin([(1, v) for v in (0, 9, 4, -6, 0)], 4) == [(1, v) for v in (0, 9, -6, 0)]


def test_end_labels_stay_within_plot_and_near_their_own_lines():
    assert charts._spread_labels([], 10) == []
    positions = charts._spread_labels([100, 100, 0, 50, 0], 12, 0, 100)
    assert positions[3] == 50
    assert sorted(positions) == [0, 12, 50, 88, 100]


def test_chart_with_empty_series_and_one_game_keeps_the_plot_above_the_table(drawn, monkeypatch):
    from matplotlib.axes import Axes

    renderer = Axes.text
    artists = []

    def spy(*args, **kwargs):
        artist = renderer(*args, **kwargs)
        artists.append(artist)
        return artist

    monkeypatch.setattr(Axes, "text", spy)
    assert charts.series_stats([]) == (0, 0, 0)
    empty = charts.render_mmr_chart({"Пропуск": []}, "Рейтинг", "UTC")
    graph = charts.render_mmr_chart({"Пропуск": [], "$Игрок$": [(123, -25)]}, "Рейтинг", "UTC")
    plot = Image.open(io.BytesIO(graph))
    assert plot.width == 1280 and plot.height > Image.open(io.BytesIO(empty)).height + 440
    labels = {artist.get_text(): artist for artist in artists}
    assert "$Игрок$" in labels and "Пропуск" not in labels
    assert not labels["$Игрок$"].get_parse_math()
    assert "За этот период игр нет" in [text for text, _, _ in drawn]


def test_finite_excludes_missing_or_invalid_measures_only():
    assert cards.finite(0) == 0 and cards.finite(-3.25) == -3.25
    for value in (None, False, True, "4", float("inf"), float("-inf"), float("nan")):
        assert cards.finite(value) is None
        assert cards.signed(value) == "—"
        assert cards.delta_color(value) == cards.MUTED


def test_level_row_never_obscures_portrait_or_following_row():
    from PIL import ImageChops

    for r in (12, 14):
        for level, xp in ((26, 72050), (26, None), (None, 19364)):
            canvas = cards.Canvas(160, width=300)
            x, y, w, h = 64, 15, 112, 63
            canvas.img.paste("#123456", (x, y, x + w, y + h))
            old = canvas.img.copy()
            cards.hero_badges(canvas.img, canvas.draw, x, y, w, h, level, xp, level_r=r)
            left, top, right, bottom = ImageChops.difference(old, canvas.img).getbbox()
            assert x <= left < right <= x + w
            assert y + h + 2 <= top < bottom <= y + h + cards.hero_badges_height(level, xp, r)
    assert cards.hero_badges_height(float("nan"), float("inf")) == 0
    assert cards.hero_badges_height(0, 0) == 0


def test_classic_rank_width_and_long_name_do_not_hide_score(monkeypatch):
    texts = []
    mask = cards._text_mask

    def collect(text, *args):
        texts.append(text)
        return mask(text, *args)

    monkeypatch.setattr(cards, "_text_mask", collect)
    png = render_stats_image("Рейтинг", "За неделю", None, [
        {"name": "W" * 32, "big": "≈12775", "sub": "+11275 за 2813 игр", "wins": 1632, "losses": 1181,
         "streak": ("W", 12), "rank_text": "Титан #1147", "rank_tier": 80},
        {"name": "Игрок", "big": float("nan"), "wins": None, "losses": 12, "rank_tier": "N/A"},
    ])
    assert Image.open(io.BytesIO(png)).width == 1280
    assert "".join(label for label in texts if label.startswith("W")) == "W" * 32
    assert {"12775", "1632–1181", "▲ 12 подряд", "—"} <= set(texts)
    assert "0–12" not in texts and "nan" not in texts


def test_classic_graph_fits_wide_nick_without_overwriting_mmr(monkeypatch):
    from matplotlib.axes import Axes

    artists = []
    original = Axes.text

    def capture(*args, **kwargs):
        artist = original(*args, **kwargs)
        artists.append(artist)
        return artist

    monkeypatch.setattr(Axes, "text", capture)
    charts.render_mmr_chart({"W" * 32: [(100, 10025)], "Штурман северного ветра": [(120, 25)]}, "MMR", "UTC")
    labels = {artist.get_text(): artist for artist in artists}
    assert "Штурман северного ветра" in labels
    long = next(artist for text, artist in labels.items() if text.startswith("W") and text.endswith("…"))
    assert long.get_window_extent().x1 < labels["+10025"].get_window_extent().x0 - 20
