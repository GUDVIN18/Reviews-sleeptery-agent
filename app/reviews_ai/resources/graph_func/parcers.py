import re

TOPICS = {
    "давление": r"давлен|тонометр|калибр|\bад\b",
    "брак или возврат": r"брак|не работа|не включ|не заряж|сломал|полом|замен|возвра|верну|неисправ|переста[лн]",
    "повторная продажа": r"чуж|привязан|б[/ ]?у\b|вскры|пользован|поношен",
    "сбой": r"сбо[йяеи]|не мо\w+ войти|не заходит|пропал\w* истор|не подключ|не синхрон",
    "медицина": r"диагноз|диагност|лекарств|беремен|серд[цеч]|апно|врач|аритми|гипертон|болезн|медицин|заболев",
    "накрутка": r"накрут|куплен\w* отзыв|отзыв\w* куплен|конкурент|заказны",
    "исследования": r"сеченов|бузунов|исследован|клинич|точност.{0,30}%",
    "угроза": r"угро[зж]|\bсуд|роспотреб|\bсми\b|блогер|прокуратур",
    "покрытие или кожа": r"облез|облеза|стирается|раздраж|аллерг|сыпь|шелуш",
    "сторонние приложения": r"qring|китайск|по картинке|сторонн\w* прилож|oura|whoop",
}


def route(data, answer):
    flags = list(answer.flags)
    if data.rating and data.rating <= 3:
        flags.append("1–3 звезды")
    if answer.confidence < 0.7:
        flags.append("низкая уверенность")
    if data.rating in (4, 5):
        return list(dict.fromkeys(flags))
    for name, pattern in TOPICS.items():
        if re.search(pattern, data.text, re.IGNORECASE):
            flags.append(name)
    return list(dict.fromkeys(flags))


def ending(text):
    return re.split(r"(?<=[.!?])\s+", text.strip().lower())[-1]


def autocheck(data, reply, rules, recent, positives=()):
    if not reply:
        return []
    reply = normalize_brand(reply)
    errors = []
    if has_foreign(reply):
        errors.append("чужие символы")

    for detail in (
        r"2[,.]9\s*(?:грамм|г\b)",
        "сядет как родное",
        "пусть радует вас обоих",
        "промокод",
    ):
        if re.search(detail, reply, re.I) and any(re.search(detail, t, re.I) for t in recent[-4:]):
            errors.append("повтор детали: " + re.search(detail, reply, re.I).group())
    if (
        data.kind == "отзыв"
        and re.search("промокод", reply, re.I)
        and not re.search("набор|примерк|размеромер", data.product, re.I)
    ):
        errors.append("промокод допустим только для набора")

    for rule in rules:
        pattern = rule["regex"]
        name = rule["name"]
        if not pattern:
            continue
        if name in ("SleepAI", "чужие символы"):
            continue
        if name == "промокод без условия" and re.search(
            r"\bна\s+(?:официальном\s+)?сайте\b", reply, re.I
        ):
            continue
        if name == "«нашем сайте»":
            pattern = r"нашем\s+(?:официальном\s+)?сайте"
        if name == "дежурная концовка":
            if data.rating not in (4, 5) or not any(
                re.search(pattern, t, re.I) for t in positives[-5:]
            ):
                continue
        if name == "возврат в позитиве" and data.rating not in (4, 5):
            continue
        if name in ("частота SleepAI", "частота Sleep.AI"):
            pattern = r"Sleep[.]?AI|турнир"
            if data.rating not in (4, 5) or not any(
                re.search(pattern, t, re.IGNORECASE) for t in positives[-2:]
            ):
                continue
        value = reply
        if name == "температура тела":
            value = re.sub("не температуру тела", "", value, flags=re.IGNORECASE)
        if name == "цена":
            value = re.sub(
                r"(?<!\d)(?<!\d )(?:9 ?900|990|4 ?764|1)\s*(?:₽|руб)",
                "",
                value.replace("\u00a0", " "),
                flags=re.IGNORECASE,
            )
        if re.search(pattern, value, re.IGNORECASE):
            errors.append(name + " → " + rule["action"])
    limit = reply_limit(data)
    if len(reply) > limit:
        errors.append(f"длина более {limit}")
    if ending(reply) in [ending(t) for t in recent[-10:]]:
        errors.append("повтор концовки")
    return errors


def normalize_brand(text: str) -> str:
    return re.sub(r"\bsleep[ .\u00a0‐‑–—-]*ai\b", "Sleep.AI", text, flags=re.IGNORECASE)


def has_foreign(text):
    return bool(
        re.search(
            r"[\u3040-\u30ff\u31f0-\u31ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U000323af]",
            text,
        )
    )


def reply_limit(data):
    return 700 if not data.rating else 900 if data.rating <= 3 else 450
