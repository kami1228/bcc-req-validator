"""Формирование отчёта (Markdown) по результатам конвейера."""

import re
from collections import Counter

from .criteria import CRITICAL_CLASSES, INDIVIDUAL, SET, SEVERITY

STATUS_ICON = {"ok": "✅", "violation": "❌", "partial": "⚠️", "n/a": "➖", "unknown": "❔"}
STATUS_NAME = {"ok": "соблюдён", "violation": "нарушен", "partial": "частично", "n/a": "неприменим",
               "unknown": "не оценён"}


def _cell(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s.replace("|", "\\|")


def _short(s, n=140):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _loc(doc, q):
    loc = doc.location(q["line_start"], q["line_end"])
    mark = "" if q["verified"] else " ⚠️ _цитата не найдена дословно, место определено приблизительно_"
    return "{}: «{}»{}".format(loc, _short(q["text"], 300), mark)


def _crit_name(f):
    table = INDIVIDUAL if f["scope"] == "requirement" else SET
    return table.get(f["criterion"], {}).get("name", f["criterion"])


def _finding_md(doc, f, with_reqs=False):
    sev = SEVERITY[f["severity"]]
    head = "- {} **{} · {}** · {} `{}`".format(sev["icon"], sev["name"], _crit_name(f),
                                               "замечание", f["id"])
    if with_reqs and f["requirement_ids"]:
        head += " · требования: " + ", ".join(f["requirement_ids"])
    if f.get("source") == "линтер":
        head += " · _найдено правилом без LLM_"
    out = [head]
    for q in f["quotes"] or []:
        out.append("  - Место — " + _loc(doc, q))
    out.append("  - Проблема: " + f["problem"])
    if f["recommendation"]:
        out.append("  - Исправить: " + f["recommendation"])
    return "\n".join(out)


def render(doc, res, passport):
    reqs = res["requirements"]
    findings = res["findings"]
    fmap = {f["id"]: f for f in findings}
    verdict = res["verdict"]
    counts = verdict["counts"]
    req_with_viol = [r for r in reqs if r["findings"]]
    L = []
    w = L.append

    w("# Отчёт о проверке требований")
    w("")
    w("> Отчёт сформирован автоматически агентом статической проверки требований. "
      "Проверка выполнена до разработки по критериям ISO/IEC/IEEE 29148:2018 (п. 5.2.5, 5.2.6) "
      "и IEEE Std 830-1998 (п. 4.3). Все замечания ссылаются на строки проверяемого документа.")
    w("")

    # ------------------------------------------------------------ паспорт
    w("## 1. Паспорт прогона")
    w("")
    w("| Поле | Значение |")
    w("| :--- | :--- |")
    for k, v in passport:
        w("| {} | {} |".format(_cell(k), _cell(v)))
    w("")

    # ------------------------------------------------------------ коротко
    w("## 2. Итог кратко")
    w("")
    w("**{}.** Разработку начинать: **{}**. Тестирование (тест-дизайн) начинать: **{}**.".format(
        verdict["verdict"] or "—",
        "можно" if verdict["can_start_development"] else "нельзя",
        "можно" if verdict["can_start_testing"] else "нельзя"))
    w("")
    w("Требований: **{}**, из них с нарушениями: **{}**. Замечаний: **{}** "
      "(🔴 критичных — {}, 🟠 существенных — {}, 🟡 незначительных — {}).".format(
          len(reqs), len(req_with_viol), len(findings), counts["critical"], counts["major"], counts["minor"]))
    w("")
    w("Подробное обоснование и порядок исправлений — в разделе 8.")
    w("")

    # ------------------------------------------------------------ критерии
    w("## 3. Критерии проверки")
    w("")
    w("**Отдельное требование** (ISO/IEC/IEEE 29148:2018 п. 5.2.5; IEEE 830 п. 4.3):")
    w("")
    w("| Код | Критерий | Источник | Что проверяется |")
    w("| :--- | :--- | :--- | :--- |")
    for k, c in INDIVIDUAL.items():
        w("| `{}` | {} | {} | {} |".format(k, c["name"], c["ref"], _cell(c["desc"])))
    w("")
    w("**Набор требований** (ISO/IEC/IEEE 29148:2018 п. 5.2.6; IEEE 830 п. 4.3):")
    w("")
    w("| Код | Критерий | Источник | Что проверяется |")
    w("| :--- | :--- | :--- | :--- |")
    for k, c in SET.items():
        w("| `{}` | {} | {} | {} |".format(k, c["name"], c["ref"], _cell(c["desc"])))
    w("")
    w("Серьёзность: " + "; ".join("{} **{}** — {}".format(v["icon"], v["name"], v["desc"])
                                  for v in SEVERITY.values()))
    w("")

    # ------------------------------------------------------------ нарезка
    w("## 4. Как агент нарезал требования")
    w("")
    native = sum(1 for r in reqs if r["has_native_id"])
    w("Выделено требований: **{}**. С собственным номером в документе: {}; остальным агент присвоил "
      "идентификатор и указал раздел и строки документа.".format(len(reqs), native))
    w("")
    w("| ID в отчёте | ID / место в документе | Раздел | Тип | Строки | Краткая формулировка | Цитата |")
    w("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
    for r in reqs:
        w("| {} | {} | {} | {} | {} | {} | «{}»{} |".format(
            r["id"], _cell(r["doc_id"]), _cell(r["section"]), _cell(r["type"]),
            _cell(doc.location(r["line_start"], r["line_end"])), _cell(r["summary"]),
            _cell(_short(r["quote"], 220)), "" if r["quote_verified"] else " ⚠️"))
    w("")
    if any(not r["quote_verified"] for r in reqs):
        w("⚠️ — цитата требования не найдена в документе дословно (модель могла сократить текст); "
          "место определено по номеру строки.")
        w("")

    # ------------------------------------------------------------ по требованиям
    w("## 5. Проверка каждого требования")
    w("")
    w("Легенда: ✅ соблюдён · ❌ нарушен · ➖ неприменим · ❔ не оценён.")
    w("")
    w("### 5.1. Матрица «требование × критерий»")
    w("")
    keys = list(INDIVIDUAL)
    w("| ID | " + " | ".join(INDIVIDUAL[k]["name"].split(" (")[0] for k in keys) + " | Замечаний |")
    w("| :--- | " + " | ".join(":---:" for _ in keys) + " | :---: |")
    for r in reqs:
        w("| {} | {} | {} |".format(r["id"], " | ".join(STATUS_ICON.get(r["assessment"].get(k, "unknown"), "❔")
                                                         for k in keys), len(r["findings"])))
    w("")
    w("### 5.2. Замечания по требованиям")
    w("")
    for r in reqs:
        w("#### {} — {}".format(r["id"], _cell(r["doc_id"])))
        w("")
        w("_{} · {} · {}_".format(r["section"] or "раздел не указан", r["type"] or "тип не указан",
                                  doc.location(r["line_start"], r["line_end"])))
        w("")
        w("> " + _short(r["quote"], 600))
        w("")
        viol = [INDIVIDUAL[k]["name"] for k in keys if r["assessment"].get(k) == "violation"]
        ok = [INDIVIDUAL[k]["name"] for k in keys if r["assessment"].get(k) == "ok"]
        if r.get("check_error"):
            w("❔ " + r["check_error"])
        elif not r["findings"]:
            w("✅ Нарушений не выявлено по всем применимым критериям.")
        else:
            w("**Нарушены:** " + ", ".join(viol) + ".")
            if ok:
                w("")
                w("**Соблюдены:** " + ", ".join(ok) + ".")
            w("")
            for f in r["findings"]:
                w(_finding_md(doc, f))
        w("")

    # ------------------------------------------------------------ набор
    st = res["set"]
    w("## 6. Проверка всего набора требований")
    w("")
    w("| Критерий | Источник | Оценка | Замечания |")
    w("| :--- | :--- | :---: | :--- |")
    for k, c in SET.items():
        ids = [f["id"] for f in findings if f["scope"] == "set" and f["criterion"] == k]
        status = st["assessment"].get(k, "unknown")
        w("| {} | {} | {} {} | {} |".format(c["name"], c["ref"], STATUS_ICON.get(status, "❔"),
                                            STATUS_NAME.get(status, status), ", ".join(ids) or "—"))
    w("")
    for e in st.get("errors") or []:
        w("❔ " + e)
        w("")
    set_f = [f for f in findings if f["scope"] == "set"]
    cons = [f for f in set_f if f["criterion"] == "consistent"]
    other = [f for f in set_f if f["criterion"] != "consistent"]
    w("### 6.1. Противоречия и несогласованности")
    w("")
    if cons:
        for f in cons:
            w(_finding_md(doc, f, with_reqs=True))
    else:
        w("Противоречий не выявлено.")
    w("")
    w("### 6.2. Полнота и другие свойства набора")
    w("")
    if other:
        for k in SET:
            group = [f for f in other if f["criterion"] == k]
            if not group:
                continue
            w("**{}**".format(SET[k]["name"]))
            w("")
            for f in group:
                w(_finding_md(doc, f, with_reqs=True))
            w("")
    else:
        w("Замечаний нет.")
        w("")
    if st.get("coverage"):
        w("### 6.3. Покрытие требований критериями приемки")
        w("")
        cov = st["coverage"]
        covered = sum(1 for c in cov if c["covered"])
        w("Покрыто критериями приемки: **{} из {}** требований.".format(covered, len(cov)))
        w("")
        w("| Требование | Покрыто | Комментарий |")
        w("| :--- | :---: | :--- |")
        for c in cov:
            w("| {} | {} | {} |".format(c["requirement_id"], "✅" if c["covered"] else "❌", _cell(c["comment"])))
        w("")

    # ------------------------------------------------------------ сводка
    w("## 7. Сводка")
    w("")
    w("| Показатель | Значение |")
    w("| :--- | :---: |")
    w("| Требований выделено | {} |".format(len(reqs)))
    w("| Требований без нарушений | {} |".format(len(reqs) - len(req_with_viol)))
    w("| Требований с нарушениями | {} |".format(len(req_with_viol)))
    w("| Замечаний к отдельным требованиям | {} |".format(sum(1 for f in findings if f["scope"] == "requirement")))
    w("| Замечаний к набору | {} |".format(len(set_f)))
    w("| Всего нарушений | {} |".format(len(findings)))
    for k, v in SEVERITY.items():
        w("| {} {} | {} |".format(v["icon"], v["name"], counts[k]))
    w("")
    w("**Нарушения по критериям:**")
    w("")
    w("| Критерий | Отдельные требования | Набор |")
    w("| :--- | :---: | :---: |")
    ci = Counter(f["criterion"] for f in findings if f["scope"] == "requirement")
    cs = Counter(f["criterion"] for f in findings if f["scope"] == "set")
    names = []
    for k, c in INDIVIDUAL.items():
        names.append((c["name"], ci.get(k, 0), cs.get(k, 0) if k in SET else "—"))
    for k, c in SET.items():
        if k not in INDIVIDUAL:
            names.append((c["name"], "—", cs.get(k, 0)))
    for n, a, b in names:
        w("| {} | {} | {} |".format(n, a, b))
    w("")
    w("### 7.1. Критичные дефекты")
    w("")
    crit = [f for f in findings if f["severity"] == "critical"]
    if not crit:
        w("Критичных дефектов не выявлено.")
    else:
        groups = [(cls_name, [f for f in crit if f["criterion"] == key]) for key, cls_name in CRITICAL_CLASSES.items()]
        groups.append(("Прочие критичные (корректность, однозначность и др.)",
                       [f for f in crit if f["criterion"] not in CRITICAL_CLASSES]))
        for name, group in groups:
            if not group:
                continue
            w("**{}** — {}".format(name, len(group)))
            w("")
            w("| ID | Требования | Место | Суть |")
            w("| :--- | :--- | :--- | :--- |")
            for f in group:
                q = f["quotes"][0] if f["quotes"] else None
                loc = doc.location(q["line_start"], q["line_end"]) if q else "—"
                w("| {} | {} | {} | {} |".format(f["id"], ", ".join(f["requirement_ids"]) or "набор",
                                                 loc, _cell(_short(f["problem"], 260))))
            w("")

    # ------------------------------------------------------------ итог
    w("## 8. Итог")
    w("")
    w("**Вердикт: {}.**".format(verdict["verdict"] or "—"))
    w("")
    w("- Начинать разработку: **{}**".format("да" if verdict["can_start_development"] else "нет"))
    w("- Начинать тестирование (тест-дизайн по документу): **{}**".format(
        "да" if verdict["can_start_testing"] else "нет"))
    w("")
    if verdict.get("rationale"):
        w(verdict["rationale"])
        w("")
    if verdict.get("override_note"):
        w("> " + verdict["override_note"])
        w("")
    if verdict.get("priorities"):
        w("### Что исправить в первую очередь")
        w("")
        for i, p in enumerate(verdict["priorities"], start=1):
            refs = p.get("refs") or []
            ref_s = " ({})".format(", ".join(refs)) if refs else ""
            line = "{}. **{}**{}".format(i, p.get("action", "").strip(), ref_s)
            if p.get("why"):
                line += " — " + p["why"].strip()
            w(line)
        w("")

    # ------------------------------------------------------------ приложение
    w("## Приложение А. Автоматические проверки (без LLM)")
    w("")
    hits = res.get("rule_hits") or []
    if not hits:
        w("Срабатываний нет.")
    else:
        w("Детерминированные правила (размытые слова, незаполненные поля шаблона). Воспроизводятся при каждом "
          "прогоне одинаково; передавались модели как подсказки.")
        w("")
        w("| Строка | Фрагмент | Критерий | Сообщение |")
        w("| :---: | :--- | :--- | :--- |")
        groups = []  # соседние строки с одинаковым сообщением схлопываем в диапазон
        for h in hits:
            g = groups[-1] if groups else None
            if g and g["message"] == h["message"] and h["line"] - g["end"] <= 3:
                g["end"] = h["line"]
                continue
            groups.append(dict(h, end=h["line"]))
        for h in groups:
            lines = str(h["line"]) if h["end"] == h["line"] else "{}–{}".format(h["line"], h["end"])
            w("| {} | {} | {} | {} |".format(lines, _cell(_short(h["match"], 80)),
                                             INDIVIDUAL.get(h["criterion"], {}).get("name", h["criterion"]),
                                             _cell(h["message"])))
    w("")
    unver = sum(1 for f in findings for q in f["quotes"] if not q["verified"])
    total_q = sum(len(f["quotes"]) for f in findings)
    w("## Приложение Б. Контроль цитат")
    w("")
    w("Агент сверил каждую цитату из замечаний с текстом документа: найдено дословно — {} из {}. "
      "Цитаты, не найденные дословно, помечены ⚠️; для них место определено приблизительно "
      "(по похожему фрагменту или по строкам требования).".format(total_q - unver, total_q))
    w("")
    return "\n".join(L)
