"""Чтение документа требований: PDF, DOCX, Markdown, TXT, HTML."""

import html
import os
import re
from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class Line:
    no: int            # сквозной номер строки (с 1)
    text: str
    page: Optional[int] = None  # номер страницы для PDF


@dataclass
class Document:
    path: str
    name: str
    fmt: str
    lines: List[Line] = field(default_factory=list)

    @property
    def text(self):
        return "\n".join(l.text for l in self.lines)

    def numbered(self, start=1, end=None):
        """Текст с номерами строк для передачи модели."""
        out = []
        for l in self.lines:
            if l.no < start or (end is not None and l.no > end):
                continue
            prefix = "L{}".format(l.no)
            if l.page is not None:
                prefix += "/p{}".format(l.page)
            out.append("{}: {}".format(prefix, l.text))
        return "\n".join(out)

    def location(self, line_start, line_end=None):
        if line_start is None:
            return "место не определено"
        a = self.line(line_start)
        page = " (стр. {})".format(a.page) if a and a.page else ""
        if line_end and line_end != line_start:
            return "строки {}–{}{}".format(line_start, line_end, page)
        return "строка {}{}".format(line_start, page)

    def line(self, no):
        if 1 <= no <= len(self.lines):
            return self.lines[no - 1]
        return None


SUPPORTED = (".pdf", ".docx", ".md", ".markdown", ".txt", ".html", ".htm")


def load(path):
    ext = os.path.splitext(path)[1].lower()
    if ext not in SUPPORTED:
        raise ValueError("Формат {} не поддерживается. Поддерживаются: {}".format(ext, ", ".join(SUPPORTED)))
    if ext == ".pdf":
        raw = _read_pdf(path)
    elif ext == ".docx":
        raw = _read_docx(path)
    elif ext in (".html", ".htm"):
        raw = [(t, None) for t in _read_html(path).splitlines()]
    else:
        with open(path, encoding="utf-8-sig") as f:
            raw = [(t, None) for t in f.read().splitlines()]

    lines = []
    for text, page in raw:
        text = text.replace(" ", " ").rstrip()
        lines.append(Line(no=len(lines) + 1, text=text, page=page))
    if not any(l.text.strip() for l in lines):
        raise ValueError("Документ пуст или текст не извлечён (возможно, скан без текстового слоя): " + path)
    return Document(path=path, name=os.path.basename(path), fmt=ext.lstrip("."), lines=lines)


def _read_pdf(path):
    from pypdf import PdfReader

    reader = PdfReader(path)
    out = []
    for i, page in enumerate(reader.pages, start=1):
        # обычный режим: layout-режим на части PDF склеивает слова без пробелов
        text = page.extract_text() or ""
        for t in text.splitlines():
            t = re.sub(r"[ \t]{3,}", "  ", t).strip()
            out.append((t, i))
    return out


def _read_docx(path):
    try:
        import docx  # python-docx
    except ImportError:
        raise RuntimeError("Для DOCX установите python-docx: pip install python-docx")
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(path)
    out = []
    body = d.element.body
    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            p = Paragraph(child, d)
            style = (p.style.name or "").lower() if p.style is not None else ""
            text = p.text
            m = re.search(r"heading (\d)", style) or re.search(r"заголовок (\d)", style)
            if m and text.strip():
                text = "#" * int(m.group(1)) + " " + text
            elif "list" in style and text.strip():
                text = "* " + text
            out.append((text, None))
        elif child.tag == qn("w:tbl"):
            t = Table(child, d)
            for row in t.rows:
                cells = []
                prev = None
                for c in row.cells:
                    if c._tc is prev:  # объединённые ячейки
                        continue
                    prev = c._tc
                    cells.append(c.text.replace("\n", " ").strip())
                out.append(("| " + " | ".join(cells) + " |", None))
            out.append(("", None))
    return out


def _read_html(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        s = f.read()
    s = re.sub(r"(?is)<(script|style).*?</\1>", "", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h\d)>", "\n", s)
    s = re.sub(r"(?i)</t[dh]>", " | ", s)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s)
