"""Доменные модели интеграционного слоя банк -> 1С.

Все суммы -- Decimal (никаких float в деньгах).
Сериализация в JSON идёт через to_json_dict(), где Decimal -> str, date -> ISO.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Optional


class Light(str, Enum):
    """Светофор разноски."""

    GREEN = "green"  # правило сработало уверенно -> пишем в 1С
    YELLOW = "yellow"  # не хватает данных -> запрос на уточнение
    RED = "red"  # нужно суждение -> очередь исключений


class Action(str, Enum):
    """Что фактически произошло с платежом в конце конвейера."""

    CREATED = "created"  # документ создан в 1С
    DUPLICATE_SKIPPED = "duplicate_skipped"  # уже был -> повтор отсечён
    CLARIFICATION = "clarification"  # ушёл человеку с конкретным вопросом
    EXCEPTION = "exception"  # ушёл в очередь исключений
    ERROR = "error"  # техническая ошибка обмена


class Direction(str, Enum):
    IN = "in"  # поступление на наш счёт
    OUT = "out"  # списание с нашего счёта


@dataclass(frozen=True)
class Payment:
    """Одна операция из банковской выписки (синтетической)."""

    number: str
    date: _dt.date
    amount: Decimal
    direction: Direction
    purpose: str
    payer_name: str
    payer_inn: str
    payer_account: str
    payee_name: str
    payee_inn: str
    payee_account: str
    currency: str = "RUB"
    vat_hint: Optional[str] = None  # текст про НДС, если банк его выделил

    @property
    def counterparty_name(self) -> str:
        return self.payer_name if self.direction is Direction.IN else self.payee_name

    @property
    def counterparty_inn(self) -> str:
        return self.payer_inn if self.direction is Direction.IN else self.payee_inn

    @property
    def own_account(self) -> str:
        return self.payee_account if self.direction is Direction.IN else self.payer_account

    def to_json_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["date"] = self.date.isoformat()
        d["amount"] = str(self.amount)
        d["direction"] = self.direction.value
        return d


@dataclass
class CounterpartyMatch:
    """Результат сопоставления контрагента со справочником 1С."""

    ref_key: Optional[str]
    name: Optional[str]
    inn: Optional[str]
    method: str  # inn | name_exact | name_fuzzy | none
    score: float  # 1.0 для ИНН, 0..1 для нечёткого совпадения
    candidates: list[str] = field(default_factory=list)


@dataclass
class Decision:
    """Решение движка правил по одному платежу."""

    op_key: str
    light: Light
    cashflow_item: Optional[str]
    counterparty: CounterpartyMatch
    source: str  # rules | llm | none
    confidence: float
    reasons: list[str] = field(default_factory=list)
    question: Optional[str] = None  # чем именно должен помочь человек (для жёлтых)

    def to_json_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["light"] = self.light.value
        return d


@dataclass
class Outcome:
    """Итог обработки одного платежа: решение + что сделали в 1С."""

    payment: Payment
    decision: Decision
    action: Action
    doc_ref: Optional[str] = None
    doc_number: Optional[str] = None
    elapsed_ms: float = 0.0
    error: Optional[str] = None

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "payment": self.payment.to_json_dict(),
            "decision": self.decision.to_json_dict(),
            "action": self.action.value,
            "doc_ref": self.doc_ref,
            "doc_number": self.doc_number,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "error": self.error,
        }
