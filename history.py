import asyncio
import csv
import sys
from pathlib import Path

from app.reviews_ai.resources.pipline import ReviewsAiAgent, UploadReviewsAi


async def main():
    agent = await ReviewsAiAgent.create()
    source = Path("data/input.csv")
    target = Path("data/history.csv")
    with source.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    completed = {}
    if target.exists():
        with target.open(encoding="utf-8-sig", newline="") as f:
            completed = {row[0]: row for row in list(csv.reader(f, delimiter=";"))[1:] if row[3]}
    recent = []

    async def generate(row):
        uid = row["uuid"]
        if uid in completed:
            return completed[uid]
        data = UploadReviewsAi(
            platform="Ozon",
            kind="отзыв",
            external_id=uid,
            rating=row["оценка"],
            product=row["товар"],
            media=row["фото_видео"] != "0",
            text=row["текст_отзыва"],
            date=row["дата"],
        )
        try:
            a = await agent.run(data, uid, recent)
            recent.append(a.reply)
            answer = [
                a.reply,
                ", ".join(a.flags),
                ", ".join(a.errors),
                "🔴" if a.flags or a.errors else "🟢",
            ]
        except Exception as e:
            answer = ["", "", type(e).__name__, ""]
        return [
            uid,
            data.text,
            row["наш_опубликованный_ответ"],
            *answer,
            row["ожидаемая_маршрутизация"],
            data.rating,
            data.product,
        ]

    result = []
    for i in range(0, len(rows), 8):
        result.extend(await asyncio.gather(*(generate(r) for r in rows[i : i + 8])))
        temp = target.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(
                [
                    "uuid",
                    "отзыв",
                    "наш ответ",
                    "ответ агента",
                    "флаги",
                    "ошибки автопроверки",
                    "маршрут",
                    "ожидание",
                    "оценка",
                    "товар",
                ]
            )
            w.writerows(result)
        temp.replace(target)
    if any(not r[3] for r in result):
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
