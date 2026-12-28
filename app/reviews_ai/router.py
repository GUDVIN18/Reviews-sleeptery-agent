import asyncio
import re
from html import escape
from pathlib import Path
from uuid import uuid4

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
)

from app.include.config import config
from app.include.logging_config import logger as log

from .resources.graph_func.parcers import (
    has_foreign,
    no_text,
    normalize_brand,
    repeated,
    unsupported,
)
from .resources.marketplace_api import delayed
from .resources.reports import export_reviews
from .resources.schemas.reviewsai import UploadReviewsAi
from .resources.storage import now

CHAT = config.TELEGRAM_CHAT_ID
FACTS_PATH = Path(__file__).parent / "context" / "learned_facts.md"


def blocked(row, reply):
    return (
        not reply
        or row["question_for_owner"]
        or unsupported(reply)
        or has_foreign(reply)
        or (not row["final"] and "повтор" in row["errors"])
    )


def card(row):
    item = UploadReviewsAi.model_validate_json(row["payload"])
    flags = ", ".join(filter(None, [row["flags"], row["errors"]])) or "нет"
    title = "🔴 Проверить: " + flags[:220] if flags != "нет" else "🟢"
    stars = "⭐" * (item.rating or 0)
    media = " 📷 есть фото/видео" if item.media else ""
    reply = row["final"] or row["draft"]
    if item.chat_only:
        title = "🔴 написать покупателю в чат"
    elif has_foreign(reply):
        title = "🔴 Публикация заблокирована. Исправьте иероглифы"
    label = (
        "Текст для чата" if item.chat_only else "Финальный текст" if row["final"] else "Черновик"
    )
    text = f"{title}\n{item.platform} · {stars} {item.kind} #{row['id']} · {item.date[:10]}\n{item.product[:220]}\n«{(item.text[:850] + '…' if len(item.text) > 850 else item.text)}»{media}\n—\n{label}:\n«{reply}»\nФлаги: {flags[:250]}"

    if row["question_for_owner"]:
        text += f"\n❓ Вопрос к Александру: {row['question_for_owner']}"

    def button(action, label):
        return InlineKeyboardButton(
            text=label, callback_data=f"{action}:{row['id']}:{row['version']}"
        )

    buttons = [[button("publish", "✅ Опубликовать"), button("skip", "⏭ Пропустить")]]
    if item.chat_only or blocked(row, reply):
        buttons = [[button("skip", "⏭ Пропустить")]]
    if not row["final"] and not item.chat_only:
        buttons.append([button("edit", "✏️ Править"), button("again", "🔄 Другой вариант")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


class ReviewRouter:
    def __init__(self, bot, storage, agent, apis):
        self.bot = bot
        self.storage = storage
        self.agent = agent
        self.apis = apis
        self.router = Router()
        self.router.callback_query.register(
            self.callback, F.data.regexp(r"^(publish|skip|again|edit):\d+:\d+$")
        )
        self.router.message.register(self.export, F.chat.id == CHAT, Command("export"))
        self.router.message.register(self.waiting, F.chat.id == CHAT, Command("waiting", "pending"))
        self.router.message.register(
            self.waiting,
            F.chat.id == CHAT,
            F.text.regexp(r"(?i)^покажи,?\s+как(?:ой|ие)\s+жд[её]т?у?т?[?.! ]*$"),
        )
        self.router.message.register(self.edit, F.chat.id == CHAT, F.reply_to_message, F.text)
        self.busy = set()
        self.lock = asyncio.Lock()

    async def send(self, text, **kwargs):
        return await self.bot.send_message(
            CHAT,
            text,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            **kwargs,
        )

    async def allowed(self, chat, user):
        if chat != CHAT or not user or user.is_bot:
            return False
        member = await self.bot.get_chat_member(chat, user.id)
        return member.status in {"creator", "administrator", "member"} or bool(
            getattr(member, "is_member", False)
        )

    async def still_open(self, row, *, generating=False):
        data = UploadReviewsAi.model_validate_json(row["payload"])
        if no_text(data):
            self.storage.update(row, status="skipped", flags="ПРОПУСК")
            return False
        previous = data.chat_only
        if not await self.apis[data.platform].unanswered(data):
            reason = data.close_reason or "отвечено вручную"
            if self.storage.update(row, status="closed", close_reason=reason) and row["message_id"]:
                try:
                    await self.bot.edit_message_text(
                        f"#{row['id']} · {reason}",
                        chat_id=CHAT,
                        message_id=row["message_id"],
                        reply_markup=None,
                    )
                except Exception:
                    await self.send(f"#{row['id']} · {reason}")
            return False
        if data.chat_only and not previous:
            if not generating and row["status"] == "draft":
                if self.storage.update(
                    row, status="new", payload=data.model_dump_json(), message_id=None, final=None
                ):
                    if row["message_id"]:
                        await self.bot.edit_message_text(
                            f"#{row['id']} 🔴 написать покупателю в чат. Готовлю текст.",
                            chat_id=CHAT,
                            message_id=row["message_id"],
                            reply_markup=None,
                        )
                return False
            self.storage.db.execute(
                "UPDATE items SET payload=%s WHERE id=%s AND version=%s",
                (data.model_dump_json(), row["id"], row["version"]),
            )
        return True

    async def reconcile(self):
        rows = self.storage.db.execute(
            "SELECT * FROM items WHERE status IN ('new','draft','error') ORDER BY id"
        ).fetchall()
        failed = set()
        for row in rows:
            try:
                await self.still_open(row)
            except Exception as exc:
                failed.add(row["id"])
                log.warning("Проверка #{}: {}", row["id"], type(exc).__name__)
        return failed

    async def waiting(self, message):
        if not await self.allowed(message.chat.id, message.from_user):
            return
        failed = await self.reconcile()
        rows = self.storage.db.execute(
            "SELECT * FROM items WHERE status IN ('draft','error','new','approved') ORDER BY id"
        ).fetchall()
        if failed:
            await self.send("Не удалось проверить: " + ", ".join(f"#{i}" for i in sorted(failed)))
            rows = [row for row in rows if row["id"] not in failed]
        if not rows and not failed:
            await self.send("Нет ожидающих обращений.")
        for row in rows:
            await self.send(
                f"#{row['id']} · {row['platform']} · {row['kind']} · {row['product'][:160]}\n{row['text'][:240]}",
                reply_to_message_id=row["message_id"],
                allow_sending_without_reply=True,
            )

    async def export(self, message, command):
        if not await self.allowed(message.chat.id, message.from_user):
            return
        arg = (command.args or "7").strip()
        if not re.fullmatch(r"[0-9]{1,4}", arg) or not 1 <= int(arg) <= 3650:
            await self.send("Укажите от 1 до 3650 дней, например /export 7")
            return
        await self.bot.send_document(
            CHAT,
            BufferedInputFile(
                export_reviews(self.storage.db, int(arg)), filename=f"reviews-{arg}.csv"
            ),
        )

    async def deliver(self, row):
        if not await self.still_open(row):
            return
        current = self.storage.get(row["id"])
        if current["version"] != row["version"] or current["status"] != "draft":
            return
        row = current
        if len(row["text"]) > 850:
            for i in range(0, len(row["text"]), 3500):
                await self.send(
                    f"Обращение #{row['id']} · часть {i // 3500 + 1}\n{row['text'][i : i + 3500]}"
                )
        text, buttons = card(row)
        message = await self.send(text, reply_markup=buttons)
        self.storage.db.execute(
            "UPDATE items SET message_id=%s WHERE id=%s AND version=%s",
            (message.message_id, row["id"], row["version"]),
        )

    async def generate(self, row, actor=None):
        async with self.lock:
            if not await self.still_open(row, generating=True):
                return
            current = self.storage.get(row["id"])
            if current["version"] != row["version"] or current["status"] != row["status"]:
                return
            row = current
            data = UploadReviewsAi.model_validate_json(row["payload"])
            answer = await self.agent.run(
                data,
                str(uuid4()),
                self.storage.recent(row["id"]),
                row["draft"] or "",
                owner_context=row["owner_context"],
                positives=self.storage.recent_positive(row["id"]),
            )
            flags = list(answer.flags)
            if data.chat_only:
                flags.append("написать покупателю в чат")
            if self.storage.duplicate(row):
                flags.append("дословный дубль")
            if self.storage.update(
                row,
                status="draft",
                draft=answer.reply,
                question_for_owner=answer.question_for_owner,
                drafted_at=now(),
                flags=", ".join(flags),
                errors=", ".join(answer.errors),
                **({"action": "again", "actor": actor} if actor else {}),
                final=None,
                message_id=None,
                attempts=0,
            ):
                await self.deliver(self.storage.get(row["id"]))

    async def owner_reply(self, row, message):
        user = message.from_user.id
        fact = " ".join(message.text.split())
        if not fact:
            return
        question = " ".join(row["question_for_owner"].split())
        entry = f"Вопрос: {question}\nОтвет: {fact}\n"
        with self.storage.db.transaction():
            if not self.storage.update(
                row,
                status="new",
                message_id=None,
                question_for_owner=None,
                owner_context=row["owner_context"] + entry,
                actor=user,
                action="again",
                attempts=0,
            ):
                return
            with FACTS_PATH.open("a", encoding="utf-8") as file:
                file.write(f"\n## {now().date()} · #{row['id']} · {row['platform']}\n\n{entry}\n")
        try:
            await self.generate(self.storage.get(row["id"]), user)
        except Exception:
            await self.send(
                f"#{row['id']} Факт записан. Повторю подготовку карточки при следующем сборе."
            )

    async def edit(self, message):
        if message.sender_chat or not await self.allowed(message.chat.id, message.from_user):
            return
        parent = message.reply_to_message
        match = re.match(
            r"^✏️ Правка #(\d+) · версия (\d+) · (\d+)\n", getattr(parent, "text", "") or ""
        )
        if match and parent.from_user and parent.from_user.id == self.bot.id:
            uid, version, author = map(int, match.groups())
            if author != message.from_user.id:
                return
            row = self.storage.get(uid)
            if not row or row["status"] != "draft" or row["version"] != version:
                await self.send(
                    f"#{uid} Карточка изменилась. Правка не сохранена. Нажмите «Править» ещё раз."
                )
                return
        else:
            row = self.storage.db.execute(
                "SELECT * FROM items WHERE status='draft' AND message_id=%s",
                (parent.message_id,),
            ).fetchone()
        if not row:
            return
        if row["question_for_owner"] and not match:
            try:
                await self.owner_reply(row, message)
            except OSError:
                await self.send(
                    "Факт не записан. Проверьте права на context/learned_facts.md и повторите ответ."
                )
            return
        text = normalize_brand(message.text.strip())
        if unsupported(text):
            await self.send("Уберите незаполненные места и обещания уточнить ответ у поддержки.")
            return
        if has_foreign(text):
            await self.send("Иероглифы запрещены. Исправьте текст и повторите правку.")
            return
        if not 2 <= len(text) <= 2000:
            await self.send("Для правки нужно от 2 до 2000 символов.")
            return
        if self.storage.update(
            row,
            final=text,
            question_for_owner=None,
            message_id=None,
            action="edit",
            actor=message.from_user.id,
        ):
            await self.deliver(self.storage.get(row["id"]))

    async def callback(self, query):
        if not query.message or not await self.allowed(query.message.chat.id, query.from_user):
            return
        action, uid, version = query.data.split(":")
        row = self.storage.get(int(uid))
        if not row:
            await query.answer("Карточка не найдена в базе этого бота.", show_alert=True)
            return
        if row["status"] != "draft":
            reason = {
                "published": "Ответ уже опубликован.",
                "approved": "Ответ отправляется.",
                "skipped": "Карточку пропустили.",
                "error": "Проверьте результат отправки на площадке.",
            }
            await query.answer(
                reason.get(row["status"], "Черновик ещё готовится."), show_alert=True
            )
            return
        if uid in self.busy:
            await query.answer("Идёт обработка. Повторите через несколько секунд.")
            return
        stale = row["message_id"] != query.message.message_id or row["version"] != int(version)
        if action == "edit":
            await query.answer()
            user = query.from_user.id
            note = "Карточка обновлена. " if stale else ""
            reply = row["final"] or row["draft"]
            await self.send(
                f"✏️ Правка #{uid} · версия {row['version']} · {user}\n"
                f'{note}<a href="tg://user?id={user}">Ответьте</a> на это сообщение полным текстом.\n'
                f"{escape(row['product'][:180])}\nАктуальный ответ:\n{escape(reply)}",
                parse_mode="HTML",
                reply_markup=ForceReply(
                    selective=True, input_field_placeholder="Введите новый текст ответа"
                ),
            )
            return
        if stale:
            await query.answer("Есть более новая версия. Используйте последнюю карточку.")
            return
        self.busy.add(uid)
        try:
            await query.answer()
            if action == "skip":
                if self.storage.update(
                    row, status="skipped", action="skip", actor=query.from_user.id
                ):
                    await self.send(f"#{uid} Пропущено")
            elif action == "again":
                try:
                    await self.generate(row, query.from_user.id)
                except Exception:
                    await self.send(f"#{uid} Не удалось подготовить новый вариант.")
            else:
                await self.publish(row, query.from_user.id)
        finally:
            self.busy.discard(uid)

    async def publish(self, row, user_id):
        uid = row["id"]
        try:
            if not await self.still_open(row):
                return
        except Exception as exc:
            await self.report(
                row["platform"],
                exc,
                f"#{uid} Не удалось проверить статус. Повторите одобрение позже.",
            )
            return
        text = normalize_brand(row["final"] or row["draft"])
        if blocked(row, text):
            await self.send(
                f"#{uid} Ответ требует исправления или уточнения. Публикация заблокирована."
            )
            return
        api = self.apis[row["platform"]]
        data = UploadReviewsAi.model_validate_json(row["payload"])
        if no_text(data):
            return
        if repeated(data, text, self.storage.recent(uid), self.storage.recent_positive(uid)):
            await self.send(
                f"#{uid} Повтор в ответе. Пришлите исправленный текст в ответ на карточку."
            )
            return
        if data.chat_only or (data.platform == "Ozon" and delayed({"id": data.external_id})):
            await self.send(f"#{uid} 🔴 написать покупателю в чат")
            return
        if row["status"] != "draft" or not self.storage.update(
            row,
            status="approved",
            approved_by=user_id,
            final=text,
            actor=user_id,
            action="edit" if row["draft"] != text else "publish",
        ):
            return
        approved = self.storage.get(uid)
        try:
            remote = await api.publish(data, text)
            if not remote:
                raise ValueError()
        except Exception as exc:
            self.storage.update(approved, status="error")
            await self.report(
                row["platform"],
                exc,
                f"#{uid} Публикация не подтверждена. Проверьте площадку вручную. Повтор заблокирован.",
            )
            return
        self.storage.update(
            approved,
            status="published",
            published_at=now().isoformat(),
            remote_id=str(remote),
        )
        try:
            await self.bot.edit_message_text(
                f"#{uid} Опубликовано ✅\n{text}",
                chat_id=CHAT,
                message_id=row["message_id"],
                reply_markup=None,
            )
        except Exception:
            await self.send(f"#{uid} Опубликовано ✅")

    async def report(self, name, exc, message=""):
        status = getattr(exc, "status", None)
        log.warning("{} {} {}", name, type(exc).__name__, status)
        if status in (401, 403):
            message = f"Ключ {name} не работает. " + message
        if message:
            await self.send(message + (f" HTTP {status}" if status else ""))
