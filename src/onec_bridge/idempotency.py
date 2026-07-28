"""Ключ операции: делает повторную обработку той же выписки безопасной.

Ключ считается ТОЛЬКО от данных самой банковской операции и не зависит от
порядка строк в файле, от кодировки и от того, каким парсером выписка прочитана.

В 1С ключ кладётся в строковый реквизит документа (см. odata.OneCConfig.op_key_field).
Перед созданием документа слой спрашивает 1С: "есть документ с таким ключом?" --
и это единственный источник правды. Локальный кэш (ledger.py) -- только быстрый путь.
"""

from __future__ import annotations

import hashlib
import re
from decimal import Decimal

from .models import Payment

_SPACES = re.compile(r"\s+")


def _norm_amount(amount: Decimal) -> str:
    """1234.5 и 1234.50 -- одна и та же сумма."""
    return f"{amount.quantize(Decimal('0.01')):f}"


def _norm_str(value: str) -> str:
    return _SPACES.sub(" ", (value or "").strip()).upper()


def operation_key(payment: Payment) -> str:
    """Естественный ключ банковской операции.

    Состав: наш счёт | направление | номер | дата | сумма | ИНН контрагента.

    Назначение платежа в ключ НЕ входит: банк может прислать его с другим
    переносом строк при повторной выгрузке, а операция та же.
    """
    parts = [
        _norm_str(payment.own_account),
        payment.direction.value,
        _norm_str(payment.number),
        payment.date.isoformat(),
        _norm_amount(payment.amount),
        _norm_str(payment.counterparty_inn),
    ]
    raw = "|".join(parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]
