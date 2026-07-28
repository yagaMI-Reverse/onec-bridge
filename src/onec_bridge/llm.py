"""LLM только там, где правила бессильны.

Модель отвечает на один узкий вопрос: какая статья ДДС у платежа с непонятным
назначением. Всё остальное (контрагент, суммы, идемпотентность, запись в 1С)
делает код -- модель к 1С не подключена и записывать ничего не может.

Ответ модели проходит три проверки кодом, и любая непройденная = красный:
  1. статья входит в разрешённый список из rules.yml (не выдумана);
  2. уверенность -- число 0..1 и не ниже порога llm_accept;
  3. цитата (evidence) реально встречается в назначении платежа -- защита от
     ответа "по мотивам", когда модель придумывает обоснование.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol

from .models import Payment

_SPACES = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _SPACES.sub(" ", (text or "").strip().lower())


@dataclass
class Classification:
    """Результат классификации после проверок кодом."""

    item: Optional[str]
    confidence: float
    evidence: str
    accepted: bool
    reason: str
    raw: Optional[str] = None


class Classifier(Protocol):
    def classify(self, payment: Payment, allowed_items: list[str]) -> Classification: ...


def validate(
    data: dict, payment: Payment, allowed_items: list[str], threshold: float, raw: str = ""
) -> Classification:
    """Проверка ответа модели. Никакого доверия на слово."""
    item = (data.get("item") or "").strip()
    evidence = (data.get("evidence") or "").strip()
    try:
        confidence = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        return Classification(None, 0.0, evidence, False, "уверенность не число", raw)

    if item not in allowed_items:
        return Classification(
            None, confidence, evidence, False,
            f"модель вернула статью вне справочника: {item!r}", raw,
        )
    if not 0.0 <= confidence <= 1.0:
        return Classification(None, 0.0, evidence, False,
                              f"уверенность вне диапазона 0..1: {confidence}", raw)
    if not evidence or _norm(evidence) not in _norm(payment.purpose):
        return Classification(
            item, confidence, evidence, False,
            "цитата модели не найдена в назначении платежа (обоснование выдумано)", raw,
        )
    if confidence < threshold:
        return Classification(
            item, confidence, evidence, False,
            f"уверенность {confidence:.2f} ниже порога {threshold:.2f}", raw,
        )
    return Classification(item, confidence, evidence, True, "принято", raw)


PROMPT = """Ты помогаешь бухгалтеру разнести банковский платёж по статье движения денежных средств.

Платёж:
- направление: {direction}
- сумма: {amount} RUB
- контрагент: {counterparty}
- назначение платежа: "{purpose}"

Разрешённые статьи (выбери РОВНО ОДНУ из списка, придумывать свои нельзя):
{items}

Верни JSON: {{"item": "<статья из списка>", "confidence": <число 0..1>, "evidence": "<дословная цитата из назначения платежа, обосновывающая выбор>"}}

Требования:
- evidence -- подстрока назначения платежа СЛОВО В СЛОВО, без пересказа;
- если из назначения нельзя понять статью, поставь confidence ниже 0.5;
- никакого текста вне JSON.
"""


# Каскад моделей: первая -- основная, остальные подхватывают, когда основная
# отвечает 503 (перегрузка) или 429 (квота). Имена зафиксированы, а не "latest":
# замер точности должен быть воспроизводимым.
DEFAULT_MODELS = ["gemini-3.5-flash", "gemini-3.6-flash", "gemini-flash-latest"]
# gemini-2.0-flash из каскада убран намеренно: на бесплатном тарифе у него
# квота 0 запросов, то есть он всегда отвечает 429 и только зашумляет отчёт.
_RETRYABLE = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "overloaded")
_NEXT_MODEL = ("404", "NOT_FOUND", "PERMISSION_DENIED")


class GeminiClassifier:
    """Классификатор на Gemini. Ключ берётся из окружения, в репозиторий не кладётся."""

    def __init__(self, model: Optional[str] = None, api_key: Optional[str] = None,
                 threshold: float = 0.75, retries: int = 3, backoff: float = 2.0) -> None:
        from google import genai  # импорт внутри: без ключа модуль не нужен

        key = api_key or _read_api_key()
        if not key:
            raise RuntimeError(
                "нет GEMINI_API_KEY: положите ключ в переменную окружения или в .env"
            )
        self.client = genai.Client(api_key=key)
        env_models = os.environ.get("ONEC_BRIDGE_LLM_MODEL")
        if model:
            self.models = [model]
        elif env_models:
            self.models = [m.strip() for m in env_models.split(",") if m.strip()]
        else:
            self.models = list(DEFAULT_MODELS)
        self.model = self.models[0]
        self.threshold = threshold
        self.retries = retries
        self.backoff = backoff
        self.calls = 0
        self.model_used: Optional[str] = None

    def _generate(self, prompt: str) -> str:
        """Один ответ модели с ретраями и переходом на следующую модель каскада."""
        last_error = "нет доступных моделей"
        for model_name in self.models:
            for attempt in range(1, self.retries + 1):
                try:
                    response = self.client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config={"response_mime_type": "application/json", "temperature": 0.0},
                    )
                    self.model_used = model_name
                    return (response.text or "").strip()
                except Exception as exc:
                    last_error = f"{model_name}: {exc}"
                    text = str(exc)
                    if any(marker in text for marker in _NEXT_MODEL):
                        break  # модель недоступна для этого ключа -- берём следующую
                    if any(marker in text for marker in _RETRYABLE) and attempt < self.retries:
                        time.sleep(self.backoff * attempt)
                        continue
                    break
        raise RuntimeError(last_error)

    def classify(self, payment: Payment, allowed_items: list[str]) -> Classification:
        prompt = PROMPT.format(
            direction="поступление на наш счёт" if payment.direction.value == "in" else "списание с нашего счёта",
            amount=payment.amount,
            counterparty=payment.counterparty_name,
            purpose=payment.purpose,
            items="\n".join(f"- {i}" for i in allowed_items),
        )
        self.calls += 1
        raw = ""
        try:
            raw = self._generate(prompt)
            data = json.loads(raw)
        except json.JSONDecodeError:
            return Classification(None, 0.0, "", False, "модель вернула не JSON", raw)
        except Exception as exc:  # квоты, сеть, блокировки -- всё в красный
            return Classification(None, 0.0, "", False, f"ошибка вызова модели: {exc}")
        return validate(data, payment, allowed_items, self.threshold, raw)


class DisabledClassifier:
    """Заглушка для прогонов без LLM (--no-llm) и для тестов."""

    calls = 0

    def classify(self, payment: Payment, allowed_items: list[str]) -> Classification:
        return Classification(None, 0.0, "", False, "LLM отключён (--no-llm)")


def _read_api_key() -> Optional[str]:
    """Ключ: окружение -> .env рядом с проектом -> .env на пару уровней выше.

    Подъём вверх нужен, потому что общий .env часто лежит не в репозитории,
    а в родительском каталоге с проектами -- и дублировать секрет по репозиториям
    хуже, чем поискать его на уровень выше.
    """
    if key := os.environ.get("GEMINI_API_KEY"):
        return key
    roots = [Path.cwd(), Path(__file__).resolve().parents[2]]
    seen: set[Path] = set()
    for root in roots:
        for candidate in [root, *root.parents[:2]]:
            env_file = candidate / ".env"
            if env_file in seen or not env_file.exists():
                seen.add(env_file)
                continue
            seen.add(env_file)
            # utf-8-sig: PowerShell (Set-Content -Encoding UTF8) пишет BOM, и без
            # этого первая строка файла начинается с невидимого ﻿, из-за чего
            # имя переменной не совпадает ни с чем.
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                if line.strip().startswith("GEMINI_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None
