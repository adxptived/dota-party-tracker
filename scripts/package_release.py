"""Чистый воспроизводимый архив релиза. Не добавляет БД, конфиги, бэкапы и рабочие файлы."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import stat
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parent.parent
NAME = "dota-party-bot"
ROOT_FILES = {
    ".dockerignore", ".env.example", ".gitattributes", ".gitignore", "Dockerfile", "README.md",
    "docker-entrypoint.sh", "docker-compose.yml", "pyproject.toml", "requirements-dev.txt",
    "requirements.txt", "conftest.py", "AUDIT-RU.md", ".github/workflows/ci.yml",
    "docs/design.md", "docs/improvement-plan.md", "scripts/render_samples.py", "scripts/bench.py",
    "scripts/menu_preview.py", "scripts/chat_preview.py", "scripts/package_release.py", "scripts/smoke_run.py",
}
INCLUDE = (
    "mmrbot/*.py", "mmrbot/assets/*.png", "mmrbot/assets/fonts/*.otf", "mmrbot/assets/fonts/*.txt",
    "tests/*.py", "hero_icons/*.png", "rank_icons/*.png", "item_icons/*.png",
    "item_icons/item_ids.json", "item_icons/talents.json",
)
TOKEN = re.compile(rb"\b\d{7,12}:[A-Za-z0-9_-]{30,45}\b")
PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")


def manifest(root: Path) -> list[Path]:
    files = {root / path for path in ROOT_FILES}
    for pattern in INCLUDE:
        files.update(root.glob(pattern))
    for path in files:
        if (not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve())
                or any(part.startswith(".") for part in path.relative_to(root).parts)
                and path.relative_to(root).as_posix() not in ROOT_FILES):
            raise ValueError(f"Проверьте путь: {path.relative_to(root)}")
    return sorted(files)


def check(path: str, data: bytes) -> None:
    if path == ".env.example":
        for line in data.decode().splitlines():
            if line.strip() and not line.startswith("#") and line.strip() != "BOT_TOKEN=":
                raise ValueError("В шаблоне .env.example заполнены значения.")
    if path == "docker-entrypoint.sh" and b"\r\n" in data:
        raise ValueError("У docker-entrypoint.sh должны быть окончания строк LF.")
    if path.endswith((".png", ".otf")):
        return
    for candidate in TOKEN.findall(data):
        # Невалидный пример специально нужен для проверки функции маскирования секретов.
        if path != "tests/test_errors.py" or not any(
            marker in candidate.lower() for marker in (b"fake", b"example", b"test", b"dummy", b"secret")
        ):
            raise ValueError(f"Проверьте возможный токен в {path}")
    if PRIVATE_KEY.search(data):
        raise ValueError(f"Проверьте возможный ключ в {path}")


def build(root: Path, out: Path) -> None:
    paths = manifest(root)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix != ".zip" or out.resolve() in {p.resolve() for p in paths}:
        raise ValueError("Нужен путь к архиву .zip")
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        target = Path(tmp) / "release.zip"
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in paths:
                rel = path.relative_to(root).as_posix()
                data = path.read_bytes()
                check(rel, data)
                entry = zipfile.ZipInfo(f"{NAME}/{rel}", date_time=(2026, 1, 1, 0, 0, 0))
                entry.create_system = 3
                mode = 0o755 if rel == "docker-entrypoint.sh" else 0o644
                entry.external_attr = (stat.S_IFREG | mode) << 16
                zf.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        with zipfile.ZipFile(target) as zf:
            bad = zf.testzip()
            if bad:
                raise ValueError(f"Ошибка проверки CRC: {bad}")
        target.replace(out)
    print(f"{out.name}: {len(paths)} файлов, {out.stat().st_size} байт")
    print("SHA256:", hashlib.sha256(out.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, nargs="?", default=ROOT / "dist" / f"{NAME}.zip")
    build(ROOT, parser.parse_args().destination)
