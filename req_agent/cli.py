"""Командная строка: python -m req_agent <файл требований> <файл отчёта>"""

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys

from . import __version__, loader, pipeline, report
from .llm import LLMError, from_env, log

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def agent_version():
    try:
        out = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"], cwd=ROOT,
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return "{} (git {})".format(__version__, out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return "{} (без git-коммита)".format(__version__)


def _rel(path):
    try:
        r = os.path.relpath(path)
        return path if r.startswith("..") else r
    except ValueError:
        return path


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="python -m req_agent",
        description="ИИ-агент статической проверки документа требований (ISO/IEC/IEEE 29148, IEEE 830).")
    p.add_argument("input", help="путь к документу требований (.pdf, .docx, .md, .txt, .html)")
    p.add_argument("output", nargs="?", default="reports/report.md",
                   help="путь к файлу отчёта (.md); рядом пишется .json с сырыми результатами")
    p.add_argument("--provider", help="gemini | openai | anthropic | openrouter | ollama (по умолчанию — из .env)")
    p.add_argument("--model", help="имя модели (по умолчанию — из .env)")
    p.add_argument("--batch-size", type=int, default=int(os.environ.get("BATCH_SIZE", "4")),
                   help="сколько требований проверять за один запрос к модели (по умолчанию 4)")
    p.add_argument("--env", default=os.path.join(ROOT, ".env"), help="путь к .env (по умолчанию ./.env)")
    args = p.parse_args(argv)

    try:
        from dotenv import load_dotenv
        load_dotenv(args.env)
        load_dotenv()  # .env в текущей папке, если запуск не из корня
    except ImportError:
        pass

    try:
        doc = loader.load(args.input)
        llm = from_env(args.provider, args.model)
    except (ValueError, RuntimeError, LLMError, OSError) as e:
        log("Ошибка: {}".format(e))
        return 2

    log("Документ: {} ({} строк, {})".format(doc.name, len(doc.lines), doc.fmt))
    started = dt.datetime.now().astimezone()
    try:
        res = pipeline.run(doc, llm, batch_size=max(1, args.batch_size))
    except LLMError as e:
        log("Ошибка обращения к модели: {}".format(e))
        return 3

    passport = [
        ("Документ", res["document"]["title"]),
        ("Файл", "{} ({}, {} строк)".format(doc.name, doc.fmt.upper(), len(doc.lines))),
        ("SHA-256 файла", sha256(args.input)),
        ("Дата и время прогона", started.strftime("%Y-%m-%d %H:%M:%S %Z (UTC%z)")),
        ("Модель", "{} (провайдер: {}){}".format(
            llm.model, llm.provider,
            "; из-за перегрузки основной модели отвечали: " + ", ".join(llm.models_used)
            if len(llm.models_used) > 1 else "")),
        ("Версия агента", agent_version()),
        ("Обращений к модели", str(llm.calls)),
        ("Длительность", "{} с".format(res["duration_sec"])),
        ("Температура модели", str(llm.temperature)),
        ("Команда запуска", "python -m req_agent {} {}".format(_rel(args.input), _rel(args.output))),
    ]
    res["passport"] = dict(passport)

    out_dir = os.path.dirname(os.path.abspath(args.output))
    os.makedirs(out_dir, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(report.render(doc, res, passport))
    json_path = os.path.splitext(args.output)[0] + ".json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)

    v = res["verdict"]
    log("\nГотово. Требований: {}, замечаний: {} (критичных: {}). Вердикт: {}".format(
        len(res["requirements"]), len(res["findings"]), v["counts"]["critical"], v["verdict"]))
    log("Отчёт: {}\nДанные: {}".format(args.output, json_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
