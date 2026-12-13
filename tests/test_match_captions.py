"""Недостоверные поля в короткой подписи к фото матча не заменяем нулями или датой эпохи."""
import pytest

from mmrbot.formatting import render_match_caption


@pytest.mark.parametrize("start", [None, 0, float("nan"), 10**80])
def test_caption_never_invents_time_a_winner_or_missing_kda(start):
    player = dict(account_id=2, is_radiant=None, name="<Echo>", kills=None, deaths=0, assists=5, hero_id=2)
    match = dict(match_id=123, start_time=start, duration=None, players=[None, player])
    caption = render_match_caption(match, {}, 2)
    assert "–/0/5" in caption and "&lt;Echo&gt;" in caption
    assert not any(x in caption for x in ("01.01", "1970", "Победа", "Поражение", "0/0/5", "None"))
    assert render_match_caption(match, {}) == "<b>Матч 123</b>"


def test_caption_does_not_convert_unknown_player_side_to_a_defeat():
    row = dict(account_id=1, is_radiant=None, hero_id=None, name="Игрок")
    caption = render_match_caption({"match_id": 43, "radiant_win": True, "players": [row]}, {}, 1)
    assert "Победа Radiant" in caption and "Поражение" not in caption and "0/0/0" not in caption
