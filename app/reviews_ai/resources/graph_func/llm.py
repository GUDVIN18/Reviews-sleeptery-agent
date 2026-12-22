from langchain_openai import ChatOpenAI

from app.include.config import config

llm = ChatOpenAI(
    api_key=config.QWEN_API_KEY,
    base_url=config.DASHSCOPE_API_BASE_URL,
    model=config.MODEL_REVIEWS_AI,
    temperature=0.4,
    top_p=0.90,
    extra_body={"enable_thinking": False},
    timeout=90,
    max_retries=0,
)
