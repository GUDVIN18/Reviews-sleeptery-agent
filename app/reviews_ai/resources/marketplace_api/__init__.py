import asyncio
from datetime import datetime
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
    return row.get("publish_delayed_info") is not None or row.get("id") in {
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

    async def unanswered(self, item):
        if item.kind == "вопрос":
            info = await self.post("/v1/question/info", {"question_id": item.external_id})
            if info["status"] == "PROCESSED":
                return False
            if not info["answers_count"]:
                return True
            result = await self.post(
                "/v1/question/answer/list",
                {"question_id": item.external_id, "sku": item.sku},
            )
            return not result["answers"]
        info = await self.post("/v1/review/info", {"review_id": item.external_id})
        item.chat_only = item.chat_only or delayed(info)
        if item.chat_only:
            return True
        if info["status"] == "PROCESSED":
            return False
        for offset in range(0, info["comments_amount"], 100):
            page = await self.post(
                "/v1/review/comment/list",
                {
                    "review_id": item.external_id,
                    "limit": 100,
                    "offset": offset,
                    "sort_dir": "DESC",
                },
            )
            if any(row["is_owner"] for row in page["comments"]):
                return False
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
                if review and not item.chat_only and not row.get("comments_amount"):
                    info = await self.post("/v1/review/info", {"review_id": item.external_id})
                    item.chat_only = delayed(info)
                if not (
                    row.get("comments_amount") or row.get("answers_count")
                ) or await self.unanswered(item):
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

    async def collect(self, kind, since):
        review = kind == "отзыв"
        body = (
            {"reactionStatus": "ALL", "dateTimeFrom": since.isoformat()}
            if review
            else {"needAnswer": False, "dateFrom": str(since.date())}
        )
        params = {}
        while True:
            page = (await self.post(self.feedback if review else self.questions, body, **params))[
                "result"
            ]
            for row in page["feedbacks" if review else "questions"]:
                if datetime.fromisoformat(row["createdAt"]) < since:
                    continue
                uid = row["feedbackId"] if review else row["questionIdentifiers"]["id"]
                if (
                    not review or row["statistics"]["commentsCount"] or not row["needReaction"]
                ) and await self.has_answer(uid, review):
                    continue
                yield await self.make_item(row, kind)
            token = page.get("paging", {}).get("nextPageToken")
            if not token:
                return
            if params.get("page_token") == token:
                raise ValueError("cursor")
            params["page_token"] = token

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
        path = self.feedback + "/comments" if review else self.questions + "/answers"
        params = {}
        while True:
            result = (
                await self.post(
                    path, {"feedbackId" if review else "questionId": int(uid)}, **params
                )
            )["result"]
            for entry in result["comments" if review else "answers"]:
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
