"""Движок правил разноски и светофор.

Правила -- декларативные (config/rules.yml), код правил не знает.
LLM здесь не вызывается: движок возвращает жёлтый/красный, а решение
"звать ли модель" принимает конвейер (pipeline.py). Так правила остаются
детерминированными и тестируемыми без сети.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from .idempotency import operation_key
from .models import CounterpartyMatch, Decision, Direction, Light, Payment

_LEGAL_FORMS = re.compile(
    r"\b(ООО|ОАО|ЗАО|ПАО|АО|ИП|НКО|ГУП|МУП|ФГУП|LLC|LTD)\b\.?", re.IGNORECASE
)
_INN_PREFIX = re.compile(r"^\s*ИНН\s*\d{10,12}\s*(КПП\s*\d{9})?\s*", re.IGNORECASE)
_PUNCT = re.compile(r"[\"'«»„“”`.,()\-–—/\\]+")
_SPACES = re.compile(r"\s+")


def normalize_name(name: str) -> str:
    """Приводит наименование контрагента к сравнимому виду.

    'ИНН 7701234567 ООО "Ромашка"' -> 'РОМАШКА'
    """
    text = _INN_PREFIX.sub("", name or "")
    text = _LEGAL_FORMS.sub(" ", text)
    text = _PUNCT.sub(" ", text)
    return _SPACES.sub(" ", text).strip().upper()


@dataclass
class Counterparty:
    """Строка справочника контрагентов, как её отдал 1С."""

    ref_key: str
    name: str
    inn: str

    @property
    def norm(self) -> str:
        return normalize_name(self.name)


@dataclass
class Rule:
    item: str
    confidence: float
    direction: Optional[Direction] = None
    purpose_regex: Optional[re.Pattern[str]] = None
    counterparty_inn: Optional[str] = None
    amount_min: Optional[Decimal] = None
    amount_max: Optional[Decimal] = None
    name: str = ""

    def matches(self, payment: Payment) -> bool:
        if self.direction and payment.direction is not self.direction:
            return False
        if self.counterparty_inn and payment.counterparty_inn != self.counterparty_inn:
            return False
        if self.amount_min is not None and payment.amount < self.amount_min:
            return False
        if self.amount_max is not None and payment.amount > self.amount_max:
            return False
        if self.purpose_regex and not self.purpose_regex.search(payment.purpose):
            return False
        return True


@dataclass
class RuleSet:
    cashflow_items: list[str]
    rules: list[Rule]
    name_accept: float
    name_ambiguous_delta: float
    llm_accept: float
    max_amount_auto: Optional[Decimal]

    @classmethod
    def load(cls, path: Path) -> "RuleSet":
        raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
        thresholds = raw.get("thresholds", {})
        rules: list[Rule] = []
        for item in raw.get("rules", []):
            match = item.get("match", {})
            rules.append(
                Rule(
                    item=item["item"],
                    confidence=float(item.get("confidence", 0.9)),
                    name=item.get("name", ""),
                    direction=Direction(match["direction"]) if match.get("direction") else None,
                    purpose_regex=(
                        re.compile(match["purpose_regex"], re.IGNORECASE)
                        if match.get("purpose_regex")
                        else None
                    ),
                    counterparty_inn=match.get("counterparty_inn"),
                    amount_min=Decimal(str(match["amount_min"])) if "amount_min" in match else None,
                    amount_max=Decimal(str(match["amount_max"])) if "amount_max" in match else None,
                )
            )
        cashflow_items = list(raw.get("cashflow_items", []))
        unknown = {r.item for r in rules} - set(cashflow_items)
        if unknown:
            raise ValueError(
                "правила ссылаются на статьи ДДС, которых нет в cashflow_items: "
                + ", ".join(sorted(unknown))
            )
        max_auto = thresholds.get("max_amount_auto")
        return cls(
            cashflow_items=cashflow_items,
            rules=rules,
            name_accept=float(thresholds.get("name_accept", 0.90)),
            name_ambiguous_delta=float(thresholds.get("name_ambiguous_delta", 0.05)),
            llm_accept=float(thresholds.get("llm_accept", 0.75)),
            max_amount_auto=Decimal(str(max_auto)) if max_auto is not None else None,
        )


def match_counterparty(
    payment: Payment, catalog: Iterable[Counterparty], ruleset: RuleSet
) -> CounterpartyMatch:
    """Сопоставление контрагента: сначала ИНН, потом наименование."""
    catalog = list(catalog)
    inn = (payment.counterparty_inn or "").strip()
    if inn:
        by_inn = [c for c in catalog if c.inn.strip() == inn]
        if len(by_inn) == 1:
            c = by_inn[0]
            return CounterpartyMatch(c.ref_key, c.name, c.inn, "inn", 1.0)
        if len(by_inn) > 1:
            return CounterpartyMatch(
                None, None, inn, "none", 0.0, [c.name for c in by_inn]
            )

    target = normalize_name(payment.counterparty_name)
    if not target:
        return CounterpartyMatch(None, None, inn or None, "none", 0.0)

    scored = sorted(
        ((SequenceMatcher(None, target, c.norm).ratio(), c) for c in catalog),
        key=lambda pair: pair[0],
        reverse=True,
    )
    if not scored or scored[0][0] < ruleset.name_accept:
        return CounterpartyMatch(
            None,
            None,
            inn or None,
            "none",
            scored[0][0] if scored else 0.0,
            [c.name for score, c in scored[:3] if score >= 0.6],
        )
    best_score, best = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    # Точное совпадение имени НЕ спасает, если рядом в справочнике лежит почти
    # такой же контрагент ("Строймонтаж" и "Строй-Монтаж"): без ИНН выбор между
    # ними -- суждение человека, а не работа алгоритма.
    if best_score - runner_up < ruleset.name_ambiguous_delta:
        return CounterpartyMatch(
            None,
            None,
            inn or None,
            "none",
            best_score,
            [c.name for _, c in scored[:3]],
        )
    method = "name_exact" if best.norm == target else "name_fuzzy"
    return CounterpartyMatch(best.ref_key, best.name, best.inn, method, best_score)


def decide(
    payment: Payment,
    catalog: Iterable[Counterparty],
    ruleset: RuleSet,
    today: Optional[_dt.date] = None,
) -> Decision:
    """Главная функция движка: платёж -> цвет + статья + причина."""
    today = today or _dt.date.today()
    op_key = operation_key(payment)
    reasons: list[str] = []

    match = match_counterparty(payment, catalog, ruleset)

    # --- жёсткие стопы: сюда правила не лезут, это сразу человек ---
    if payment.amount <= 0:
        return Decision(op_key, Light.RED, None, match, "none", 0.0,
                        ["сумма <= 0, операция не разносится автоматически"])
    if payment.currency != "RUB":
        return Decision(op_key, Light.RED, None, match, "none", 0.0,
                        [f"валюта {payment.currency}: курс и счёт учёта требуют суждения"])
    if payment.date > today:
        return Decision(op_key, Light.RED, None, match, "none", 0.0,
                        [f"дата платежа {payment.date.isoformat()} в будущем"])
    if not payment.purpose.strip():
        return Decision(op_key, Light.YELLOW, None, match, "none", 0.0,
                        ["пустое назначение платежа"],
                        question="Банк прислал платёж без назначения. Какая статья ДДС?")

    # --- контрагент ---
    if match.ref_key is None:
        if match.candidates:
            reasons.append("несколько похожих контрагентов: " + ", ".join(match.candidates))
            return Decision(op_key, Light.RED, None, match, "none", 0.0, reasons)
        reasons.append(
            f"контрагент не найден в 1С (ИНН {payment.counterparty_inn or '—'}, "
            f"«{payment.counterparty_name}»)"
        )
        return Decision(
            op_key, Light.YELLOW, None, match, "none", 0.0, reasons,
            question=(
                f"Контрагента «{payment.counterparty_name}» "
                f"(ИНН {payment.counterparty_inn or 'не указан'}) нет в справочнике. "
                "Создать нового или указать существующего?"
            ),
        )
    reasons.append(f"контрагент сопоставлен по {match.method} (score {match.score:.2f})")

    # --- статья ДДС по правилам ---
    for rule in ruleset.rules:
        if rule.matches(payment):
            reasons.append(f"сработало правило «{rule.name or rule.item}»")
            if ruleset.max_amount_auto is not None and payment.amount > ruleset.max_amount_auto:
                reasons.append(
                    f"сумма {payment.amount} выше порога автопроведения "
                    f"{ruleset.max_amount_auto} -- нужна виза человека"
                )
                return Decision(op_key, Light.RED, rule.item, match, "rules",
                                rule.confidence, reasons)
            return Decision(op_key, Light.GREEN, rule.item, match, "rules",
                            rule.confidence, reasons)

    reasons.append("ни одно правило не подошло к назначению платежа")
    return Decision(op_key, Light.YELLOW, None, match, "none", 0.0, reasons,
                    question=f"Какая статья ДДС для платежа: «{payment.purpose}»?")
