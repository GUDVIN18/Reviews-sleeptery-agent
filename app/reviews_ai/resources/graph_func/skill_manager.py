import json
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2] / "context"


def words(text):
    return {s[:5] for s in re.findall(r"\w{4,}", text.lower())}


class SkillsManager:
    def __init__(self):
        self.pack = json.loads(
            (BASE_DIR / "brand_voice.json").read_text("utf-8-sig").replace("Sleep.AI", "SleepAI")
        )
        self.pack["system_prompt"] = self.pack["system_prompt"].replace(
            "«SleepAI», с точкой", "«SleepAI», без точки"
        )
        self.pack["autocheck"] = [r for r in self.pack["autocheck"] if r["name"] != "SleepAI"]
        self.questions = json.loads((BASE_DIR / "questions.json").read_text())
        self.style = (BASE_DIR / "style.md").read_text()

    def examples(self, text, rating=None):
        pool = self.questions
        if rating:
            pool = self.pack["review_examples"] + self.pack["example_pool"]

            def score(x):
                if x.get("rating"):
                    return int(x["rating"])
                return 2 if "негатив" in x["situation"].lower() else 5

            pool = [
                x
                for x in pool
                if (score(x) <= 3) == (rating <= 3) and x["review"].strip() != text.strip()
            ]
        tokens = words(text)
        return sorted(
            pool,
            key=lambda x: (
                abs(score(x) - rating) if rating else 0,
                -len(tokens & words(x["review"])),
            ),
        )[:4]

    def context(self, data):
        pack = self.pack
        rules = {k: pack[k] for k in ("facts", "stop", "human_only")}
        rules["examples"] = self.examples(data.text, data.rating)
        return (
            pack["system_prompt"] + "\n" + self.style + "\n" + json.dumps(rules, ensure_ascii=False)
        )
