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
    close_reason: str = ""


class ReviewsAiAgentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reply: str = Field()
    flags: list[str]
    category: str
    question_for_owner: str | None = None
    confidence: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def validate_reply(self):
        self.flags = [flag.strip("[] ") for flag in self.flags]
        if "ПРОПУСК" in self.flags:
            self.question_for_owner = None
            self.reply = ""
        elif "НЕТ_ФАКТА" in self.flags:
            self.question_for_owner = (
                self.question_for_owner or "Какой факт нужно добавить для ответа на это обращение?"
            )[:350]
        elif len(self.reply) < 2:
            raise ValueError("Пустой ответ допустим только с флагом ПРОПУСК")
        if "НЕТ_ФАКТА" not in self.flags:
            self.question_for_owner = None
        return self


class AgentState(ReviewsAiAgentResponse):
    errors: list[str]
    called_functions: list[str]
