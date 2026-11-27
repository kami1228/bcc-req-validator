"""Привязка цитат из ответа модели к строкам документа.

Модель обязана цитировать документ дословно. Здесь мы проверяем это и находим номер строки,
чтобы каждое замечание в отчёте ссылалось на конкретное место. Цитаты, которых нет в документе,
помечаются как непроверенные (защита от галлюцинаций).
"""

import difflib
import re

_TRANS = str.maketrans({
    "ё": "е", "Ё": "е", "«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "'": '"', "’": '"',
    "—": "-", "–": "-", "−": "-", " ": " ", " ": " ", " ": " ",
})


def _norm_char_stream(text):
    """Возвращает нормализованную строку и карту «позиция → индекс исходного символа»."""
    out = []
    idx = []
    prev_space = True
    for i, ch in enumerate(text.translate(_TRANS)):
        if ch in "*`|#>_\\":
            ch = " "
        if ch.isspace():
            if prev_space:
                continue
            out.append(" ")
            idx.append(i)
            prev_space = True
            continue
        out.append(ch.lower())
        idx.append(i)
        prev_space = False
    return "".join(out), idx


def normalize(s):
    return _norm_char_stream(s)[0].strip()


class QuoteIndex:
    def __init__(self, doc):
        self.doc = doc
        full = doc.text
        # карта «символ исходного текста → номер строки»
        self._line_of = []
        for l in doc.lines:
            self._line_of.extend([l.no] * (len(l.text) + 1))
        self.norm, self._idx = _norm_char_stream(full)
        # вариант без пробелов: PDF часто переносит строки посреди слова
        self._ns_pos = [i for i, ch in enumerate(self.norm) if ch != " "]
        self.nospace = "".join(self.norm[i] for i in self._ns_pos)

    def _line(self, norm_pos):
        if not self._idx:
            return None
        norm_pos = max(0, min(norm_pos, len(self._idx) - 1))
        src = self._idx[norm_pos]
        return self._line_of[min(src, len(self._line_of) - 1)]

    def locate(self, quote, hint_start=None, hint_end=None):
        """Ищет цитату. Возвращает (line_start, line_end, exact: bool) или (None, None, False)."""
        if not quote:
            return None, None, False
        q = normalize(quote)
        q = re.sub(r"^l\d+(/p\d+)?:\s*", "", q)  # модель иногда копирует префикс строки
        q = q.strip(' ."')
        if len(q) < 3:
            return None, None, False

        pos = self._find_best(q, hint_start)
        if pos is not None:
            return self._line(pos), self._line(pos + len(q) - 1), True

        qn = q.replace(" ", "")
        k = self.nospace.find(qn) if len(qn) >= 8 else -1
        if k != -1:
            return self._line(self._ns_pos[k]), self._line(self._ns_pos[k + len(qn) - 1]), True

        # цитата с многоточием — ищем самый длинный фрагмент
        parts = [p.strip(' ."') for p in re.split(r"\.\.\.|…", q) if len(p.strip()) >= 8]
        if len(parts) > 1:
            found = [(self._find_best(p, hint_start), p) for p in parts]
            found = [(f, p) for f, p in found if f is not None]
            if found:
                first, last = min(found), max(found)
                return self._line(first[0]), self._line(last[0] + len(last[1]) - 1), True

        # нечёткий поиск: самый длинный общий фрагмент
        sm = difflib.SequenceMatcher(None, self.norm, q, autojunk=False)
        m = sm.find_longest_match(0, len(self.norm), 0, len(q))
        if m.size >= max(12, int(len(q) * 0.6)):
            return self._line(m.a), self._line(m.a + m.size - 1), False
        return None, None, False

    def _find_best(self, q, hint_start):
        positions = [m.start() for m in re.finditer(re.escape(q), self.norm)]
        if not positions:
            return None
        if hint_start and len(positions) > 1:
            return min(positions, key=lambda p: abs((self._line(p) or 0) - hint_start))
        return positions[0]
