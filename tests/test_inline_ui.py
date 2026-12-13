"""Inline: приватность результатов, бюджет фото, однократная загрузка и текстовый резерв."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerInlineQuery
from aiogram.types import InlineQueryResultArticle, InlineQueryResultCachedPhoto

from mmrbot import inline
from mmrbot.storage import Storage


@pytest.fixture
def roster(tmp_path):
    db = Storage(str(tmp_path / "inline.db"))
    for chat in (-1, -2):
        db.get_or_create_chat(chat)
    for chat, account, name, owner in (
        (-1, 11, "Orchid", None), (-1, 12, "Ori", 9), (-1, 13, "Or", None),
        (-2, 11, "Дубликат", 9), (-2, 14, "A&B", None),
    ):
        p = db.add_player(chat, account, name, 5100, 0, 0)
        if owner:
            db.link_user(chat, p.id, owner)
    inline._file_ids.clear()
    yield db
    inline._file_ids.clear()


def search(db, query="", allowed=frozenset()):
    return [p.display_name for _, p in inline.visible_players(db, 9, query, allowed)]


def test_inline_exact_name_prefix_id_and_access(roster):
    assert search(roster, "@OR") == ["Or", "Orchid", "Ori"]
    assert search(roster, "14") == ["A&B"]
    assert search(roster, allowed={-1})[0] == "Ori"
    assert len(search(roster)) == 4
    roster.set_chat_active(-2, False)
    assert search(roster, allowed={-2}) == []
    assert search(roster) == ["Ori", "Orchid", "Or"]
    assert inline.visible_players(roster, 777, "") == []


def test_single_snapshot_per_chat_and_safe_result_links(roster, monkeypatch):
    original = inline.service.gather_summaries
    calls = []

    async def snapshot(db, od, chat, **kwargs):
        assert od is None and kwargs["refresh"] is False
        calls.append(chat)
        return await original(db, od, chat, **kwargs)

    monkeypatch.setattr(inline.service, "gather_summaries", snapshot)
    results = asyncio.run(inline.build_results(roster, 9, ""))
    assert sorted(calls) == [-2, -1]
    assert len({r.id for r in results}) == len(results) == 4
    item = next(r for r in results if r.title == "A&B")
    assert "A&amp;B" in item.input_message_content.message_text
    assert item.id == "p:14"
    rows = item.reply_markup.inline_keyboard
    assert [b.url for b in rows[0]] == ["https://www.opendota.com/players/14", "https://www.dotabuff.com/players/14"]
    assert rows[1][0].switch_inline_query_current_chat == ""
    assert all(b.callback_data is None for row in rows for b in row)


def test_concurrent_inline_hits_share_render_and_upload(roster, monkeypatch):
    renders = []

    def png(card):
        renders.append(card["name"])
        return b"png"

    monkeypatch.setattr(inline.service, "_player_png", png)
    upload = AsyncMock(return_value="file")

    async def flow():
        return await asyncio.gather(*(inline.build_results(roster, 9, "Ori", upload) for _ in range(3)))

    results = asyncio.run(flow())
    assert renders == ["Ori"] and upload.await_count == 1
    assert all(isinstance(row[0], InlineQueryResultCachedPhoto) and row[0].reply_markup for row in results)


def test_slow_upload_cannot_block_inline(roster, monkeypatch):
    monkeypatch.setattr(inline, "IMAGE_BUDGET", .01)
    monkeypatch.setattr(inline.service, "_player_png", lambda _: b"png")

    async def hang(*_):
        await asyncio.Event().wait()

    async def flow():
        return await asyncio.wait_for(inline.build_results(roster, 9, "Or", hang), timeout=2)

    results = asyncio.run(flow())
    assert len(results) == 3 and all(isinstance(row, InlineQueryResultArticle) for row in results)


def test_rejected_file_recovers_with_private_text_and_evicts_cache(roster, monkeypatch):
    monkeypatch.setattr(inline.service, "_player_png", lambda _: b"png")
    rejected = TelegramBadRequest(method=AnswerInlineQuery(inline_query_id="local", results=[]),
                                 message="wrong file identifier")
    query = NS(from_user=NS(id=9), query="Ori", answer=AsyncMock(side_effect=[rejected, True]))
    telegram = NS(send_photo=AsyncMock(return_value=NS(photo=[NS(file_id="expired")])))
    asyncio.run(inline.on_inline(query, telegram, roster, inline_cache_chat=-100))
    first, second = query.answer.await_args_list
    assert isinstance(first.args[0][0], InlineQueryResultCachedPhoto)
    assert isinstance(second.args[0][0], InlineQueryResultArticle)
    assert second.kwargs["is_personal"] and second.kwargs["cache_time"] == 0
    assert not inline._file_ids


def test_file_cache_bounded(roster, monkeypatch):
    monkeypatch.setattr(inline, "MAX_FILES", 2)
    monkeypatch.setattr(inline.service, "_player_png", lambda _: b"png")
    upload = AsyncMock(return_value="ok")
    asyncio.run(inline.build_results(roster, 9, "", upload))
    assert len(inline._file_ids) == 2 and upload.await_count == 4


def test_link_hint_for_user_without_permitted_group(roster):
    query = NS(from_user=NS(id=9), query="", answer=AsyncMock())
    asyncio.run(inline.on_inline(query, None, roster, allowed_chats={-12345}))
    call = query.answer.await_args
    assert call.args[0] == [] and call.kwargs["is_personal"]
    assert call.kwargs["button"].start_parameter == "me"
