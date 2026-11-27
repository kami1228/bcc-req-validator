"""Конвейер проверки:

1. линтер (без LLM) → подсказки;
2. нарезка документа на требования (LLM) + проверка цитат;
3. проверка каждого требования по 11 критериям (LLM, пакетами);
4. проверка набора: противоречия (LLM) и общие свойства/полнота (LLM);
5. привязка всех цитат к строкам документа;
6. итог и приоритеты (LLM + детерминированное правило «есть критичные — разработку не начинать»).
"""

import re
import time

from . import prompts, rules
from .criteria import CRITICAL_CLASSES, INDIVIDUAL, SET, SEVERITY
from .llm import LLMError, log
from .quotes import QuoteIndex, normalize

SEVERITY_ORDER = {k: i for i, k in enumerate(SEVERITY)}


def run(doc, llm, batch_size=4, segment_chunk_lines=350):
    t0 = time.time()
    qi = QuoteIndex(doc)

    log("[1/5] Линтер: правила без LLM")
    hits = rules.run(doc)
    log("      срабатываний: {}".format(len(hits)))

    log("[2/5] Нарезка требований ({})".format(llm.describe()))
    title, reqs = segment(doc, llm, qi, segment_chunk_lines)
    log("      выделено требований: {}".format(len(reqs)))
    if not reqs:
        raise LLMError("Модель не выделила ни одного требования")

    log("[3/5] Проверка каждого требования (пакеты по {})".format(batch_size))
    check_individual(doc, llm, qi, reqs, hits, batch_size)

    log("[4/5] Проверка набора требований")
    set_result = check_set(doc, llm, qi, reqs, hits)

    findings = collect_findings(reqs, set_result)
    log("      замечаний всего: {}".format(len(findings)))

    log("[5/5] Итог и приоритеты")
    verdict = make_verdict(llm, title or doc.name, reqs, findings)

    return {
        "document": {"name": doc.name, "path": doc.path, "format": doc.fmt, "title": title or doc.name,
                     "lines": len(doc.lines)},
        "llm": {"provider": llm.provider, "model": llm.model, "models_used": llm.models_used, "calls": llm.calls},
        "duration_sec": round(time.time() - t0, 1),
        "requirements": reqs,
        "set": set_result,
        "findings": findings,
        "rule_hits": [h.__dict__ for h in hits],
        "verdict": verdict,
    }


# ---------------------------------------------------------------- нарезка
def _chunks(doc, size):
    n = len(doc.lines)
    if n <= size:
        return [(1, n)]
    out = []
    start = 1
    while start <= n:
        end = min(n, start + size - 1)
        if end < n:  # режем по ближайшему заголовку, чтобы не разорвать раздел
            for k in range(end, start + size // 2, -1):
                if doc.line(k).text.lstrip().startswith("#"):
                    end = k - 1
                    break
        out.append((start, end))
        start = end + 1
    return out


def _headings_before(doc, line_no):
    hs = [l.text.strip() for l in doc.lines[: line_no - 1] if l.text.lstrip().startswith("#")]
    return hs[-6:]


def segment(doc, llm, qi, chunk_lines):
    chunks = _chunks(doc, chunk_lines)
    title = None
    raw = []
    for i, (a, b) in enumerate(chunks, start=1):
        context = ""
        if len(chunks) > 1:
            context = "Это фрагмент {} из {} (строки {}–{}). Заголовки перед фрагментом: {}\n".format(
                i, len(chunks), a, b, " / ".join(_headings_before(doc, a)) or "нет")
        user = prompts.SEGMENT.format(
            text=doc.numbered(a, b), context=context,
            pdf_note=", p<номер> — страница PDF" if doc.fmt == "pdf" else "")
        data = llm.complete_json(prompts.SYSTEM, user, label="нарезка {}/{}".format(i, len(chunks)))
        title = title or data.get("document_title")
        raw.extend(data.get("requirements") or [])

    reqs = []
    seen = set()
    for r in raw:
        quote = (r.get("quote") or "").strip()
        if not quote:
            continue
        hint = _int(r.get("line_start"))
        ls, le, exact = qi.locate(quote, hint)
        if ls is None:
            ls, le = hint, _int(r.get("line_end")) or hint
        key = (ls, normalize(quote)[:80])
        if key in seen:
            continue
        seen.add(key)
        reqs.append({
            "doc_id": (r.get("doc_id") or "").strip() or None,
            "has_native_id": bool(r.get("has_native_id")),
            "section": (r.get("section") or "").strip(),
            "type": (r.get("type") or "").strip(),
            "line_start": ls,
            "line_end": le or ls,
            "quote": quote,
            "quote_verified": bool(exact),
            "summary": (r.get("summary") or "").strip(),
        })
    reqs.sort(key=lambda x: (x["line_start"] or 10 ** 9))
    width = max(2, len(str(len(reqs))))
    for i, r in enumerate(reqs, start=1):
        r["id"] = "R-{:0{w}d}".format(i, w=width)
        if not r["doc_id"]:
            r["doc_id"] = "— (присвоен {})".format(r["id"])
    return title, reqs


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def requirements_block(reqs, doc):
    out = []
    for r in reqs:
        out.append("[{}] doc_id: {} | раздел: {} | тип: {} | {}\n«{}»".format(
            r["id"], r["doc_id"], r["section"] or "—", r["type"] or "—",
            doc.location(r["line_start"], r["line_end"]), r["quote"]))
    return "\n".join(out)


# ---------------------------------------------------------- отдельные требования
def check_individual(doc, llm, qi, reqs, hits, batch_size):
    document = doc.numbered()
    by_id = {r["id"]: r for r in reqs}
    batches = [reqs[i:i + batch_size] for i in range(0, len(reqs), batch_size)]
    pending = []
    for n, batch in enumerate(batches, start=1):
        log("      пакет {}/{}: {}".format(n, len(batches), ", ".join(r["id"] for r in batch)))
        got = _check_batch(doc, llm, document, batch, hits, "проверка {}/{}".format(n, len(batches)))
        for r in batch:
            if r["id"] in got:
                _apply_check(qi, r, got[r["id"]])
            else:
                pending.append(r)
    for r in pending:  # то, что модель пропустила, — повторно по одному
        log("      повторная проверка {}".format(r["id"]))
        got = _check_batch(doc, llm, document, [r], hits, "проверка {}".format(r["id"]))
        if r["id"] in got:
            _apply_check(qi, r, got[r["id"]])
        else:
            r["assessment"] = {k: "unknown" for k in INDIVIDUAL}
            r["findings"] = []
            r["check_error"] = "Модель не вернула результат для этого требования"
    for r in reqs:
        r.setdefault("findings", [])
        r.setdefault("assessment", {k: "unknown" for k in INDIVIDUAL})
    return by_id


def _check_batch(doc, llm, document, batch, hits, label):
    hint_lines = []
    for r in batch:
        for h in rules.hints_for_lines(hits, r["line_start"], r["line_end"]):
            hint_lines.append("[{}] строка {}: {} — {}".format(r["id"], h.line, h.match, h.message))
    user = prompts.check_prompt(document, requirements_block(batch, doc), "\n".join(hint_lines),
                                [r["id"] for r in batch])
    try:
        data = llm.complete_json(prompts.SYSTEM, user, label=label)
    except LLMError as e:
        log("  ! {}: {}".format(label, e))
        return {}
    out = {}
    for item in data.get("results") or []:
        rid = str(item.get("id") or "").strip()
        if rid:
            out[rid] = item
    return out


def _norm_severity(s):
    s = (s or "").strip().lower()
    aliases = {"критично": "critical", "critical": "critical", "high": "critical", "blocker": "critical",
               "существенно": "major", "major": "major", "medium": "major",
               "незначительно": "minor", "minor": "minor", "low": "minor", "trivial": "minor"}
    return aliases.get(s, "major")


def _norm_criterion(c, allowed, default):
    c = (c or "").strip().lower()
    if c in allowed:
        return c
    for k, v in allowed.items():
        if c and (c in v["name"].lower() or v["name"].lower().startswith(c)):
            return k
    return default


def _quote_obj(qi, text, hint_start, fallback):
    ls, le, exact = qi.locate(text, hint_start)
    if ls is None and fallback:
        ls, le = fallback
    return {"text": (text or "").strip(), "line_start": ls, "line_end": le, "verified": bool(exact)}


def _apply_check(qi, r, item):
    assessment = {}
    raw_a = item.get("assessment") or {}
    for k in INDIVIDUAL:
        v = str(raw_a.get(k, "ok")).strip().lower()
        assessment[k] = {"ok": "ok", "violation": "violation", "n/a": "n/a", "na": "n/a"}.get(v, "ok")
    findings = []
    for f in item.get("findings") or []:
        crit = _norm_criterion(f.get("criterion"), INDIVIDUAL, "unambiguous")
        problem = (f.get("problem") or "").strip()
        if not problem:
            continue
        q = f.get("quote") or r["quote"]
        findings.append({
            "scope": "requirement",
            "requirement_ids": [r["id"]],
            "criterion": crit,
            "severity": _norm_severity(f.get("severity")),
            "quotes": [_quote_obj(qi, q, r["line_start"], (r["line_start"], r["line_end"]))],
            "problem": problem,
            "recommendation": (f.get("recommendation") or "").strip(),
        })
        assessment[crit] = "violation"
    r["assessment"] = assessment
    r["findings"] = findings


# ------------------------------------------------------------------- набор
def _known_block(reqs):
    out = []
    for r in reqs:
        for f in r.get("findings") or []:
            out.append("- [{}] {}: {}".format(r["id"], f["criterion"], _short(f["problem"], 160)))
    return "\n".join(out)


def _overlaps(a, b):
    """Два замечания к набору про одно и то же: тот же критерий и пересекающиеся места."""
    if a["criterion"] != b["criterion"]:
        return False
    la = {(q["line_start"], q["line_end"]) for q in a["quotes"] if q["line_start"]}
    lb = {(q["line_start"], q["line_end"]) for q in b["quotes"] if q["line_start"]}
    same_place = any(x[0] <= y[1] and y[0] <= x[1] for x in la for y in lb if x[1] and y[1])
    same_reqs = set(a["requirement_ids"]) == set(b["requirement_ids"])
    return same_place and (same_reqs or not a["requirement_ids"] or not b["requirement_ids"])


def _dedupe(findings):
    out = []
    for f in sorted(findings, key=lambda f: SEVERITY_ORDER[f["severity"]]):
        if any(_overlaps(f, g) for g in out):
            continue
        out.append(f)
    return out


TEMPLATE_RULES = [
    # (подстрока сообщения линтера, критерий набора, серьёзность, текст проблемы, рекомендация)
    ("Поле чек-листа не заполнено", "complete", "major",
     "Чек-лист ревью требований не заполнен: ни один пункт не отмечен, значит ревью, согласование с архитекторами, "
     "ИБ и смежными системами не подтверждены.",
     "Заполнить каждый пункт чек-листа («Да/Нет/Не требуется») и приложить ссылки на согласования."),
    ("Пустая строка таблицы", "complete", "major",
     "Блок согласующих пуст: нет подразделений, ответственных и подписей.",
     "Указать согласующие подразделения, ФИО ответственных и получить подписи до старта разработки."),
    ("оставлен на заполнение позже", "validatable", "major",
     "Раздел тестирования требований не заполнен и отложен на потом.",
     "Заполнить раздел: тест-стратегию, перечень проверок и связь с критериями приемки."),
    ("прямо указано, что поле не заполнено", "modifiable", "major",
     "Версия и дата документа не заполнены, история изменений отсутствует.",
     "Добавить номер версии, дату и таблицу истории изменений."),
    ("Значение поля не указано", "complete", "minor",
     "В паспорте API не заполнены обязательные поля (значение «—»).",
     "Указать недостающие значения (например, Prod URL, ссылку на Swagger) или явно пометить «неприменимо» с причиной."),
    ("Маркер незавершённости", "complete", "major",
     "В документе остались маркеры незавершённости (TBD/TODO).",
     "Закрыть все TBD/TODO до старта разработки."),
]


def _template_findings(doc, hits):
    """Замечания к набору по результатам линтера (без LLM, воспроизводимо)."""
    out = []
    for marker, crit, sev, problem, rec in TEMPLATE_RULES:
        group = [h for h in hits if marker in h.message]
        if not group:
            continue
        first, last = group[0], group[-1]
        lines = sorted({h.line for h in group})
        quotes = [{"text": doc.line(n).text.strip()[:200], "line_start": n, "line_end": n, "verified": True}
                  for n in lines[:3]]
        if len(lines) > 3:
            problem_full = problem + " Затронуты строки {}–{} ({} мест).".format(first.line, last.line, len(lines))
        else:
            problem_full = problem
        out.append({"scope": "set", "requirement_ids": [], "criterion": crit, "severity": sev,
                    "quotes": quotes, "problem": problem_full, "recommendation": rec, "source": "линтер"})
    return out


def check_set(doc, llm, qi, reqs, hits=None):
    document = doc.numbered()
    block = requirements_block(reqs, doc)
    known = _known_block(reqs)
    by_id = {r["id"]: r for r in reqs}

    def fallback_for(ids):
        for i in ids:
            if i in by_id:
                return by_id[i]["line_start"], by_id[i]["line_end"]
        return None

    def conv(items, default_crit):
        out = []
        for f in items or []:
            problem = (f.get("problem") or "").strip()
            if not problem:
                continue
            ids = [str(i).strip() for i in (f.get("requirement_ids") or []) if str(i).strip() in by_id]
            quotes = f.get("quotes") or ([f["quote"]] if f.get("quote") else [])
            fb = fallback_for(ids)
            out.append({
                "scope": "set",
                "requirement_ids": ids,
                "criterion": _norm_criterion(f.get("criterion"), SET, default_crit),
                "severity": _norm_severity(f.get("severity")),
                "quotes": [_quote_obj(qi, q, fb[0] if fb else None, fb) for q in quotes if q],
                "problem": problem,
                "recommendation": (f.get("recommendation") or "").strip(),
            })
        return out

    result = {"assessment": {k: "unknown" for k in SET}, "findings": [], "coverage": [], "errors": []}

    log("      противоречия между требованиями")
    try:
        data = llm.complete_json(prompts.SYSTEM, prompts.set_consistency_prompt(document, block, known),
                                 label="противоречия")
        result["findings"].extend(conv(data.get("findings"), "consistent"))
    except LLMError as e:
        result["errors"].append("Проверка противоречий не выполнена: {}".format(e))

    log("      полнота и общие свойства набора")
    try:
        data = llm.complete_json(prompts.SYSTEM, prompts.set_overall_prompt(document, block, known),
                                 label="набор")
        raw_a = data.get("assessment") or {}
        for k in SET:
            v = str(raw_a.get(k, "unknown")).strip().lower()
            result["assessment"][k] = v if v in ("ok", "violation", "partial") else "unknown"
        result["findings"].extend(conv(data.get("findings"), "complete"))
        for c in data.get("coverage") or []:
            rid = str(c.get("requirement_id") or "").strip()
            if rid in by_id:
                result["coverage"].append({"requirement_id": rid,
                                           "covered": bool(c.get("covered_by_acceptance")),
                                           "comment": (c.get("comment") or "").strip()})
    except LLMError as e:
        result["errors"].append("Проверка свойств набора не выполнена: {}".format(e))

    result["findings"].extend(_template_findings(doc, hits or []))
    before = len(result["findings"])
    result["findings"] = _dedupe(result["findings"])
    if before != len(result["findings"]):
        log("      удалено дублей в замечаниях к набору: {}".format(before - len(result["findings"])))
    for f in result["findings"]:
        if result["assessment"].get(f["criterion"]) in ("ok", "unknown"):
            result["assessment"][f["criterion"]] = "violation"
    return result


def collect_findings(reqs, set_result):
    findings = []
    for r in reqs:
        r["findings"].sort(key=lambda f: SEVERITY_ORDER[f["severity"]])
        findings.extend(r["findings"])
    set_f = sorted(set_result["findings"], key=lambda f: SEVERITY_ORDER[f["severity"]])
    findings.extend(set_f)
    width = max(2, len(str(len(findings))))
    for i, f in enumerate(findings, start=1):
        f["id"] = "D-{:0{w}d}".format(i, w=width)
        f["critical_class"] = CRITICAL_CLASSES.get(f["criterion"]) if f["severity"] == "critical" else None
    return findings


# -------------------------------------------------------------------- итог
def make_verdict(llm, title, reqs, findings):
    counts = {k: sum(1 for f in findings if f["severity"] == k) for k in SEVERITY}
    lines = []
    for f in sorted(findings, key=lambda f: SEVERITY_ORDER[f["severity"]]):
        crit = (INDIVIDUAL if f["scope"] == "requirement" else SET).get(f["criterion"], {}).get("name", f["criterion"])
        lines.append("{} | {} | {} | {} | {}".format(
            f["id"], f["severity"], crit, ", ".join(f["requirement_ids"]) or "набор", _short(f["problem"], 220)))
    user = prompts.VERDICT.format(title=title, n_req=len(reqs), n_find=len(findings),
                                  n_crit=counts["critical"], n_major=counts["major"], n_minor=counts["minor"],
                                  findings="\n".join(lines) or "замечаний нет")
    verdict = None
    try:
        data = llm.complete_json(prompts.SYSTEM, user, label="итог")
        verdict = {
            "verdict": (data.get("verdict") or "").strip(),
            "can_start_development": bool(data.get("can_start_development")),
            "can_start_testing": bool(data.get("can_start_testing")),
            "rationale": (data.get("rationale") or "").strip(),
            "priorities": [p for p in (data.get("priorities") or []) if isinstance(p, dict) and p.get("action")],
            "source": "llm",
        }
    except LLMError as e:
        log("  ! итог: {} — используется детерминированный итог".format(e))

    if verdict is None:
        top = [f for f in findings if f["severity"] == "critical"][:8] or findings[:5]
        verdict = {
            "verdict": "Не готов к разработке" if counts["critical"] else
                       ("Готов с оговорками" if findings else "Готов"),
            "can_start_development": counts["critical"] == 0,
            "can_start_testing": counts["critical"] == 0,
            "rationale": "Итог сформирован по правилу: при наличии критичных дефектов разработку и "
                         "тестирование начинать нельзя. Критичных: {}.".format(counts["critical"]),
            "priorities": [{"action": _short(f["recommendation"] or f["problem"], 200),
                            "why": _short(f["problem"], 200), "refs": [f["id"]]} for f in top],
            "source": "rule",
        }

    # Детерминированный предохранитель: критичный дефект блокирует старт.
    if counts["critical"] and (verdict["can_start_development"] or verdict["can_start_testing"]):
        verdict["can_start_development"] = False
        verdict["can_start_testing"] = False
        verdict["override_note"] = ("Модель допускала старт, но агент заблокировал его: в документе {} "
                                    "критичных дефектов.".format(counts["critical"]))
        if verdict["verdict"].lower().startswith("готов"):
            verdict["verdict"] = "Не готов к разработке"
    valid_ids = {f["id"] for f in findings}
    for p in verdict["priorities"]:
        p["refs"] = [x for x in (p.get("refs") or []) if x in valid_ids]
    verdict["counts"] = counts
    return verdict


def _short(s, n):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"
