import asyncio

from app.include.logging_config import logger as log
from app.tasks.sheduler import run

if __name__ == "__main__":
    try:
        asyncio.run(run())
    except Exception as exc:
        log.error("Ошибка запуска: {}", type(exc).__name__)
        raise SystemExit(1) from None
