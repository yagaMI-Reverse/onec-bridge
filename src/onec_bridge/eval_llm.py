"""Замер точности LLM-классификатора на размеченном вручную наборе.

Считаются три разные величины, потому что "точность" тут неоднозначна:
  * coverage  -- доля платежей, где ответ модели прошёл проверки кодом;
  * accuracy_on_accepted -- точность среди принятых ответов (что реально попадёт в 1С);
  * accuracy_overall     -- доля правильных от всего набора (непринятые = неверные).

Размер выборки печатается всегда: маленькая выборка -- маленький вывод.
"""

from __future__ import annotations

import datetime as _dt
import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from .llm import Classifier, GeminiClassifier
from .models import Direction, Payment
from .rules import RuleSet


def _payment(row: dict[str, Any]) -> Payment:
    direction = Direction(row.get("direction", "in"))
    name = row.get("counterparty", 'ООО "Контрагент"')
    inn = row.get("inn", "7701234567")
    return Payment(
        number=str(row.get("number", "1")),
        date=_dt.date.fromisoformat(row.get("date", "2026-07-10")),
        amount=Decimal(str(row.get("amount", "10000.00"))),
        direction=direction,
        purpose=row["purpose"],
        payer_name=name if direction is Direction.IN else "ООО Синтетика-Тест",
        payer_inn=inn if direction is Direction.IN else "7700000000",
        payer_account="40702810900000099999",
        payee_name="ООО Синтетика-Тест" if direction is Direction.IN else name,
        payee_inn="7700000000" if direction is Direction.IN else inn,
        payee_account="40702810900000012345",
    )


def evaluate(
    gold_path: Path,
    ruleset: RuleSet,
    *,
    classifier: Optional[Classifier] = None,
    limit: Optional[int] = None,
    pause: float = 4.0,
) -> dict[str, Any]:
    rows = [
        json.loads(line)
        for line in gold_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("//")
    ]
    if limit:
        rows = rows[:limit]
    classifier = classifier or GeminiClassifier(threshold=ruleset.llm_accept)

    accepted = correct_accepted = correct_overall = 0
    errors: list[dict[str, Any]] = []
    api_errors: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if index and pause:
            time.sleep(pause)  # бесплатный тариф ограничен запросами в минуту
        payment = _payment(row)
        result = classifier.classify(payment, ruleset.cashflow_items)
        expected = row["expected_item"]
        if not result.accepted and result.reason.startswith("ошибка вызова модели"):
            # Модель не ответила по инфраструктурной причине (квота, 503).
            # Это НЕ ошибка классификации: такие строки исключаются из знаменателя,
            # иначе перегрузка сервера засчитывается модели как промах.
            api_errors.append({
                "purpose": payment.purpose, "expected": expected,
                "reason": result.reason.split(". {")[0],
            })
            continue
        if result.accepted:
            accepted += 1
            if result.item == expected:
                correct_accepted += 1
                correct_overall += 1
            else:
                errors.append({
                    "purpose": payment.purpose, "expected": expected,
                    "got": result.item, "confidence": result.confidence,
                    "kind": "wrong_item",
                })
        else:
            errors.append({
                "purpose": payment.purpose, "expected": expected,
                "got": result.item, "confidence": result.confidence,
                "kind": "rejected", "reason": result.reason,
            })

    n = len(rows)
    answered = n - len(api_errors)  # строки, по которым модель реально ответила
    return {
        "sample_size": n,
        "answered": answered,
        "not_asked_api_errors": len(api_errors),
        "gold_file": str(gold_path),
        "coverage": round(accepted / answered, 4) if answered else 0.0,
        "accuracy_on_accepted": round(correct_accepted / accepted, 4) if accepted else 0.0,
        "accuracy_overall": round(correct_overall / answered, 4) if answered else 0.0,
        "accepted": accepted,
        "correct": correct_accepted,
        "errors": errors,
        "api_errors": api_errors,
        "model": getattr(classifier, "model_used", None) or getattr(classifier, "model", "n/a"),
        "note": (
            "данные синтетические; эталонные метки проставлены вручную; "
            "строки с ошибкой вызова модели исключены из знаменателя и показаны отдельно"
        ),
    }
