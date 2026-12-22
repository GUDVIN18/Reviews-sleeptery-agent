from datetime import date

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", hide_input_in_errors=True)
    POSTGRES_USER: str
    POSTGRES_DB: str
    POSTGRES_HOST: str
    POSTGRES_PASSWORD: SecretStr
    OZON_CLIENT_ID: str
    OZON_API_KEY: SecretStr
    OZON_EXPIRES: date
    YANDEX_API_KEY: SecretStr
    YANDEX_BUSINESS_ID: int
    YANDEX_CAMPAIGN_IDS: list[int]
    TELEGRAM_TOKEN: SecretStr
    TELEGRAM_CHAT_ID: int
    QWEN_API_KEY: SecretStr
    DASHSCOPE_API_BASE_URL: str
    MODEL_REVIEWS_AI: str = "qwen4-max"
    LOG_LEVEL: str = "INFO"
    TIMEZONE: str = "Europe/Moscow"


config = Config()
