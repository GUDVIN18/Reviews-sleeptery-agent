import csv
import logging
from datetime import timedelta
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.include.config import config
from app.include.logging_config import logger as log
from app.reviews_ai.resources.marketplace_api import OzonAPI, YandexAPI
from app.reviews_ai.resources.pipline import ReviewsAiAgent
from app.reviews_ai.resources.schemas.reviewsai import UploadReviewsAi
from app.reviews_ai.resources.storage import ZONE, Storage, now
from app.reviews_ai.router import CHAT, ReviewRouter, card


class Scheduler:
    def __init__(self, service):
        self.service = service
        self.storage = service.storage
        self.db = self.storage.db

    async def collect(self, platform, kind):
        name = platform + " " + kind
        source = self.storage.source(name)
        start = now()
        since = source["since"]
        history = (
            platform == "ЯМ"
            and kind == "вопрос"
            and not self.db.execute(
                "SELECT 1 FROM notices WHERE name='yam-questions-v113'"
            ).fetchone()
        )
        if history:
            since = min(since, start - timedelta(days=1120))
        try:
            async for item in self.service.apis[platform].collect(kind, since):
                self.storage.add(item)
        except Exception as exc:
            self.db.execute("UPDATE sources SET failures=failures+1 WHERE name=%s", (name,))
            await self.service.report(
                platform,
                exc,
                f"{name}: 3 ошибки сбора подряд." if source["failures"] == 2 else "",
            )
            return
        if history:
            self.db.execute(
                "INSERT INTO notices VALUES('yam-questions-v113') ON CONFLICT DO NOTHING"
            )
        # Перекрытие на случай задержки модерации.
        since = max(source["since"], start - timedelta(hours=24))
        self.db.execute(
            "UPDATE sources SET failures=0,since=%s WHERE name=%s",
            (since, name),
        )

    async def recover_december(self):
        # Только для известной группы и конкретных обращений. Не открывать ручные пропуски.
        if (
            CHAT != -5387337439
            or self.db.execute("SELECT 1 FROM notices WHERE name='dec-2026-v17'").fetchone()
        ):
            return
        api = self.service.apis["ЯМ"]
        result = await api.post(api.feedback, {"feedbackIds": [477447655, 477455598, 477560580]})
        reviews = result["result"]["feedbacks"]
        if len(reviews) != 3:
            raise ValueError("Не все отзывы получены")
        for review in reviews:
            uid = review["feedbackId"]
            if await api.has_answer(uid, True):
                continue
            item = await api.make_item(review, "отзыв")
            self.storage.add(item)
            if uid == 477455598:
                self.db.execute("""UPDATE items SET status='new',version=version+1,message_id=NULL,attempts=0
                    WHERE id=34 AND platform='ЯМ' AND external_id='477455598' AND kind='отзыв'
                    AND status='skipped' AND version=2 AND action IS NULL AND approved_by IS NULL""")
        row = self.storage.get(16)
        if (
            row
            and row["external_id"] == "01a2a1de-28c9-7eb9-9274-4d78b1e7ca78"
            and row["status"] == "draft"
        ):
            data = UploadReviewsAi.model_validate_json(row["payload"])
            data.chat_only = True
            if not self.storage.update(
                row, payload=data.model_dump_json(), flags="написать покупателю в чат"
            ):
                return
            updated = self.storage.get(16)
            text, keyboard = card(updated)
            await self.service.bot.edit_message_text(
                text, chat_id=CHAT, message_id=row["message_id"], reply_markup=keyboard
            )
        self.db.execute("INSERT INTO notices VALUES('dec-2026-v17') ON CONFLICT DO NOTHING")

    async def hourly(self):
        await self.service.reconcile()
        try:
            await self.recover_december()
        except Exception as exc:
            log.error("Повторный сбор за декабрь: {}", type(exc).__name__)
        for platform in self.service.apis:
            for kind in ("отзыв", "вопрос"):
                try:
                    await self.collect(platform, kind)
                except Exception as exc:
                    log.error("Сбор: {}", type(exc).__name__)
        rows = self.db.execute(
            "SELECT * FROM items WHERE status='new' OR (status='draft' AND message_id IS NULL) ORDER BY id"
        ).fetchall()
        for row in rows:
            try:
                if row["status"] == "new":
                    await self.service.generate(row)
                else:
                    await self.service.deliver(row)
            except Exception as exc:
                current = self.storage.get(row["id"])
                attempts = current["attempts"] + 1
                self.db.execute("UPDATE items SET attempts=%s WHERE id=%s", (attempts, row["id"]))
                name = "Qwen" if current["status"] == "new" else "Telegram"
                await self.service.report(
                    name,
                    exc,
                    f"{name} #{row['id']}: 3 ошибки подряд." if attempts == 3 else "",
                )
        await self.expiry()

    async def expiry(self):
        days = (config.OZON_EXPIRES - now().date()).days
        key = f"ozon-{config.OZON_EXPIRES}-{days}"
        if (
            days in (14, 3, 0)
            and not self.db.execute("SELECT 1 FROM notices WHERE name=%s", (key,)).fetchone()
        ):
            await self.service.send(
                f"Ключ Ozon истекает {config.OZON_EXPIRES}. Осталось дней: {days}."
            )
            self.db.execute("INSERT INTO notices VALUES(%s) ON CONFLICT DO NOTHING", (key,))

    async def daily(self):
        await self.service.reconcile()
        yesterday = now().date() - timedelta(days=1)
        stats = self.db.execute(
            """SELECT count(*) FILTER(WHERE date::timestamptz::date=%s) AS new,
            count(*) FILTER(WHERE status IN ('new','draft','error','approved')) AS waiting,
            count(*) FILTER(WHERE published_at::date=%s) AS published FROM items""",
            (yesterday, yesterday),
        ).fetchone()
        new, waiting, published = stats["new"], stats["waiting"], stats["published"]
        await self.service.send(
            f"За {yesterday} новых: {new}, опубликовано: {published}. Сейчас ждут: {waiting}."
        )

    async def weekly(self):
        end = now().date()
        start = end - timedelta(days=7)
        path = Path(f"data/edits-{start}.csv")
        rows = self.db.execute(
            """SELECT platform,external_id,draft,final,published_at FROM items
            WHERE status='published' AND draft!=final AND published_at>=%s AND published_at<%s""",
            (start, end),
        )
        with path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file, delimiter=";")
            writer.writerow(["Площадка", "ID", "Черновик", "Правка", "Дата"])
            writer.writerows(row.values() for row in rows)

    def start(self):
        scheduler = AsyncIOScheduler(
            timezone=ZONE,
            job_defaults={
                "coalesce": True,
                "max_instances": 1,
                "misfire_grace_time": 600,
            },
        )
        scheduler.add_job(self.hourly, "interval", hours=1, next_run_time=now())
        scheduler.add_job(self.daily, "cron", hour=10, minute=0)
        scheduler.add_job(self.weekly, "cron", day_of_week="mon", hour=9, minute=0)
        scheduler.start()
        return scheduler


async def run():
    logging.disable(logging.CRITICAL)
    async with (
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as session,
        Bot(config.TELEGRAM_TOKEN.get_secret_value()) as bot,
    ):
        service = ReviewRouter(
            bot,
            Storage(),
            await ReviewsAiAgent.create(),
            {"Ozon": OzonAPI(session), "ЯМ": YandexAPI(session)},
        )
        service.storage.db.execute("UPDATE items SET status='error' WHERE status='approved'")
        dispatcher = Dispatcher()
        dispatcher.include_router(service.router)
        await bot.get_me()
        scheduler = Scheduler(service).start()
        log.info("Шедулер запущен")
        try:
            await dispatcher.start_polling(bot, close_bot_session=False)
        finally:
            scheduler.shutdown(wait=False)
            service.storage.db.close()
