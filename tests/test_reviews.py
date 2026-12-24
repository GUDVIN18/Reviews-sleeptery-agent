import asyncio
from types import SimpleNamespace as Obj
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from app.reviews_ai.resources.graph_func.parcers import autocheck, normalize_brand
from app.reviews_ai.resources.graph_func.skill_manager import SkillsManager
from app.reviews_ai.resources.pipline import ReviewsAiAgent, ReviewsAiAgentResponse, UploadReviewsAi
from app.reviews_ai.resources.storage import Storage
from app.reviews_ai.router import CHAT, ReviewRouter, card
from app.tasks.sheduler import Scheduler


class ReviewTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Storage(temporary=True)
        self.addCleanup(self.db.db.close)
        self.item = UploadReviewsAi(
            platform="Ozon",
            kind="отзыв",
            external_id="1",
            product="ring",
            text="Давление",
            rating=5,
            date="2026-01-01",
        )
        self.db.add(self.item)
        self.db.update(self.db.get(1), status="draft", message_id=42, draft="Ответ")
        self.bot = AsyncMock()
        self.bot.get_chat_member.return_value = Obj(status="member")
        self.bot.send_message.return_value = Obj(message_id=43)
        self.api = AsyncMock()
        self.api.unanswered.return_value = True
        self.api.publish.return_value = "remote"
        self.service = ReviewRouter(self.bot, self.db, None, {"Ozon": self.api})
        self.q = Obj(
            data="publish:1:1",
            message=Obj(chat=Obj(id=CHAT), message_id=42),
            from_user=Obj(id=20, is_bot=False),
            answer=AsyncMock(),
        )

    async def test_publish_once(self):
        self.assertFalse(self.db.add(self.item))
        await asyncio.gather(self.service.callback(self.q), self.service.callback(self.q))
        self.api.publish.assert_awaited_once_with(self.item, "Ответ")
        self.assertEqual(self.db.get(1)["approved_by"], 20)
        self.assertEqual(self.db.get(1)["status"], "published")

    async def test_outsider(self):
        self.bot.get_chat_member.return_value = Obj(status="left")
        await self.service.callback(self.q)
        self.q.message.chat.id = 0
        self.bot.get_chat_member.return_value = Obj(status="member")
        await self.service.callback(self.q)
        self.api.publish.assert_not_awaited()

    async def test_edit_invalidates_old_card(self):
        await self.service.edit(
            Obj(
                chat=Obj(id=CHAT),
                sender_chat=None,
                from_user=self.q.from_user,
                text="Правка",
                reply_to_message=self.q.message,
            )
        )
        await self.service.callback(self.q)
        self.api.publish.assert_not_awaited()
        self.q.message.message_id = 43
        self.q.data = card(self.db.get(1))[1].inline_keyboard[0][0].callback_data
        await self.service.callback(self.q)
        self.api.publish.assert_awaited_once_with(self.item, "Правка")
        self.assertEqual(self.db.get(1)["draft"], "Ответ")

    async def test_closed(self):
        self.api.unanswered.return_value = False
        await self.service.callback(self.q)
        self.api.publish.assert_not_awaited()

    async def test_skip(self):
        self.q.data = "skip:1:1"
        await self.service.callback(self.q)
        self.q.data = "publish:1:1"
        await self.service.callback(self.q)
        self.api.publish.assert_not_awaited()

    async def test_timeout(self):
        self.api.publish.side_effect = TimeoutError()
        await self.service.callback(self.q)
        await self.service.callback(self.q)
        self.api.publish.assert_awaited_once()
        self.assertEqual(self.db.get(1)["status"], "error")

    async def test_retry(self):
        a = await ReviewsAiAgent.create()
        a.agent = AsyncMock()
        a.agent.ainvoke.return_value = {
            "structured_response": ReviewsAiAgentResponse(
                reply="Всё — отлично", flags=[], category="other", confidence=0.6
            ),
            "messages": [],
        }
        result = await a.run(self.item, "test")
        self.assertEqual(a.agent.ainvoke.await_count, 2)
        self.assertNotIn("давление", result.flags)
        self.assertIn("низкая уверенность", result.flags)
        self.assertTrue(result.errors)

    async def test_schedule(self):
        scheduler = Scheduler(self.service)
        scheduler.hourly = AsyncMock()
        timer = scheduler.start()
        self.assertEqual(len(timer.get_jobs()), 3)
        await asyncio.sleep(0.05)
        scheduler.hourly.assert_awaited_once()
        timer.shutdown()

    def test_rules(self):
        rules = SkillsManager().pack["autocheck"]
        self.assertFalse(autocheck(self.item, "Цена 9 900 ₽, не температуру тела", rules, []))
        self.assertTrue(autocheck(self.item, "Цена 19 900 ₽", rules, []))
        self.assertTrue(
            autocheck(self.item, "Спасибо! До встречи.", rules, ["Хорошо. До встречи."])
        )

    def test_brand(self):
        for name in ("Sleep.AI", "sleep-ai", "Sleep AI", "Sleep‑AI", "SleepAI"):
            self.assertEqual(normalize_brand(f"Советы от {name}."), "Советы от Sleep.AI.")
        self.assertEqual(normalize_brand("sleepring-2"), "sleepring-2")

    async def test_database(self):
        scheduler = Scheduler(self.service)
        self.assertTrue(
            self.db.db.execute(
                "SELECT relpersistence='t' AS ok FROM pg_class WHERE oid='items'::regclass"
            ).fetchone()["ok"]
        )
        self.assertEqual(self.db.recent(), ["Ответ"])
        self.assertEqual(self.db.source("Ozon")["failures"], 0)
        self.assertIsNotNone(self.db.source("Ozon")["since"].tzinfo)
        row = self.db.get(1)
        self.assertEqual(self.db.update(row, approved_by=9000000000), 1)
        self.assertEqual(self.db.update(row, status="skipped"), 0)
        await scheduler.daily()
        self.assertIn("ждут: 1", self.bot.send_message.await_args.args[1])

    async def test_edit_prompt(self):
        self.bot.id = 900
        self.q.data = "edit:1:0"
        self.q.message.message_id = 40
        await self.service.callback(self.q)
        prompt = self.bot.send_message.await_args
        self.assertTrue(prompt.kwargs["reply_markup"].force_reply)
        self.assertIn("Ответ", prompt.args[1])
        message = Obj(
            chat=self.q.message.chat,
            sender_chat=None,
            from_user=Obj(id=21, is_bot=False),
            text="Новый ответ",
            reply_to_message=Obj(message_id=50, from_user=Obj(id=900), text=prompt.args[1]),
        )
        await self.service.edit(message)
        self.assertIsNone(self.db.get(1)["final"])
        message.from_user = self.q.from_user
        await self.service.edit(message)
        self.assertEqual(self.db.get(1)["final"], "Новый ответ")
        message.text = "Поздняя правка"
        await self.service.edit(message)
        self.assertEqual(self.db.get(1)["final"], "Новый ответ")
        self.api.publish.assert_not_awaited()

    def test_skip_draft_has_no_publish_action(self):
        skipped = ReviewsAiAgentResponse(
            reply="", flags=["ПРОПУСК"], category="other", confidence=1
        )
        with self.assertRaises(ValueError):
            ReviewsAiAgentResponse(reply="", flags=[], category="other", confidence=1)
        self.db.update(self.db.get(1), draft=skipped.reply, flags="ПРОПУСК")
        buttons = card(self.db.get(1))[1].inline_keyboard
        self.assertFalse(
            any(b.callback_data.startswith("publish:") for row in buttons for b in row)
        )

    def test_brand_pack_three(self):
        manager = SkillsManager()
        rules = manager.pack["autocheck"]
        self.assertNotIn("«SleepAI», с точкой", manager.context(self.item))
        self.assertFalse(autocheck(self.item, "Советы SleepAI.", rules, []))
        self.assertTrue(autocheck(self.item, "Спасибо 你", rules, []))
        phrase = "Когда накопится статистика, загляните в приложение."
        self.assertFalse(autocheck(self.item, phrase, rules, []))
        self.assertTrue(autocheck(self.item, phrase, rules, [], [phrase, "а", "б", "в"]))
        self.assertFalse(autocheck(self.item, phrase, rules, [], [phrase, "а", "б", "в", "г", "д"]))
        self.assertTrue(autocheck(self.item, "Вес 2,9 г.", rules, ["2,9 грамма"]))

    async def test_blocked(self):
        row = self.db.get(1)
        self.db.update(row, draft="Спасибо 你")
        await self.service.publish(self.db.get(1), 20)
        self.item.chat_only = True
        self.db.update(self.db.get(1), draft="Спасибо", payload=self.item.model_dump_json())
        row = self.db.get(1)
        self.assertNotIn("publish:", str(card(row)[1]))
        await self.service.publish(row, 20)
        self.api.publish.assert_not_awaited()

    async def test_export(self):
        from app.reviews_ai.resources.reports import export_reviews

        await self.service.callback(self.q)
        self.bot.edit_message_text.assert_awaited_once()
        blob = export_reviews(self.db.db, 7)
        self.assertTrue(blob.startswith(b"\xef\xbb\xbf"))
        self.assertIn(";publish;Ответ;20;", blob.decode())

    def test_site(self):
        self.item.product = "Набор"
        rules = SkillsManager().pack["autocheck"]
        for word in ["на сайте", "на официальном сайте"]:
            self.assertFalse(autocheck(self.item, "Промокод действует " + word, rules, []))
        for word in ["", "на нашем сайте", "на нашем официальном сайте"]:
            self.assertTrue(autocheck(self.item, "Промокод действует " + word, rules, []))

    async def test_market_comments(self):
        from app.reviews_ai.resources.marketplace_api import YandexAPI

        api = YandexAPI(None)
        api.post = AsyncMock(return_value={"result": {"comments": []}})
        self.item.external_id = "477455598"
        self.assertTrue(await api.unanswered(self.item))
        api.post.return_value = {"result": {"comments": [{"author": {"type": "BUSINESS"}}]}}
        self.assertFalse(await api.unanswered(self.item))

    async def test_shortening(self):
        agent = await ReviewsAiAgent.create()
        agent.agent = AsyncMock()

        def result(text):
            return {
                "structured_response": ReviewsAiAgentResponse(
                    reply=text, flags=[], category="other", confidence=1
                ),
                "messages": [],
            }

        agent.agent.ainvoke.side_effect = [
            result("А" * 520),
            result("А" * 480),
            result("Спасибо за отзыв!"),
        ]
        answer = await agent.run(self.item, "length")
        self.assertEqual(agent.agent.ainvoke.await_count, 3)
        self.assertFalse(answer.errors)
        self.assertFalse(answer.flags)

    async def test_foreign_retry_once(self):
        agent = await ReviewsAiAgent.create()
        agent.agent = AsyncMock()
        agent.agent.ainvoke.return_value = {
            "structured_response": ReviewsAiAgentResponse(
                reply="Спасибо 你", flags=[], category="other", confidence=1
            ),
            "messages": [],
        }
        answer = await agent.run(self.item, "foreign")
        self.assertEqual(agent.agent.ainvoke.await_count, 2)
        self.assertIn("чужие символы", answer.errors)
