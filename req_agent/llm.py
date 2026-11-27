"""Клиенты LLM: Gemini, OpenAI-совместимые (OpenAI, OpenRouter, Groq, Ollama, vLLM), Anthropic.

Все запросы идут через REST, без тяжёлых SDK. Каждый клиент умеет:
  * ограничивать частоту запросов (бесплатный тариф Gemini — ~10 запросов в минуту);
  * повторять запрос при 429/5xx с экспоненциальной задержкой;
  * возвращать разобранный JSON и повторять запрос, если модель вернула невалидный JSON.
"""

import json
import os
import re
import sys
import time

import requests


class LLMError(RuntimeError):
    pass


class OverloadedError(LLMError):
    """Модель перегружена или исчерпан лимит — можно переключиться на резервную."""


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def parse_json(text):
    """Достаёт JSON-объект из ответа модели (с учётом ```json-обёрток и мусора вокруг)."""
    if text is None:
        raise ValueError("пустой ответ")
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    start = t.find("{")
    end = t.rfind("}")
    if start != -1 and end > start:
        chunk = t[start:end + 1]
        try:
            return json.loads(chunk)
        except json.JSONDecodeError:
            # частая ошибка — висячие запятые
            return json.loads(re.sub(r",\s*([}\]])", r"\1", chunk))
    raise ValueError("в ответе нет JSON-объекта")


class BaseLLM:
    provider = "base"

    def __init__(self, model, temperature=0.1, max_output_tokens=32768, min_interval=0.0,
                 max_retries=6, timeout=300, fallback_models=None):
        self.model = model
        self.fallback_models = [m for m in (fallback_models or []) if m and m != model]
        self.models_used = []  # модели, которые реально ответили
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.timeout = timeout
        self.max_wait = float(os.environ.get("LLM_MAX_WAIT", "120"))
        self.calls = 0
        self._last = 0.0

    # --- публичный API -------------------------------------------------
    def complete_json(self, system, user, label=""):
        prompt = user
        last_err = None
        for attempt in range(3):
            text = self._call_with_fallback(system, prompt)
            try:
                data = parse_json(text)
                if not isinstance(data, dict):
                    raise ValueError("ожидался JSON-объект")
                return data
            except ValueError as e:
                last_err = e
                log("  ! {}: невалидный JSON ({}), повтор {}/2".format(label or "LLM", e, attempt + 1))
                prompt = (user + "\n\nВАЖНО: предыдущий ответ не был валидным JSON. "
                          "Верни ТОЛЬКО один JSON-объект по схеме, без пояснений и markdown.")
        raise LLMError("Модель не вернула валидный JSON: {}".format(last_err))

    def describe(self):
        s = "{} / {}".format(self.provider, self.model)
        if self.fallback_models:
            s += " (резерв: {})".format(", ".join(self.fallback_models))
        return s

    # --- внутреннее ----------------------------------------------------
    def _call_with_fallback(self, system, user):
        while True:
            try:
                return self._call(system, user)
            except OverloadedError as e:
                if not self.fallback_models:
                    raise
                old, self.model = self.model, self.fallback_models.pop(0)
                log("  ! модель {} недоступна ({}), переключаюсь на резервную {}".format(
                    old, str(e).split(":")[0], self.model))

    def _call(self, system, user):
        raise NotImplementedError

    def _throttle(self):
        wait = self.min_interval - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def _post(self, url, headers, body):
        delay = 5.0
        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                r = requests.post(url, headers=headers, json=body, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt >= self.max_retries:
                    raise LLMError("Сетевая ошибка: {}".format(e))
                log("  ! сетевая ошибка ({}), повтор через {:.0f} с".format(e, delay))
                time.sleep(delay)
                delay = min(delay * 2, 90)
                continue
            if r.status_code == 200:
                self.calls += 1
                if self.model not in self.models_used:
                    self.models_used.append(self.model)
                return r.json()
            # при наличии резервных моделей не ждём долго — переключаемся после 3 попыток
            limit = min(self.max_retries, 3) if self.fallback_models else self.max_retries
            if r.status_code in (408, 429, 500, 502, 503, 504, 529) and attempt < limit:
                wait = _retry_after(r) or delay
                if wait > self.max_wait:
                    # сервер просит ждать слишком долго (обычно исчерпан дневной лимит) — не ждём
                    raise OverloadedError("HTTP {} от {}: лимит исчерпан, сервер просит ждать {:.0f} с".format(
                        r.status_code, self.provider, wait))
                log("  ! HTTP {} от {}, повтор через {:.0f} с".format(r.status_code, self.provider, wait))
                time.sleep(wait)
                delay = min(delay * 2, 90)
                continue
            msg = "HTTP {} от {}: {}".format(r.status_code, self.provider, r.text[:800])
            if r.status_code in (429, 500, 502, 503, 504, 529) or (
                    r.status_code == 404 and "model" in r.text.lower()):
                raise OverloadedError(msg)
            raise LLMError(msg)
        raise LLMError("Превышено число повторов")


def _retry_after(r):
    h = r.headers.get("Retry-After")
    if h:
        try:
            return float(h) + 1
        except ValueError:
            pass
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', r.text or "")
    if m:
        return float(m.group(1)) + 1
    return None


class GeminiLLM(BaseLLM):
    provider = "gemini"

    def __init__(self, api_key, model, base_url=None, **kw):
        super().__init__(model, **kw)
        self.api_key = api_key
        self.base_url = (base_url or "https://generativelanguage.googleapis.com").rstrip("/")

    def _call(self, system, user):
        url = "{}/v1beta/models/{}:generateContent".format(self.base_url, self.model)
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": self.temperature,
                "maxOutputTokens": self.max_output_tokens,
                "responseMimeType": "application/json",
            },
        }
        data = self._post(url, {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}, body)
        cands = data.get("candidates") or []
        if not cands:
            raise LLMError("Gemini не вернул ответ: {}".format(json.dumps(data, ensure_ascii=False)[:500]))
        c = cands[0]
        parts = (c.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if c.get("finishReason") == "MAX_TOKENS":
            log("  ! Gemini: ответ обрезан по лимиту токенов (увеличьте LLM_MAX_OUTPUT_TOKENS или уменьшите BATCH_SIZE)")
        return text


class OpenAICompatLLM(BaseLLM):
    provider = "openai"

    def __init__(self, api_key, model, base_url=None, provider_name="openai", **kw):
        super().__init__(model, **kw)
        self.api_key = api_key
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        self.provider = provider_name
        self._json_mode = True
        self._send_temperature = True

    def _call(self, system, user):
        url = self.base_url + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        for _ in range(3):
            body = {
                "model": self.model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            }
            if self._send_temperature:
                body["temperature"] = self.temperature
            if self._json_mode:
                body["response_format"] = {"type": "json_object"}
            try:
                data = self._post(url, headers, body)
            except LLMError as e:
                msg = str(e)
                if "HTTP 400" in msg and "response_format" in msg and self._json_mode:
                    self._json_mode = False
                    continue
                if "HTTP 400" in msg and "temperature" in msg and self._send_temperature:
                    self._send_temperature = False
                    continue
                raise
            return data["choices"][0]["message"].get("content") or ""
        raise LLMError("Не удалось подобрать параметры запроса для OpenAI-совместимого API")


class AnthropicLLM(BaseLLM):
    provider = "anthropic"

    def __init__(self, api_key, model, base_url=None, **kw):
        super().__init__(model, **kw)
        self.api_key = api_key
        self.base_url = (base_url or "https://api.anthropic.com").rstrip("/")
        self._send_temperature = True

    def _call(self, system, user):
        url = self.base_url + "/v1/messages"
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        for _ in range(2):
            body = {
                "model": self.model,
                "max_tokens": min(self.max_output_tokens, 32000),
                "system": system,
                "messages": [{"role": "user", "content": user}],
            }
            if self._send_temperature:
                body["temperature"] = self.temperature
            try:
                data = self._post(url, headers, body)
            except LLMError as e:
                if "HTTP 400" in str(e) and "temperature" in str(e) and self._send_temperature:
                    self._send_temperature = False
                    continue
                raise
            return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        raise LLMError("Anthropic: не удалось выполнить запрос")


# резервные модели Gemini на случай перегрузки (503) или исчерпания лимита (429)
GEMINI_FALLBACKS = ("gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3-flash-preview")

DEFAULT_MODELS = {
    "gemini": "gemini-3.8-flash",
    "openai": "gpt-4.1-mini",
    "anthropic": "claude-sonnet-5-5",
    "ollama": "qwen2.5:14b",
    "openrouter": "google/gemini-2.5-flash",
}


def from_env(provider=None, model=None):
    """Создаёт клиент по переменным окружения (.env)."""
    env = os.environ
    provider = (provider or env.get("LLM_PROVIDER") or "").strip().lower()
    if not provider:
        if env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY"):
            provider = "gemini"
        elif env.get("OPENAI_API_KEY"):
            provider = "openai"
        elif env.get("ANTHROPIC_API_KEY"):
            provider = "anthropic"
        elif env.get("OPENROUTER_API_KEY"):
            provider = "openrouter"
        elif env.get("OLLAMA_BASE_URL") or env.get("OLLAMA_MODEL"):
            provider = "ollama"
        else:
            raise LLMError(
                "Не найден ключ LLM. Скопируйте .env.example в .env и укажите GEMINI_API_KEY "
                "(бесплатно: https://aistudio.google.com/apikey) или ключ другого провайдера.")

    common = dict(
        temperature=float(env.get("LLM_TEMPERATURE", "0.1")),
        max_output_tokens=int(env.get("LLM_MAX_OUTPUT_TOKENS", "32768")),
        timeout=int(env.get("LLM_TIMEOUT", "300")),
        fallback_models=[m.strip() for m in env.get("LLM_FALLBACK_MODELS", "").split(",") if m.strip()],
    )

    if provider == "gemini":
        key = env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY")
        if not key:
            raise LLMError("Не задан GEMINI_API_KEY")
        # бесплатный тариф: ~10 запросов/мин для flash — по умолчанию не чаще раза в 7 с
        common["min_interval"] = float(env.get("LLM_MIN_INTERVAL", "7"))
        if "LLM_FALLBACK_MODELS" not in env:
            common["fallback_models"] = list(GEMINI_FALLBACKS)
        return GeminiLLM(key, model or env.get("GEMINI_MODEL") or DEFAULT_MODELS["gemini"],
                         base_url=env.get("GEMINI_BASE_URL"), **common)
    if provider == "openai":
        key = env.get("OPENAI_API_KEY")
        if not key and not env.get("OPENAI_BASE_URL"):
            raise LLMError("Не задан OPENAI_API_KEY")
        common["min_interval"] = float(env.get("LLM_MIN_INTERVAL", "0"))
        return OpenAICompatLLM(key, model or env.get("OPENAI_MODEL") or DEFAULT_MODELS["openai"],
                               base_url=env.get("OPENAI_BASE_URL"), provider_name="openai", **common)
    if provider == "openrouter":
        key = env.get("OPENROUTER_API_KEY")
        if not key:
            raise LLMError("Не задан OPENROUTER_API_KEY")
        common["min_interval"] = float(env.get("LLM_MIN_INTERVAL", "3"))
        return OpenAICompatLLM(key, model or env.get("OPENROUTER_MODEL") or DEFAULT_MODELS["openrouter"],
                               base_url="https://openrouter.ai/api/v1", provider_name="openrouter", **common)
    if provider == "ollama":
        base = (env.get("OLLAMA_BASE_URL") or "http://localhost:11434").rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        common["min_interval"] = float(env.get("LLM_MIN_INTERVAL", "0"))
        common["timeout"] = int(env.get("LLM_TIMEOUT", "900"))
        return OpenAICompatLLM("ollama", model or env.get("OLLAMA_MODEL") or DEFAULT_MODELS["ollama"],
                               base_url=base, provider_name="ollama", **common)
    if provider == "anthropic":
        key = env.get("ANTHROPIC_API_KEY")
        if not key:
            raise LLMError("Не задан ANTHROPIC_API_KEY")
        common["min_interval"] = float(env.get("LLM_MIN_INTERVAL", "0"))
        return AnthropicLLM(key, model or env.get("ANTHROPIC_MODEL") or DEFAULT_MODELS["anthropic"],
                            base_url=env.get("ANTHROPIC_BASE_URL"), **common)
    raise LLMError("Неизвестный провайдер LLM_PROVIDER={}".format(provider))
