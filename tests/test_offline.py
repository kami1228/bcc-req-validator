"""Офлайн-тесты конвейера на фиктивной модели (без ключа и сети).

Запуск: python -m unittest discover -s tests -v
"""

import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from req_agent import loader, pipeline, report, rules  # noqa: E402
from req_agent.llm import BaseLLM, parse_json  # noqa: E402
from req_agent.quotes import QuoteIndex  # noqa: E402

SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "requirements.md")


class FakeLLM(BaseLLM):
    provider = "fake"

    def __init__(self):
        super().__init__("fake-model")

    def _call(self, system, user):
        self.calls += 1
        if "выдели ВСЕ отдельные требования" in user:
            return """{"document_title": "Уведомление о расходах по карте", "requirements": [
              {"doc_id": "Ф-1", "has_native_id": true, "section": "A › ФТ", "type": "функциональное", "line_start": 1,
               "quote": "Держатель активной карты KZT задаёт целый порог от 1 000 до 1 000 000 ₸ включительно.", "summary": "Порог"},
              {"doc_id": "Ф-3", "has_native_id": true, "section": "A › ФТ", "type": "функциональное", "line_start": 1,
               "quote": "На карту приходится максимум один такой push за календарный месяц.", "summary": "Один push"},
              {"doc_id": null, "has_native_id": false, "section": "A › НФТ", "type": "нефункциональное", "line_start": 1,
               "quote": "Сервис передаёт push на отправку в течение минуты после получения события.", "summary": "SLA"}
            ]}"""
        if "ТРЕБОВАНИЯ ДЛЯ ПРОВЕРКИ" in user:
            ids = re.findall(r"^\[(R-\d+)\]", user, flags=re.M)
            items = []
            for i in ids:
                items.append('{"id": "%s", "assessment": {"verifiable": "violation"}, "findings": [{"criterion": "verifiable", '
                             '"severity": "critical", "quote": "в течение минуты после получения события", '
                             '"problem": "Не задан перцентиль и способ замера.", "recommendation": "Указать p95 ≤ 60 с."}]}' % i)
            return '```json\n{"results": [%s]}\n```' % ", ".join(items)
        if "найди ПРОТИВОРЕЧИЯ" in user:
            return """{"findings": [{"criterion": "consistent", "severity": "critical", "requirement_ids": ["R-01"],
              "quotes": ["| **REST type** | GET |", "Сохранение порога"], "problem": "Сохранение через GET.",
              "recommendation": "Использовать PUT."}]}"""
        if "оцени набор требований ЦЕЛИКОМ" in user:
            return """{"assessment": {"complete": "violation", "ranked": "violation"}, "findings": [
              {"criterion": "ranked", "severity": "minor", "requirement_ids": [], "quotes": ["Функциональные требования"],
               "problem": "Нет приоритетов.", "recommendation": "Добавить MoSCoW."}],
              "coverage": [{"requirement_id": "R-01", "covered_by_acceptance": false, "comment": "нет граничных"}]}"""
        if "сформулируй итог ревью" in user:
            return """{"verdict": "Готов", "can_start_development": true, "can_start_testing": true,
              "rationale": "Всё хорошо", "priorities": [{"action": "Исправить GET", "why": "ошибка", "refs": ["D-04", "D-99"]}]}"""
        raise AssertionError("неожиданный промпт")


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.doc = loader.load(SAMPLE)

    def test_parse_json_variants(self):
        self.assertEqual(parse_json('```json\n{"a": 1,}\n```'), {"a": 1})
        self.assertEqual(parse_json('Вот ответ: {"a": [1, 2,]} спасибо'), {"a": [1, 2]})

    def test_quote_location(self):
        qi = QuoteIndex(self.doc)
        ls, _, exact = qi.locate("Держатель активной карты KZT задаёт целый порог")
        self.assertTrue(exact)
        self.assertIn("Ф-1", self.doc.line(ls).text)
        # таблица: цитата без вертикальных черт и звёздочек
        ls, _, exact = qi.locate("REST type GET")
        self.assertTrue(exact)
        self.assertIn("GET", self.doc.line(ls).text)
        # «ё»/«е» и кавычки
        ls, _, exact = qi.locate('поле "Порог, ₸"')
        self.assertTrue(exact)
        _, _, exact = qi.locate("этого текста в документе точно нет совсем")
        self.assertFalse(exact)

    def test_rules(self):
        hits = rules.run(self.doc)
        msgs = " ".join(h.message for h in hits)
        self.assertIn("Да / Нет", msgs)
        self.assertTrue(any(h.rule == "vague" and "минуты" in h.match for h in hits))

    def test_pipeline_and_report(self):
        llm = FakeLLM()
        res = pipeline.run(self.doc, llm, batch_size=2)
        self.assertEqual(len(res["requirements"]), 3)
        self.assertEqual(res["requirements"][0]["id"], "R-01")
        self.assertTrue(all(r["quote_verified"] for r in res["requirements"]))
        # итоговый предохранитель: модель сказала «готов», но есть критичные
        v = res["verdict"]
        self.assertFalse(v["can_start_development"])
        self.assertIn("override_note", v)
        self.assertNotIn("D-99", v["priorities"][0]["refs"])
        md = report.render(self.doc, res, [("Модель", "fake")])
        for section in ["Паспорт прогона", "Как агент нарезал требования", "Проверка каждого требования",
                        "Проверка всего набора", "Сводка", "Итог", "Критичные дефекты"]:
            self.assertIn(section, md)
        self.assertIn("строка", md)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "r.md")
            with open(p, "w", encoding="utf-8") as f:
                f.write(md)
            self.assertGreater(os.path.getsize(p), 1000)


if __name__ == "__main__":
    unittest.main()
