import asyncio
from uuid import uuid4

from aiogram import F, Router
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from app.include.config import config
from app.include.logging_config import logger as log

from .resources.graph_func.parcers import normalize_brand
from .resources.schemas.reviewsai import UploadReviewsAi
from .resources.storage import now

CHAT = config.TELEGRAM_CHAT_ID


def card(row):
    item = UploadReviewsAi.model_validate_json(row["payload"])
    flags = row["flags"] or "нет"
    title = "🔴 Проверить: " + flags[:220] if row["flags"] else "🟢"
    stars = "⭐" * (item.rating or 0)
    media = " 📷 есть фото/видео" if item.media else ""
    reply = row["final"] or row["draft"]
    label = "Финальный текст" if row["final"] else "Черновик"
    text = f"{title}\n{item.platform} · {stars} {item.kind} #{row['id']} · {item.date[:10]}\n{item.product[:220]}\n«{(item.text[:850] + '…' if len(item.text) > 850 else item.text)}»{media}\n—\n{label}:\n«{reply}»\nФлаги: {flags[:250]}"

    def button(action, label):
        return InlineKeyboardButton(
            text=label, callback_data=f"{action}:{row['id']}:{row['version']}"
        )

    buttons = [[button("publish", "✅ Опубликовать"), button("skip", "⏭ Пропустить")]]
    if not row["final"]:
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

    async def deliver(self, row):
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

    async def generate(self, row):
        async with self.lock:
            data = UploadReviewsAi.model_validate_json(row["payload"])
            answer = await self.agent.run(
                data, str(uuid4()), self.storage.recent(), row["draft"] or ""
            )
            flags = answer.flags + answer.errors
            if self.storage.duplicate(row):
                flags.append("дословный дубль")
            if self.storage.update(
                row,
                status="draft",
                draft=answer.reply,
                flags=", ".join(flags),
                final=None,
                message_id=None,
                attempts=0,
            ):
                await self.deliver(self.storage.get(row["id"]))

    async def edit(self, message):
        if message.sender_chat or not await self.allowed(message.chat.id, message.from_user):
            return
        row = self.storage.db.execute(
            "SELECT * FROM items WHERE status='draft' AND message_id=%s",
            (message.reply_to_message.message_id,),
        ).fetchone()
        if not row:
            return
        text = normalize_brand(message.text.strip())
        if not 2 <= len(text) <= 2000:
            await self.send("Для правки нужно от 2 до 2000 символов.")
            return
        if self.storage.update(row, final=text, message_id=None):
            await self.deliver(self.storage.get(row["id"]))

    async def callback(self, query):
        if not query.message or not await self.allowed(query.message.chat.id, query.from_user):
            return
        action, uid, version = query.data.split(":")
        row = self.storage.get(int(uid))
        if (
            not row
            or row["status"] != "draft"
            or row["message_id"] != query.message.message_id
            or row["version"] != int(version)
            or uid in self.busy
        ):
            await query.answer("Карточка устарела или уже обрабатывается.")
            return
        if action == "edit":
            await query.answer("Ответьте на эту карточку новым текстом.", show_alert=True)
            return
        self.busy.add(uid)
        try:
            await query.answer()
            if action == "skip":
                if self.storage.update(row, status="skipped"):
                    await self.send(f"#{uid} Пропущено")
            elif action == "again":
                try:
                    await self.generate(row)
                except Exception:
                    await self.send(f"#{uid} Не удалось подготовить новый вариант.")
            else:
                await self.publish(row, query.from_user.id)
        finally:
            self.busy.discard(uid)

    async def publish(self, row, user_id):
        uid = row["id"]
        text = normalize_brand(row["final"] or row["draft"])
        api = self.apis[row["platform"]]
        data = UploadReviewsAi.model_validate_json(row["payload"])
        try:
            pending = await api.unanswered(data)
        except Exception as exc:
            await self.report(
                row["platform"],
                exc,
                f"#{uid} Не удалось проверить статус. Повторите одобрение позже.",
            )
            return
        if not pending:
            if self.storage.update(row, status="skipped"):
                await self.send(f"#{uid} Ответ уже есть или обращение закрыто.")
            return
        if row["status"] != "draft" or not self.storage.update(
            row, status="approved", approved_by=user_id, final=text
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
        await self.send(f"#{uid} Опубликовано ✅")

    async def report(self, name, exc, message=""):
        status = getattr(exc, "status", None)
        log.warning("{} {} {}", name, type(exc).__name__, status)
        if status in (401, 403):
            message = f"Ключ {name} не работает. " + message
        if message:
            await self.send(message + (f" HTTP {status}" if status else ""))
