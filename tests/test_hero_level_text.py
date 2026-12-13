from PIL import ImageChops
import pytest

from mmrbot import cards, match_image
from scripts.render_samples import sample_match


@pytest.mark.parametrize(("hero", "xp", "expected"), [
    (26, 72050, "Ур. 26 · D+ 30"),
    (26, None, "Ур. 26"),
    (None, 72050, "D+ 30"),
    (0, 0, ""),
    (float("nan"), float("inf"), ""),
])
def test_level_values_and_missing_fields(hero, xp, expected):
    assert cards.hero_level_text(hero, xp) == expected


def test_portrait_text_fits_reserved_area_without_frame():
    canvas = cards.Canvas(130, width=180)
    before = canvas.img.copy()
    cards.portrait_levels(canvas.img, canvas.draw, 24, 4, 112, 63, 26, 72050, level_r=12)
    x0, y0, x1, y1 = ImageChops.difference(before, canvas.img).getbbox()
    assert 24 <= x0 < x1 <= 136
    assert 67 < y0 < y1 <= 91
    assert (x1 - x0) > 60


def test_match_level_text_stays_in_name_column_without_badge(monkeypatch):
    original = cards.draw_hero_levels
    captured = []

    def record(img, draw, x, cy, width, level, xp, **kw):
        captured.append((x, cy, width, cards.hero_level_text(level, xp)))
        return original(img, draw, x, cy, width, level, xp, **kw)

    def no_badge(*args, **kwargs):
        pytest.fail("Level card used a numeric badge")

    monkeypatch.setattr(cards, "draw_hero_levels", record)
    monkeypatch.setattr(cards, "number_plate", no_badge)
    match = sample_match()
    match["players"][0].update(name="Слишком длинное имя игрока для одной строки", level=26, plus_xp=72050, items=[1])
    match["players"][1].update(level=27)
    match_image.render_match_image(match, {})
    assert [item[-1] for item in captured] == ["Ур. 26 · D+ 30", "Ур. 27"]
    assert all(x == match_image.NAME_X and x + width < match_image.ITEMS_X for x, _, width, _ in captured)


def test_dota_plus_icon_is_used_in_narrow_rows_but_not_for_match_level(monkeypatch):
    canvas = cards.Canvas(130, width=180)
    original = cards.paste
    pasted = []

    def capture(img, sprite, x, y):
        pasted.append((sprite, x, y))
        return original(img, sprite, x, y)

    monkeypatch.setattr(cards, "paste", capture)
    cards.portrait_levels(canvas.img, canvas.draw, 24, 4, 112, 63, 26, None, level_r=12)
    assert not pasted
    cards.portrait_levels(canvas.img, canvas.draw, 24, 4, 112, 63, 26, 72050, level_r=12)
    [(sprite, x, y)] = pasted
    assert sprite is cards._plus_badge_icon("Grandmaster", 18)
    assert 24 <= x < x + sprite.width <= 136
    assert 67 < y < y + sprite.height <= 91
