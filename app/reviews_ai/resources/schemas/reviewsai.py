from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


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


class ReviewsAiAgentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reply: str = Field(min_length=2, max_length=2000)
    flags: list[str]
    category: str
    confidence: float = Field(ge=0, le=1)


class AgentState(ReviewsAiAgentResponse):
    errors: list[str]
    called_functions: list[str]
