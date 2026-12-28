import asyncio
from datetime import datetime, timedelta
from typing import ClassVar

from app.include.config import config

from ..exceptions import MarketplaceError
from ..schemas.reviewsai import UploadReviewsAi


class MarketplaceAPI:
    def __init__(self, session):
        self.session = session
        self.products = {}

    async def post(self, path, body, **params):
        async with self.session.post(
            self.host + path,
            json=body,
            headers=self.headers,
            params=params,
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise MarketplaceError(response.status)
            data = await response.json()
            if data.get("status") == "ERROR":
                raise MarketplaceError(400)
            return data


def delayed(row):
    # Подтверждённые вручную ограничения, которые Seller API не возвращает.
    return bool(row.get("publish_delayed_info")) or row.get("id") in {
        "01a2a1de-28c9-7eb9-9274-4d78b1e7ca78",
    }


class OzonAPI(MarketplaceAPI):
    host = "https://api-seller.ozon.ru"
    headers: ClassVar[dict[str, str]] = {
        "Client-Id": config.OZON_CLIENT_ID,
        "Api-Key": config.OZON_API_KEY.get_secret_value(),
    }

    async def post(self, path, body, **params):
        await asyncio.sleep(1.1)
        return await super().post(path, body, **params)

    async def product(self, sku):
        if sku not in self.products:
            rows = (await self.post("/v3/product/info/list", {"sku": [sku]}))["items"]
            if not rows:
                return sku
            self.products[sku] = rows[0]["name"] + " · " + rows[0]["offer_id"]
        return self.products[sku]

    async def detail(self, path, body, fallback):
        # Публичный Seller API может не поддерживать методы личного кабинета.
        if not hasattr(self, "unsupported"):
            self.unsupported = set()
        if path not in self.unsupported:
            try:
                raw = await self.post(path, body)
                return raw.get("result", raw)
            except MarketplaceError as e:
                if e.status != 404:
                    raise
                self.unsupported.add(path)
        return await self.post(fallback, body)

    async def unanswered(self, item):
        item.close_reason = "отвечено вручную"
        if item.kind == "вопрос":
            info = await self.post("/v1/question/info", {"question_id": item.external_id})
            if info.get("on_moderation"):
                return False
            result = await self.detail(
                "/api/v1/answer-list",
                {"question_id": item.external_id, "sku": item.sku},
                "/v1/question/answer/list",
            )
            if result.get("on_moderation") or result["answers"]:
                return False
            if info["status"] == "PROCESSED":
                item.close_reason = "закрыт на площадке"
                return False
            return True
        info = await self.detail(
            "/api/v2/review/detail", {"review_id": item.external_id}, "/v1/review/info"
        )
        visibility = str(info.get("visibility", "")).lower()
        reason = str(info.get("cancelReason") or info.get("order_status", "")).lower()
        if (
            visibility in {"false", "hidden", "invisible", "not_visible", "скрыт", "0"}
            or "скрыт" in visibility
            or any(t in reason for t in ("cancel", "refus", "declin", "отказ", "отмен"))
        ):
            item.close_reason = "скрыт"
            return False
        count = int(info.get("comments_count", info.get("comments_amount", 0)))
        for offset in range(0, count, 100):
            page = await self.detail(
                "/api/v2/review/comment/list",
                {"review_id": item.external_id, "limit": 100, "offset": offset, "sort_dir": "DESC"},
                "/v1/review/comment/list",
            )
            if any(c["is_owner"] for c in page["comments"]):
                return False
        if info.get("status") == "PROCESSED":
            item.close_reason = "закрыт на площадке"
            return False
        item.chat_only = item.chat_only or delayed(info) or info.get("is_commentable") is False
        if not any(
            k in info
            for k in (
                "visibility",
                "status",
                "order_status",
                "is_commentable",
                "publish_delayed_info",
            )
        ):
            raise ValueError("Нет статуса отзыва")
        return True

    async def collect(self, kind, since):
        review = kind == "отзыв"
        name = "review" if review else "question"
        body = (
            {"limit": 100, "status": "ALL", "sort_dir": "DESC"}
            if review
            else {"filter": {"status": "ALL", "date_from": since.isoformat()}}
        )
        while True:
            page = await self.post(f"/v1/{name}/list", body)
            for row in page[name + "s"]:
                if datetime.fromisoformat(row["published_at"]) < since:
                    if review:
                        return
                    continue
                if row["status"] == "PROCESSED" and not delayed(row):
                    continue
                sku = str(row["sku"])
                item = UploadReviewsAi(
                    platform="Ozon",
                    chat_only=review and delayed(row),
                    kind=kind,
                    external_id=row["id"],
                    sku=sku,
                    product=await self.product(sku),
                    date=row["published_at"],
                    rating=row.get("rating"),
                    text=row["text"],
                    media=bool(row.get("photos_amount") or row.get("videos_amount")),
                )
                yield item
            if not page["has_next"]:
                return
            if not page["last_id"] or body.get("last_id") == page["last_id"]:
                raise ValueError("cursor")
            body["last_id"] = page["last_id"]

    async def publish(self, item, text):
        if item.kind == "отзыв":
            result = await self.post(
                "/v1/review/comment/create",
                {
                    "review_id": item.external_id,
                    "text": text,
                    "mark_review_as_processed": True,
                },
            )
            return result["comment_id"]
        result = await self.post(
            "/v1/question/answer/create",
            {"question_id": item.external_id, "sku": item.sku, "text": text},
        )
        return result["answer_id"]


class YandexAPI(MarketplaceAPI):
    host = "https://api.partner.market.yandex.ru"
    headers: ClassVar[dict[str, str]] = {"Api-Key": config.YANDEX_API_KEY.get_secret_value()}
    business = f"/businesses/{config.YANDEX_BUSINESS_ID}/"
    feedback = "/v2" + business + "goods-feedback"
    questions = "/v1" + business + "goods-questions"

    async def product(self, sku):
        if sku and sku not in self.products:
            result = await self.post("/v2" + self.business + "offer-mappings", {"offerIds": [sku]})
            for row in result["result"]["offerMappings"]:
                offer = row["offer"]
                self.products[offer["offerId"]] = offer["name"] + " · " + offer["offerId"]
        return self.products.get(sku, sku or "Артикул не указан")

    @staticmethod
    def comment_count(row):
        for source in (row, row.get("statistics") or {}):
            for field in ("commentCount", "commentsCount"):
                if field in source:
                    return int(source[field])
        raise ValueError("Нет счетчика комментариев ЯМ")

    async def collect(self, kind, since):
        review = kind == "отзыв"
        end = datetime.now(since.tzinfo).date()
        while end >= since.date():
            start = max(since.date(), end - timedelta(days=27))
            body = (
                {"reactionStatus": "ALL", "dateTimeFrom": since.isoformat()}
                if review
                else {"needAnswer": False, "dateFrom": str(start), "dateTo": str(end)}
            )
            params = {}
            while True:
                page = (
                    await self.post(self.feedback if review else self.questions, body, **params)
                )["result"]
                for row in page["feedbacks" if review else "questions"]:
                    if datetime.fromisoformat(row["createdAt"]) < since:
                        continue
                    if review:
                        if self.comment_count(row) > 0:
                            continue
                    elif await self.has_answer(row["questionIdentifiers"]["id"], False):
                        continue
                    yield await self.make_item(row, kind)
                token = page.get("paging", {}).get("nextPageToken")
                if not token:
                    break
                if token == params.get("page_token"):
                    raise ValueError("cursor")
                params["page_token"] = token
            if review:
                break
            end = start - timedelta(days=1)

    async def make_item(self, row, kind):
        review = kind == "отзыв"
        ids = row["identifiers" if review else "questionIdentifiers"]
        sku = ids.get("offerId") or ""
        desc = row.get("description") or {}
        return UploadReviewsAi(
            platform="ЯМ",
            kind=kind,
            external_id=str(row["feedbackId"] if review else ids["id"]),
            sku=sku,
            product=await self.product(sku),
            date=row["createdAt"],
            rating=row.get("statistics", {}).get("rating"),
            text="\n".join(
                filter(
                    None,
                    [desc.get(k) for k in ("advantages", "disadvantages", "comment")],
                )
            )
            if review
            else row["text"],
            media=any((row.get("media") or {}).values()),
        )

    async def has_answer(self, uid, review):
        if review:
            rows = (await self.post(self.feedback, {"feedbackIds": [int(uid)]}))["result"][
                "feedbacks"
            ]
            row = next((x for x in rows if str(x["feedbackId"]) == str(uid)), None)
            if row is None:
                raise ValueError("Отзыв ЯМ не найден")
            return self.comment_count(row) > 0
        path = self.questions + "/answers"
        params = {}
        while True:
            result = (await self.post(path, {"questionId": int(uid)}, **params))["result"]
            for entry in result["answers"]:
                author = (entry.get("author") or {}).get("type")
                if author == "BUSINESS" or entry.get("canModify"):
                    return True
                if not author:
                    raise ValueError("Неизвестен автор ответа")
            token = result.get("paging", {}).get("nextPageToken")
            if not token:
                return False
            if token == params.get("page_token"):
                raise ValueError("cursor")
            params["page_token"] = token

    async def unanswered(self, item):
        return not await self.has_answer(item.external_id, item.kind == "отзыв")

    async def publish(self, item, text):
        if item.kind == "отзыв":
            result = await self.post(
                self.feedback + "/comments/update",
                {"feedbackId": int(item.external_id), "comment": {"text": text}},
            )
            return result["result"]["id"]
        result = await self.post(
            self.questions + "/update",
            {
                "operationType": "CREATE",
                "parentEntityId": {"type": "QUESTION", "id": int(item.external_id)},
                "text": text,
            },
        )
        return result["result"]["entity"]["id"]
