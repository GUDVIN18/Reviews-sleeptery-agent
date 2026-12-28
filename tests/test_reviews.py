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
        api.post = AsyncMock(
            return_value={"result": {"feedbacks": [{"feedbackId": 477455598, "commentCount": 0}]}}
        )
        self.item.external_id = "477455598"
        self.assertTrue(await api.unanswered(self.item))
        api.post.return_value = {
            "result": {"feedbacks": [{"feedbackId": 477455598, "statistics": {"commentsCount": 1}}]}
        }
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

    async def test_empty_media(self):
        data = self.item.model_copy(update={"text": "  \n", "media": True, "external_id": "2"})
        self.db.add(data)
        self.assertEqual(self.db.get(2)["status"], "skipped")
        agent = await ReviewsAiAgent.create()
        agent.agent = AsyncMock()
        self.assertEqual((await agent.run(data, "empty")).flags, ["ПРОПУСК"])
        agent.agent.ainvoke.assert_not_awaited()
        await self.service.deliver(self.db.get(2))
        self.bot.send_message.assert_not_awaited()

    async def test_external_reply(self):
        self.api.unanswered.return_value = False
        await self.service.deliver(self.db.get(1))
        self.assertEqual(self.db.get(1)["status"], "closed")
        self.bot.send_message.assert_not_awaited()
        self.bot.edit_message_text.assert_awaited_once()
        self.assertIn("отвечено вручную", self.bot.edit_message_text.await_args.args[0])

    async def test_owner(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        self.db.update(
            self.db.get(1),
            question_for_owner="Какова ширина?",
            draft="Ширина [мм]",
            flags="НЕТ_ФАКТА",
        )
        current = self.db.get(1)
        body, buttons = card(current)
        self.assertIn("❓ Вопрос к Александру: Какова ширина?", body)
        self.assertNotIn("publish:", str(buttons))
        await self.service.publish(current, 20)
        self.service.agent = AsyncMock()
        self.service.agent.run.return_value = Obj(
            reply="Ширина 7 мм.", flags=[], errors=[], question_for_owner=None
        )
        msg = Obj(
            chat=self.q.message.chat,
            sender_chat=None,
            from_user=self.q.from_user,
            text="7 мм",
            reply_to_message=self.q.message,
        )
        with (
            TemporaryDirectory() as t,
            patch("app.reviews_ai.router.FACTS_PATH", Path(t) / "learned_facts.md") as path,
        ):
            await self.service.edit(msg)
            self.assertIn("7 мм", path.read_text())
            self.assertIn("7 мм", self.service.agent.run.await_args.kwargs["owner_context"])
            self.assertIsNone(self.db.get(1)["final"])
            self.assertEqual(self.db.get(1)["draft"], "Ширина 7 мм.")
            await self.service.edit(msg)
            self.assertEqual(path.read_text().count("Какова ширина?"), 1)
            self.api.publish.assert_not_awaited()

    async def test_history_order(self):
        for i in range(2, 9):
            self.db.add(
                self.item.model_copy(update={"external_id": str(i), "rating": 2 if i == 7 else 5})
            )
            self.db.update(self.db.get(i), status="draft", draft=str(i))
        self.assertEqual(self.db.recent_positive(8), list("23456"))
        self.assertEqual(self.db.recent_positive(1), list("34568"))

    async def test_repeat(self):
        a = await ReviewsAiAgent.create()
        a.agent = AsyncMock()
        a.agent.ainvoke.return_value = {
            "structured_response": ReviewsAiAgentResponse(
                reply="Добрый день. Приятных снов! 😊", flags=[], category="good", confidence=1
            ),
            "messages": [],
        }
        reply = await a.run(self.item, "test", recent=["Спасибо! Приятных снов."])
        self.assertEqual(a.agent.ainvoke.await_count, 2)
        self.assertIn("повтор концовки", reply.errors)
        self.db.update(self.db.get(1), draft=reply.reply, errors=", ".join(reply.errors))
        row = self.db.get(1)
        self.assertNotIn("publish:", str(card(row)[1]))
        await self.service.publish(row, 20)
        self.api.publish.assert_not_awaited()
        for phrase in ("учитывают выступ датчиков", "в своей стихии", "сядет как родное"):
            self.assertTrue(autocheck(self.item, phrase, [], [], [phrase, "а", "б", "в", "г"]))

    async def test_defect(self):
        from app.reviews_ai.resources.graph_func.parcers import clean_reply

        answer = ReviewsAiAgentResponse(
            reply="Здравствуйте! 😢 Поможем.", flags=["БРАК"], category="other", confidence=1
        )
        self.assertNotIn("😢", clean_reply(self.item, answer))

    def test_brand_113(self):
        rules = SkillsManager().pack["autocheck"]
        for text, expected in [
            ("В море можно плавать.", True),
            ("В соленой воде кольцо снимаем.", False),
            ("В море можно. В душе снимите.", True),
            ("Советы Sleep.AI входят в подписку.", True),
            ("Советы Sleep.AI бесплатны и доступны без подписки.", False),
            ("На iPhone ролики недоступны.", True),
            ("Ролики работают на iPhone.", True),
            ("На iPhone ролики не работают.", False),
        ]:
            self.assertEqual(bool(autocheck(self.item, text, rules, [])), expected, text)

    async def test_cancelled_before_llm(self):
        from app.reviews_ai.resources.exceptions import MarketplaceError
        from app.reviews_ai.resources.marketplace_api import OzonAPI

        api = OzonAPI(None)
        api.post = AsyncMock(side_effect=[MarketplaceError(404), {"order_status": "CANCELLED"}])
        self.service.apis["Ozon"] = api
        self.service.agent = AsyncMock()
        await self.service.generate(self.db.get(1))
        self.service.agent.run.assert_not_awaited()
        self.assertEqual(self.db.get(1)["close_reason"], "скрыт")
        self.assertEqual(self.db.get(1)["status"], "closed")

    async def test_visibility_and_chat(self):
        from app.reviews_ai.resources.marketplace_api import OzonAPI

        api = OzonAPI(None)
        api.post = AsyncMock(
            return_value={"visibility": "HIDDEN", "cancelReason": "ORDER_CANCELLED"}
        )
        self.assertFalse(await api.unanswered(self.item))
        api.post.return_value = {"publish_delayed_info": {"days": 3}, "is_commentable": False}
        self.service.apis["Ozon"] = api
        await self.service.publish(self.db.get(1), 20)
        row = self.db.get(1)
        self.assertTrue(UploadReviewsAi.model_validate_json(row["payload"]).chat_only)
        self.assertEqual(row["status"], "new")
        self.assertNotIn("publish:", str(card(row)[1]))

    async def test_pending_answer(self):
        from app.reviews_ai.resources.marketplace_api import OzonAPI

        api = OzonAPI(None)
        self.item.kind = "вопрос"
        api.post = AsyncMock(
            side_effect=[
                {"status": "VIEWED", "answers_count": 0},
                {"answers": [], "on_moderation": True},
            ]
        )
        self.assertFalse(await api.unanswered(self.item))
        self.assertEqual(api.post.await_args.args[0], "/api/v1/answer-list")

    async def test_old_questions(self):
        from datetime import timedelta

        from app.reviews_ai.resources.marketplace_api import YandexAPI
        from app.reviews_ai.resources.storage import now

        api = YandexAPI(None)
        date = now() - timedelta(days=33)
        question = {
            "questionIdentifiers": {"id": 12, "offerId": "sku"},
            "createdAt": date.isoformat(),
            "text": "Есть размер?",
        }
        api.post = AsyncMock(
            side_effect=[
                {"result": {"questions": []}},
                {"result": {"questions": [question]}},
                {"result": {"answers": []}},
            ]
        )
        api.product = AsyncMock(return_value="Кольцо")
        data = [i async for i in api.collect("вопрос", date)]
        self.assertEqual(data[0].external_id, "12")
