from langchain.tools import tool

from .skill_manager import SkillsManager


class ReviewsAiTools:
    def __init__(self):
        self.tools = []

    def _configurate_tools(self, llm):
        def register_tool(name, **kwargs):
            def wrapper(func):
                registered_tool = tool(name, **kwargs)(func)
                self.tools.append(registered_tool)
                return registered_tool

            return wrapper

        @register_tool("use_skills")
        def use_skills(query: str) -> list[dict]:
            """Найти дополнительные образцы по теме вопроса покупателя в банке sleeptery."""
            return SkillsManager().examples(query)
