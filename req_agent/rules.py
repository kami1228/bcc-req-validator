"""Детерминированный линтер: правила без LLM.

Находит размытые слова, незаполненные поля шаблона, TBD и т. п. Результаты:
  * передаются модели как подсказки (она подтверждает или отбрасывает их);
  * выводятся в отдельном разделе отчёта как воспроизводимые автоматические проверки.
"""

import re
from dataclasses import dataclass

# Размытые/непроверяемые слова (ISO 29148 §5.2.7 «Requirements language criteria»).
VAGUE = [
    r"быстр\w*", r"удобн\w*", r"своевременн\w*", r"оперативн\w*", r"интуитивн\w*",
    r"при необходимости", r"по возможности", r"в случае необходимости", r"как правило",
    r"и т\.\s?д\.?", r"и т\.\s?п\.?", r"и др\.", r"и прочее", r"достаточн\w*", r"оптимальн\w*",
    r"гибк\w*", r"максимально", r"минимально", r"около", r"примерно", r"порядка",
    r"должным образом", r"эффективн\w*", r"надёжн\w*|надежн\w*", r"легк\w*", r"просто\b",
    r"современн\w*", r"дружелюбн\w*", r"мгновенн\w*", r"незамедлительн\w*", r"обычно",
    r"большинств\w*", r"некотор\w*", r"соответствующ\w*", r"и/или",
    r"в течение (?:минуты|часа|дня|суток)",
]
PLACEHOLDER = [
    (r"\bTBD\b|\bTODO\b|\bTBA\b|\?\?\?", "Маркер незавершённости"),
    (r"Да\s*/\s*Нет(?:\s*/\s*Не требуется)?", "Поле чек-листа не заполнено (оставлен вариант «Да / Нет»)"),
    (r"заполня\w+ тестировщик\w*", "Раздел оставлен на заполнение позже"),
    (r"не заполнен\w*", "В документе прямо указано, что поле не заполнено"),
    (r"^\|(\s*\|)+\s*$", "Пустая строка таблицы (например, блок согласующих)"),
    (r"^\|\s*\*\*[^|]*\*\*\s*\|\s*—\s*\|\s*$|:\s*—\s*\.?\s*(\||$)", "Значение поля не указано («—»)"),
]


@dataclass
class RuleHit:
    rule: str
    criterion: str
    severity: str
    line: int
    match: str
    message: str


def run(doc):
    hits = []
    vague_re = re.compile(r"(?<![\w-])(" + "|".join(VAGUE) + r")(?![\w-])", re.IGNORECASE)
    in_code = False
    for l in doc.lines:
        t = l.text
        if t.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code or not t.strip():
            continue
        for m in vague_re.finditer(t):
            hits.append(RuleHit("vague", "unambiguous", "minor", l.no, m.group(0),
                                "Размытая формулировка «{}» — уточните измеримым значением или условием.".format(m.group(0))))
        for pat, msg in PLACEHOLDER:
            for m in re.finditer(pat, t, flags=re.IGNORECASE | re.MULTILINE):
                hits.append(RuleHit("placeholder", "complete", "minor", l.no, m.group(0).strip() or t.strip(), msg))
    # одинаковые срабатывания в одной строке схлопываем
    seen = set()
    out = []
    for h in hits:
        k = (h.rule, h.line, h.message)
        if k in seen:
            continue
        seen.add(k)
        out.append(h)
    return out


def hints_for_lines(hits, start, end):
    return [h for h in hits if start is not None and start <= h.line <= (end or start)]
