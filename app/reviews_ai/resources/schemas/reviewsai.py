from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class UploadReviewsAi(BaseModel):
    platform: Literal["Ozon", "ЯМ"]
    kind: Literal["отзыв", "вопрос"]
    external_id: str
    sku: str = ""
    product: str
    rating: int | None = None
    text: str
    date: str
    media: bool = False
    chat_only: bool = False


class ReviewsAiAgentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reply: str = Field()
    flags: list[str]
    category: str
    confidence: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def validate_reply(self):
        if "ПРОПУСК" in self.flags:
            self.reply = ""
        elif len(self.reply) < 2:
            raise ValueError("Пустой ответ допустим только с флагом ПРОПУСК")
        return self


class AgentState(ReviewsAiAgentResponse):
    errors: list[str]
    called_functions: list[str]
