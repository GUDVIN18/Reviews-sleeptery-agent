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
    cleaned = re.sub(r"[^\w]+$", "", text.lower().replace("ё", "е"))
    sentence = re.split(r"[.!?…]+\s+|\n+", cleaned)[-1]
    return " ".join(re.findall(r"\w+", sentence))


def repeated(data, reply, recent, positives):
    issues = []
    last = ending(reply)
    if last and last in [ending(t) for t in recent[-10:]]:
        issues.append("повтор концовки")
    if data.rating not in (4, 5):
        return issues
    for pattern in (
        r"2[,.]9\s*(?:грамм|г\b)",
        r"с(?:яд|ел)\w* как родн",
        r"пусть радует вас обоих",
        "промокод",
        r"выступ\w* датчик",
        r"72\s*(?:час|ч\b)",
        r"матов\w+ корпус|корпус матов",
        r"в своей стихии",
    ):
        match = re.search(pattern, reply, re.I)
        if match and any(re.search(pattern, t, re.I) for t in positives[-5:]):
            issues.append("повтор детали: " + match.group())
    return issues


def no_text(data):
    return data.kind == "отзыв" and not data.text.strip(" \t\r\n\u200b\ufeff\xa0")


def unsupported(text):
    return bool(
        re.search(
            r"уточн\w* (?:у |в )?(?:техническ|техподдерж|поддержк|команд|специалист)|верн[еуё]\w* с ответом|\[[^\]]+\]",
            text,
            re.I,
        )
    )


def clean_reply(data, answer):
    text = normalize_brand(answer.reply)
    if re.search(
        r"брак|неисправ|покрыти|облез|не работа|сломал|поломк|не заряж",
        " ".join([data.text, text, answer.category, *answer.flags]),
        re.I,
    ):
        text = re.sub(
            r"[\U0001F000-\U0001FAFF\u2600-\u27bf\ufe0f\u200d]|[:;=]-?[()]+", "", text
        ).strip()
    return text


def autocheck(data, reply, rules, recent, positives=None):
    if not reply:
        return []
    if positives is None:
        positives = recent
    reply = normalize_brand(reply)
    errors = []
    if has_foreign(reply):
        errors.append("чужие символы")

    errors.extend(repeated(data, reply, recent, positives))
    if (
        data.kind == "отзыв"
        and re.search("промокод", reply, re.I)
        and not re.search("набор|примерк|размеромер", data.product, re.I)
    ):
        errors.append("промокод допустим только для набора")

    for rule in rules:
        pattern = rule["regex"]
        name = rule["name"]
        if name in ("море", "советы в подписке", "ролики на iPhone"):
            exceptions = {
                "море": r"сним|снять|нельзя",
                "советы в подписке": "бесплатн",
                "ролики на iPhone": r"\bне\b",
            }
            phrases = re.split(
                r"[.!?;\n]+", reply.replace("Sleep.AI", "SleepAI").lower().replace("ё", "е")
            )
            if name == "ролики на iPhone":
                pattern += r"|ролик[^.!?]{0,60}(?:iphone|айфон|ios)"
            if any(
                re.search(pattern, t, re.I) and not re.search(exceptions[name], t, re.I)
                for t in phrases
            ):
                errors.append(name + " → " + rule["action"])
            continue
        if not pattern or pattern == "—":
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
