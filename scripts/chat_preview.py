"""Локальные превью реального диспетчера aiogram. Ни сети, ни настроек, ни настоящих чатов.

python scripts/chat_preview.py ./preview
Все имена и результаты демонстрационные. От Telegram имитируются ответы API; отрисовка
клиента (включая масштабирование, шрифт и обрезку подписей) неизбежно условна.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack, asynccontextmanager
from copy import deepcopy
from html import unescape
from io import BytesIO
import json
from pathlib import Path
import random
import re
import sys
import tempfile
import time
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.methods import (
    EditMessageMedia, AnswerCallbackQuery, DeleteMessage, DeleteMessages, EditMessageReplyMarkup,
    EditMessageText, SendChatAction, SendMessage, SendPhoto,
)
from aiogram.types import Message, Update
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mmrbot import avatars, bot, cards, hero_icons, item_icons  # noqa: E402
from mmrbot.heroes import hero_slug  # noqa: E402
from mmrbot.storage import Storage  # noqa: E402

CHAT = {"id": -81234, "type": "supergroup"}
ME = {"id": 709, "is_bot": False, "first_name": "Alex"}
BOT = {"id": 909, "is_bot": True, "first_name": "Demo", "username": "demo_bot"}
USERS = ("Nova", "Штиль", "Mango", "kori", "Echo", "Орион", "Fjord", "Blitz", "June", "Raven")
HEROES = (1, 11, 14, 86, 50, 93, 35, 2, 7, 31)
MATCH = 7812345678
COMMANDS = {"match": f"/match {MATCH}", "compare": "/compare", "profile": "/player Nova", "history": "/matches Nova"}


class Disk:
    def __init__(self, folder, slug):
        self.folder, self.slug = ROOT / folder, slug

    def get_many(self, keys):
        result = {}
        for key in set(keys):
            if key and (slug := self.slug(key)) and re.fullmatch(r"[a-z0-9_]+", slug):
                path = self.folder / f"{slug}.png"
                if path.is_file():
                    result[key] = path.read_bytes()
        return result


class Provider:
    """Матч 5×5, в чате состоят только игроки первой команды."""
    def __init__(self, storage):
        self.calls = []
        self.now = now = int(time.time())
        rng = random.Random(422)
        self.match = {"match_id": MATCH, "start_time": now - 3600, "duration": 2280,
                      "radiant_win": True, "radiant_score": 38, "dire_score": 27, "players": []}
        storage.get_or_create_chat(CHAT["id"])
        for i, name in enumerate(USERS):
            acc = 1001 + i
            hero, pos = HEROES[i], i % 5 + 1
            profile = {"account_id": acc, "name": name, "is_radiant": i < 5, "hero_id": hero, "position": pos,
                       "kills": [14, 9, 6, 5, 4, 10, 6, 5, 4, 2][i], "deaths": [3, 4, 6, 8, 6, 6, 7, 7, 9, 9][i],
                       "assists": 11 + i, "imp": 20 - i * 4, "gpm": 721 - 65 * pos, "xpm": 803 - 48 * pos,
                       "net_worth": 31400 - 3200 * pos, "last_hits": 383 - 60 * pos, "denies": 16 - 2 * pos,
                       "hero_damage": 38240 - 4300 * pos, "tower_damage": 7200 - 1300 * pos,
                       "hero_healing": 1455 if pos >= 4 else 0, "level": 28 - pos, "plus_xp": 45200 - 4250 * pos,
                       "rank_tier": 74 - i % 5, "items": [63, 145, 147, 116, 139, 208] if pos == 1 else [63, 1, 116, 168, 160, 139],
                       "item_times": [304, 791, 1102, 1398, 1850, 2149], "shard": True, "shard_time": 1237,
                       "talents": [{"level": level, "pick": "right" if level % 10 else "left"}
                                   for level in (10, 15, 20, 25) if level <= 28 - pos], "neutral_item": 565}
            self.match["players"].append(profile)
            if i >= 5:
                continue
            old = now - 45 * 86400
            member = storage.add_player(CHAT["id"], acc, name, 5100 - i * 80, old, old)
            if i == 0:
                storage.link_user(CHAT["id"], member.id, ME["id"])
            storage.set_player_rank(member.id, profile["rank_tier"], None, now)
            storage.update_player_steam(member.id, name, f"avatar-{hero}")
            records = []
            for n in range(24):
                entry = dict(profile, match_id=MATCH - n, start_time=now - (n * 4 + 1) * 3600, player_slot=i,
                             radiant_win=True if n == 0 else rng.random() < (0.71 - i * 0.08), lobby_type=7,
                             duration=2280 if n == 0 else rng.randint(1520, 3100), party_size=5 if n == 0 else 1)
                if n:
                    entry.update(kills=rng.randrange(1, 18), deaths=rng.randrange(1, 12), assists=rng.randrange(3, 24),
                                 hero_id=HEROES[(n + i) % 8], gpm=rng.randrange(422, 661), last_hits=rng.randrange(50, 388),
                                 plus_xp=rng.randrange(1350, 39000))
                heroes = HEROES[n % 8:] + HEROES[:n % 8]
                entry["lineup"] = (heroes[:5], heroes[5:])
                records.append(entry)
            storage.add_matches(member.id, records)
            for row in records:
                storage.update_match_stratz(member.id, row["match_id"], row)
                storage.update_match_details(member.id, row["match_id"], row, (84 - i * 7) / 100)
            storage.touch_player(member.id, now, deep=True)

    def get_match(self, match_id):
        self.calls.append(match_id)
        return deepcopy(self.match) if match_id == MATCH else None

    def get_matches(self, account_id, *args, **kwargs):
        return {} if args and isinstance(args[0], (list, tuple, set)) else []

    def get_match_builds(self, match_id):
        return {}


class DemoBot(Bot):
    """Фиксируем методы и байты после настоящих фильтров, middleware, хендлеров и рендера."""
    def __init__(self, storage):
        super().__init__("909:offline")
        self.provider = Provider(storage)
        self.log = []
        self.outbox = []
        self.photos = []
        self.file_ids = {}
        self.dp = Dispatcher(od=self.provider, stratz=self.provider)
        self.dp["storage"] = storage
        self.dp.include_router(deepcopy(bot.router))
        self.next_id = 100
        self.on_request = None

    async def __call__(self, method, **kwargs):
        self.log.append(method)
        if self.on_request:
            await self.on_request(method)
        if isinstance(method, (DeleteMessage, DeleteMessages, AnswerCallbackQuery, SendChatAction, EditMessageReplyMarkup)):
            return True
        if not isinstance(method, (SendMessage, SendPhoto, EditMessageText, EditMessageMedia)):
            raise AssertionError(f"Непредусмотренный вызов: {type(method).__name__}")
        self.next_id += 1
        data = {"message_id": getattr(method, "message_id", self.next_id), "chat": CHAT, "date": self.provider.now,
                "from": BOT, "reply_markup": method.reply_markup}
        if isinstance(method, (SendPhoto, EditMessageMedia)):
            image = method.photo if isinstance(method, SendPhoto) else method.media.media
            caption = method.caption if isinstance(method, SendPhoto) else method.media.caption
            raw = self.file_ids[image] if isinstance(image, str) else image.data
            with Image.open(BytesIO(raw)) as im:
                w, h = im.size
                im.verify()
            fid = f"img-{self.next_id}"
            self.file_ids[fid] = raw
            data.update(caption=caption, photo=[{"file_id": fid, "file_unique_id": fid, "width": w, "height": h}])
            self.photos.append((raw, method))
        else:
            data["text"] = method.text
        result = Message.model_validate(data, context={"bot": self})
        self.outbox.append(result)
        return result

    async def feed(self, **kwargs):
        update = Update.model_validate({"update_id": len(self.log) + 1, **kwargs}, context={"bot": self})
        await self.dp.feed_update(self, update)

    async def command(self, text):
        await self.feed(message={"message_id": 7, "date": self.provider.now, "from": ME, "chat": CHAT, "text": text})

    async def press(self, data, source=None):
        source = source or self.outbox[-1]
        await self.feed(callback_query={"id": f"q{len(self.log)}", "chat_instance": "demo", "from": ME,
                                        "message": source, "data": data})


@asynccontextmanager
async def demo():
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        storage = Storage(str(Path(tmp) / "demo.sqlite"))
        session = DemoBot(storage)
        try:
            lookup = json.loads((ROOT / "item_icons/item_ids.json").read_text())
            for module, loader in [
                (hero_icons, Disk("hero_icons", hero_slug)),
                (item_icons, Disk("item_icons", lambda n: lookup.get(str(n)))),
                (avatars, Disk("hero_icons", lambda n: hero_slug(int(n.split("-")[-1])))),
            ]:
                stack.enter_context(patch.object(module, "shared", return_value=loader))
            def rank(name):
                path = ROOT / "rank_icons" / f"{name}.png"
                return path.read_bytes() if path.is_file() else None
            stack.enter_context(patch.object(cards, "rank_icon_source", rank))
            stack.enter_context(patch.dict(bot._file_ids, clear=True))
            yield session, storage
        finally:
            await session.session.close()


def thumbnail(photos, command: str, destination: Path, width=300):
    """Фото из исходящих SendPhoto. Окружение и подписи смоделированы, не скриншоты клиента."""
    shown = photos
    blocks = []
    for raw, method in shown:
        image = Image.open(BytesIO(raw)).convert("RGB")
        image = image.resize((width, round(image.height * width / image.width)), Image.Resampling.LANCZOS)
        caption = unescape(re.sub("<[^>]+>", "", method.caption or ""))
        lines = [re.sub(r"[^\u0020-\u10ff\u2000-\u2bff]+", "", line).strip() for line in caption.splitlines()]
        labels = []
        for line in lines:
            for word in line.split():
                if labels and labels[-1] and cards.text_width(f"{labels[-1]} {word}", 13) <= width - 20:
                    labels[-1] += " " + word
                else:
                    labels.append(word)
            labels.append("")
        labels = [line for line in labels if line]
        h = image.height + (len(labels) * 17 + 10 if labels else 0)
        block = Image.new("RGB", (width, h), "#20283A")
        block.paste(image)
        draw = ImageDraw.Draw(block)
        for idx, label in enumerate(labels):
            cards.draw_text(draw, (10, image.height + 13 + 17 * idx), label, 13, "#F3F6FF", anchor="lm", max_w=width - 17)
        blocks.append(block)
    canvas = Image.new("RGB", (width + 42, 94 + sum(im.height + 8 for im in blocks)), "#101824")
    draw = ImageDraw.Draw(canvas)
    def label(y, text, size=12, bold=False):
        cards.draw_text(draw, (13, y), text, size, "#ACC5E3", bold, "lm", width + 18, track=False)
    label(15, "МАКЕТ ЧАТА  ·  ТЕСТОВЫЕ ДАННЫЕ", 12, True)
    label(36, f"{command}  ·  фото {width} px", 14, True)
    label(55, "Одно фото с подписью")
    y = 71
    for block in blocks:
        canvas.paste(block, (12, y))
        y += block.height + 8
    label(y + 8, "Без кнопок и интерфейса клиента")
    canvas.save(destination)


async def main(out: Path, width=300):
    out.mkdir(exist_ok=True, parents=True)
    originals = out / "photos"
    originals.mkdir(exist_ok=True)
    async with demo() as (session, _):
        for kind, cmd in COMMANDS.items():
            n = len(session.photos)
            await session.command(cmd)
            photos = session.photos[n:]
            if len(photos) != 1:
                raise RuntimeError(f"{cmd}: ожидалось одно фото, пришли {[type(m).__name__ for m in session.log[-5:]]}")
            for i, (data, _) in enumerate(photos, start=1):
                extension = "jpg" if data.startswith(b"\xff\xd8\xff") else "png"
                (originals / f"{kind}-{i:02d}.{extension}").write_bytes(data)
            thumbnail(photos, cmd, out / f"chat-{kind}-{width}.png", width)
            print(cmd, f"→ {len(photos)} SendPhoto", [len(raw) for raw, _ in photos])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("destination", type=Path)
    p.add_argument("--width", type=int, default=300, choices=range(280, 1025))
    args = p.parse_args()
    asyncio.run(main(args.destination, args.width))
