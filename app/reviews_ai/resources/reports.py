import csv
import io
from datetime import timedelta

from .storage import now


def export_reviews(db, days):
    since = now().date() - timedelta(days=days - 1)
    rows = db.execute(
        """SELECT * FROM items WHERE date::timestamptz::date >= %s
        OR acted_at::date >= %s OR published_at::date >= %s ORDER BY id""",
        (since, since, since),
    )
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(
        [
            "дата",
            "площадка",
            "uuid",
            "оценка",
            "товар",
            "текст отзыва",
            "черновик",
            "флаги",
            "ошибки автопроверки",
            "маршрут",
            "действие",
            "опубликованный текст",
            "кто нажал",
            "время",
        ]
    )
    for r in rows:
        published = r["status"] == "published"
        action = r["action"]
        if published:
            action = "edit" if r["draft"] != r["final"] else "publish"
        elif r["status"] == "skipped" and not action:
            action = "skip"
        values = [
            r["date"],
            r["platform"],
            r["external_id"],
            r["rating"],
            r["product"],
            r["text"],
            r["draft"],
            r["flags"],
            r["errors"],
            "🔴" if r["flags"] or r["errors"] else "🟢",
            action,
            r["final"] if published else "",
            r["actor"] or r["approved_by"],
            r["published_at"] or r["acted_at"],
        ]
        writer.writerow(
            [
                "'" + x if isinstance(x, str) and x.lstrip().startswith(("=", "+", "-", "@")) else x
                for x in values
            ]
        )
    return buf.getvalue().encode("utf-8-sig")
