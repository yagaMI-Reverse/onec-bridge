"""Замер точности LLM-классификатора на размеченном вручную наборе.

Считаются три разные величины, потому что "точность" тут неоднозначна:
  * coverage  -- доля платежей, где ответ модели прошёл проверки кодом;
  * accuracy_on_accepted -- точность среди принятых ответов (что попадёт в 1С);
  * accuracy_overall     -- доля правильных среди тех, где модель ответила.

Строки, где модель не ответила по инфраструктурной причине (429 квота, 503
перегрузка), исключаются из знаменателя и показываются отдельно: перегрузка
сервера не должна засчитываться модели ни как ошибка, ни как успех.

Замер накопительный. Бесплатный тариф отдаёт ограниченное число запросов в
сутки, поэтому результат пишется в файл (--out), а следующий запуск с тем же
файлом (--resume) переспрашивает только те строки, на которые ответа ещё нет.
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


def _load_previous(path: Optional[Path]) -> dict[str, dict[str, Any]]:
    """Ответы прошлых запусков: назначение платежа -> результат."""
    if not path or not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {a["purpose"]: a for a in data.get("answers", [])}


def evaluate(
    gold_path: Path,
    ruleset: RuleSet,
    *,
    classifier: Optional[Classifier] = None,
    limit: Optional[int] = None,
    pause: float = 4.0,
    resume_from: Optional[Path] = None,
) -> dict[str, Any]:
    rows = [
        json.loads(line)
        for line in gold_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("//")
    ]
    if limit:
        rows = rows[:limit]

    known = _load_previous(resume_from)
    pending = [r for r in rows if r["purpose"] not in known]
    if pending:
        classifier = classifier or GeminiClassifier(threshold=ruleset.llm_accept)

    answers: list[dict[str, Any]] = []
    api_errors: list[dict[str, Any]] = []

    for row in rows:
        if row["purpose"] in known:
            answers.append(known[row["purpose"]])
            continue
        if answers and pause:
            time.sleep(pause)  # бесплатный тариф ограничен запросами в минуту
        payment = _payment(row)
        result = classifier.classify(payment, ruleset.cashflow_items)  # type: ignore[union-attr]
        expected = row["expected_item"]
        if not result.accepted and result.reason.startswith("ошибка вызова модели"):
            api_errors.append({
                "purpose": payment.purpose,
                "expected": expected,
                "reason": result.reason.split(". {")[0],
            })
            continue
        answers.append({
            "purpose": payment.purpose,
            "expected": expected,
            "got": result.item,
            "accepted": result.accepted,
            "correct": bool(result.accepted and result.item == expected),
            "confidence": result.confidence,
            "reason": result.reason,
            "model": getattr(classifier, "model_used", None),
        })

    answered = len(answers)
    accepted = sum(1 for a in answers if a["accepted"])
    correct = sum(1 for a in answers if a["correct"])
    return {
        "sample_size": len(rows),
        "answered": answered,
        "not_asked_api_errors": len(api_errors),
        "gold_file": str(gold_path),
        "coverage": round(accepted / answered, 4) if answered else 0.0,
        "accuracy_on_accepted": round(correct / accepted, 4) if accepted else 0.0,
        "accuracy_overall": round(correct / answered, 4) if answered else 0.0,
        "accepted": accepted,
        "correct": correct,
        "errors": [a for a in answers if not a["correct"]],
        "api_errors": api_errors,
        "answers": answers,
        "note": (
            "данные синтетические; эталонные метки проставлены вручную; "
            "строки с ошибкой вызова модели исключены из знаменателя; "
            "замер накопительный между запусками"
        ),
    }
