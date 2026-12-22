"""Однократный перенос остановленного агента в пустую базу PostgreSQL."""

import argparse
import sqlite3
from contextlib import closing
from datetime import datetime

from psycopg import sql

from app.reviews_ai.resources.storage import Storage


def migrate(*, dry_run: bool):
    with (
        closing(sqlite3.connect("file:data/reviews.db?mode=ro", uri=True)) as source,
        Storage(temporary=dry_run).db as db,
    ):
        source.row_factory = sqlite3.Row
        source.execute("BEGIN")
        if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Ошибка целостности SQLite")
        with db.transaction():
            db.execute("LOCK TABLE items, sources, notices IN ACCESS EXCLUSIVE MODE")
            for table, key in [("items", "id"), ("sources", "name"), ("notices", "name")]:
                target = sql.Identifier(table)
                if db.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(target)).fetchone():
                    raise RuntimeError("Целевая база уже содержит данные")
                rows = [dict(row) for row in source.execute(f"SELECT * FROM {table}")]
                for row in rows:
                    for field in ("since", "created", "published_at"):
                        if row.get(field):
                            row[field] = datetime.fromisoformat(row[field])
                    db.execute(
                        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                            target,
                            sql.SQL(",").join(map(sql.Identifier, row)),
                            sql.SQL(",").join(sql.Placeholder() for _ in row),
                        ),
                        tuple(row.values()),
                    )
                copied = db.execute(sql.SQL("SELECT * FROM {}").format(target)).fetchall()
                if {r[key]: r for r in rows} != {r[key]: r for r in copied}:
                    raise RuntimeError(f"Данные {table} не совпадают")
                print(table, len(copied), "OK")
            db.execute("""SELECT setval(pg_get_serial_sequence('items','id'),
                coalesce(max(id),0)+1,false) FROM items""")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    migrate(dry_run=not parser.parse_args().apply)
