"""Меню бота на тестовых данных: python scripts/menu_preview.py [папка].

Экраны получаем из настоящих aiogram-хендлеров. Локальный рендер схемы
кнопок (не клиент Telegram), без сети, данных пользователя и токенов.
"""
import asyncio
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mmrbot import bot, cards  # noqa: E402


class Screen:
    chat = NS(id=42, type="supergroup")
    message_id = 55
    from_user = NS(id=77, is_bot=False)
    photo = None

    async def answer(self, text, reply_markup=None, **kw):
        self.text = re.sub(r"</?(?:b|code)>", "", text)
        self.keyboard = reply_markup.inline_keyboard
        return self

    edit_text = answer

    async def press(self, data, db):
        async def ack(*args, **kw):
            pass
        q = NS(data=data, message=self, from_user=self.from_user, answer=ack, bot=None)
        await bot.on_callback(q, db, None)

    def view(self, title):
        return title, self.text, [[btn.text for btn in row] for row in self.keyboard]


async def build():
    from mmrbot.storage import Storage

    out = []
    with tempfile.TemporaryDirectory() as folder:
        db = Storage(str(Path(folder) / "demo.db"))
        db.get_or_create_chat(42)
        db.add_player(42, 14, "Mirage", 5280, 0, 0)
        screen = Screen()
        await bot.cmd_menu(screen)
        out.append(screen.view("/menu"))
        await screen.press("m:c:party", db)
        out.append(screen.view("Пати"))
        await screen.press("m:setmmr", db)
        await screen.press("pp:setmmr:14", db)
        for digit in "5300":
            key = next(b for row in screen.keyboard for b in row if b.text == digit)
            await screen.press(key.callback_data, db)
        out.append(screen.view("Ввод MMR"))
        await bot.cmd_inline(screen)
        out.append(screen.view("/inline"))
    return out


def render(views):
    width, height = 1280, 1230
    sheet = cards.Canvas(height=height, width=width, accent=None)
    img, draw = sheet.img, sheet.draw
    bg, fg, muted, hi = "#0B1120", "#F1F6FF", "#A6B8D2", "#63D4F5"
    img.paste(bg, (0, 0, width, height))
    text = cards.draw_text
    text(draw, (44, 58), "Dota 2 · Кнопки бота", 46, fg, True, "lm")
    text(draw, (44, 110), "Локальное превью по ответам бота  /  тестовые данные  /  не клиент Telegram",
         23, muted, False, "lm")
    for i, (title, body, rows) in enumerate(views):
        x, y = 42 + (i % 2) * 610, 156 + (i // 2) * 528
        cards.panel(img, (x, y, x + 586, y + 505), "#141F33", radius=24, outline="#2C405F")
        text(draw, (x + 22, y + 36), title, 26, hi, True, "lm")
        y += 72
        x += 20
        lines = []
        for part in body.splitlines():
            line = ""
            for word in part.split():
                if line and cards.text_width(line + " " + word, 23) > 495:
                    lines.append(line)
                    line = ""
                line = (line + " " + word).strip()
            lines.append(line)
        h = 30 * len(lines) + 26
        cards.panel(img, (x, y, x + 546, y + h), "#263C55", radius=14)
        for k, line in enumerate(lines):
            tint = "#F5C56A" if line.isdecimal() else fg
            text(draw, (x + 20, y + 28 + k * 30), line, 23, tint, line.isdecimal(), "lm")
        y += h + 6
        for row in rows:
            step = 552 / len(row)
            for j, label in enumerate(row):
                left, right = x + step * j, x + step * (j + 1) - 6
                cards.panel(img, (left, y, right, y + 53), "#233450", radius=10)
                text(draw, ((left + right) / 2, y + 26), label, 22, fg, True, "mm", max_w=step - 28, shrink=18)
            y += 59
    return sheet.png()


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "samples")
    root.mkdir(parents=True, exist_ok=True)
    out = root / "menu-preview.png"
    out.write_bytes(render(asyncio.run(build())))
    print(out)


if __name__ == "__main__":
    main()

