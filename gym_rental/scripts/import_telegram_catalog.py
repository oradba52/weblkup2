"""Одноразовый импорт каталога Telegram-бота в GymRental.

Безопасный запуск внутри контейнера:
  python -m scripts.import_telegram_catalog --source-dir /mnt/telegram-source
  python -m scripts.import_telegram_catalog --source-dir /mnt/telegram-source --execute

По умолчанию выполняется только проверка. Клиентские таблицы не читаются.
"""

import argparse
import hashlib
import math
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path, PurePosixPath

from sqlalchemy import inspect

from app.config import settings
from app.database import SessionLocal, engine
from app.models.catalog import Catalog

EXPECTED_ITEMS = 118
IMAGE_SIGNATURES = {
    ".jpg": lambda data: data.startswith(b"\xff\xd8\xff"),
    ".jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
    ".png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
    ".webp": lambda data: len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP",
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_timestamp(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def read_source(source_db: Path, source_dir: Path):
    if not source_db.is_file():
        raise ValueError(f"Не найдена БД источника: {source_db}")
    connection = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(catalog)")}
        required = {"id", "name", "size", "price", "path", "size4request"}
        if not required.issubset(columns):
            raise ValueError(f"В catalog отсутствуют столбцы: {sorted(required - columns)}")
        rows = connection.execute(
            "SELECT id, name, size, price, path, size4request, created_at, updated_at FROM catalog ORDER BY id"
        ).fetchall()
    finally:
        connection.close()

    if len(rows) != EXPECTED_ITEMS:
        raise ValueError(f"Ожидалось {EXPECTED_ITEMS} товаров, найдено {len(rows)}")
    ids = [row["id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("В источнике обнаружены повторяющиеся ID")

    prepared = []
    total_bytes = 0
    for row in rows:
        if not row["name"] or len(row["name"]) > 200:
            raise ValueError(f"Некорректное название товара id={row['id']}")
        size = int(row["size"])
        price = float(row["price"])
        if not 1 <= size <= 200 or not math.isfinite(price) or price <= 0:
            raise ValueError(f"Некорректный размер/цена товара id={row['id']}")
        relative = PurePosixPath(str(row["path"]))
        if relative.is_absolute() or ".." in relative.parts or len(relative.parts) < 2:
            raise ValueError(f"Небезопасный путь фотографии id={row['id']}: {row['path']}")
        source_image = source_dir.joinpath(*relative.parts)
        if not source_image.is_file():
            raise ValueError(f"Не найдена фотография id={row['id']}: {source_image}")
        extension = source_image.suffix.lower()
        signature_check = IMAGE_SIGNATURES.get(extension)
        if signature_check is None:
            raise ValueError(f"Неподдерживаемое расширение фотографии: {source_image}")
        with source_image.open("rb") as stream:
            header = stream.read(32)
        if not signature_check(header):
            raise ValueError(f"Сигнатура изображения не соответствует расширению: {source_image}")
        destination_relative = Path("legacy").joinpath(*relative.parts)
        total_bytes += source_image.stat().st_size
        prepared.append({
            "id": int(row["id"]), "name": str(row["name"]), "size": size, "price": price,
            "type": "rent", "is_sold": False, "has_rhinestones": int(row["size4request"] or 0) != 555,
            "source_image": source_image, "path": destination_relative.as_posix(),
            "created_at": parse_timestamp(row["created_at"]),
            "updated_at": parse_timestamp(row["updated_at"]),
            "sha256": sha256(source_image),
        })
    return prepared, total_bytes


def main() -> int:
    parser = argparse.ArgumentParser(description="Импорт каталога Telegram в GymRental")
    parser.add_argument("--source-dir", type=Path, default=Path("/mnt/telegram-source"))
    parser.add_argument("--source-db", type=Path, default=None)
    parser.add_argument("--execute", action="store_true", help="Выполнить импорт; без флага только dry-run")
    args = parser.parse_args()
    source_dir = args.source_dir.resolve()
    source_db = (args.source_db or source_dir / "luckycap.db").resolve()
    records, total_bytes = read_source(source_db, source_dir)

    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("catalog")}
    if "has_rhinestones" not in columns:
        raise RuntimeError("В БД GymRental нет has_rhinestones. Сначала примените миграции Alembic.")

    session = SessionLocal()
    try:
        existing_count = session.query(Catalog).count()
        if existing_count != 0:
            raise RuntimeError(f"Импорт отменён: каталог GymRental не пуст (записей: {existing_count})")
        conflicts = session.query(Catalog.id).filter(Catalog.id.in_([r["id"] for r in records])).all()
        if conflicts:
            raise RuntimeError(f"Конфликт ID в GymRental: {conflicts[:10]}")
    finally:
        session.close()

    upload_root = Path(settings.upload_dir).resolve()
    target_paths = [upload_root / record["path"] for record in records]
    for path in target_paths:
        if not path.resolve().is_relative_to(upload_root):
            raise RuntimeError(f"Путь назначения выходит за пределы app/uploads: {path}")
        if path.exists():
            raise RuntimeError(f"Файл назначения уже существует: {path}")

    print(f"Источник: {source_db}")
    print(f"Товаров: {len(records)}; со стразами: {sum(r['has_rhinestones'] for r in records)}; без страз: {sum(not r['has_rhinestones'] for r in records)}")
    print(f"Размеры: {min(r['size'] for r in records)}–{max(r['size'] for r in records)}")
    print(f"Фотографий: {len(records)}; объём: {total_bytes / 1024 / 1024:.2f} MiB")
    print("Каталог GymRental пуст; конфликтов ID нет.")
    if not args.execute:
        print("DRY-RUN: проверка пройдена. Для импорта добавьте --execute.")
        return 0

    db_path = Path(engine.url.database).resolve()
    if not db_path.is_file():
        raise RuntimeError(f"Файл базы GymRental не найден: {db_path}")
    backup_path = db_path.with_name(f"{db_path.name}.pre_telegram_import_{datetime.now():%Y%m%d_%H%M%S}.bak")
    source_connection = sqlite3.connect(str(db_path))
    backup_connection = sqlite3.connect(str(backup_path))
    try:
        source_connection.backup(backup_connection)
    finally:
        backup_connection.close()
        source_connection.close()
    print(f"Резервная копия БД: {backup_path}")

    copied = []
    db = SessionLocal()
    try:
        for record in records:
            destination = upload_root / record["path"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(record["source_image"], destination)
            copied.append(destination)
            if sha256(destination) != record["sha256"]:
                raise RuntimeError(f"SHA-256 не совпадает после копирования: {destination}")

        for record in records:
            db.add(Catalog(
                id=record["id"], name=record["name"], size=record["size"], price=record["price"],
                type=record["type"], is_sold=record["is_sold"],
                has_rhinestones=record["has_rhinestones"], path=record["path"],
                created_at=record["created_at"], updated_at=record["updated_at"],
            ))
        db.flush()
        imported = db.query(Catalog).count()
        if imported != EXPECTED_ITEMS:
            raise RuntimeError(f"Контроль количества до commit: {imported}")
        db.commit()
        print(f"Импорт завершён: {imported} товаров.")
        print(f"Фотографии скопированы и проверены по SHA-256: {len(copied)}.")
        return 0
    except Exception:
        db.rollback()
        for path in reversed(copied):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    finally:
        db.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        raise SystemExit(1)
