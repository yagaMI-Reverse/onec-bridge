"""Генератор СИНТЕТИЧЕСКОЙ банковской выписки.

Никаких реальных выписок, ИНН, счетов и назначений платежей в проекте нет и быть
не должно. Реквизиты собраны из зарезервированных/вымышленных диапазонов, файл
подписан отправителем "СИНТЕТИКА (onec-bridge)".

Состав выписки задан явно (SPEC), чтобы в прогоне гарантированно встречались
все ветки светофора: чистые зелёные, ненайденный контрагент, непонятное
назначение, неоднозначное имя, превышение порога, брак данных.
"""

from __future__ import annotations

import datetime as _dt
import random
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterable

from .models import Direction, Payment

OWN_ACCOUNT = "40702810900000012345"
OWN_NAME = 'ООО "Синтетика-Тест"'
OWN_INN = "7700000000"

# Контрагенты разложены по ролям: плательщик за аренду не может быть налоговой,
# а банк не платит нам за услуги. Иначе выписка выглядит сгенерированной, и
# отчёт бухгалтеру нельзя показать.
CUSTOMERS = [
    ('ООО "Ромашка"', "7701234567"),
    ('ООО "Василёк"', "7702345678"),
]
SUPPLIERS = [
    ('АО "Северсталь-Логистика"', "7703456789"),
    ('ООО "Ромашка"', "7701234567"),
]
LANDLORD = ('ООО "Аренда Плюс"', "7705678901")
TELECOM = ('ПАО "Ростелеком"', "7706789012")
TAX = ("Межрайонная ИФНС №7", "7707890123")
BANK = ('АО "Тинькофф Банк"', "7708901234")
EMPLOYEE = ("ИП Кузнецов А.В.", "770412345678")

KNOWN = CUSTOMERS + SUPPLIERS[:1] + [LANDLORD, TELECOM, TAX, BANK, EMPLOYEE]

UNKNOWN = [
    ('ООО "Новый Партнёр"', "7799000111"),
    ('ООО "Дельта-Трейд"', "7799000222"),
    ("ИП Сидорова М.П.", "779900033344"),
]

CLEAR_IN = [
    "Оплата по счету №{n} от {d} за услуги, в т.ч. НДС 20% - {vat}",
    "Платеж по счету {n} от {d} за товар. НДС не облагается",
    "Оплата по счёту-договору {n} за услуги разработки",
]
# (шаблон назначения, кому платим) -- пара, а не случайная комбинация
CLEAR_OUT: list[tuple[str, tuple[str, str]]] = [
    ("Оплата по счету №{n} от {d} за материалы, в т.ч. НДС 20% - {vat}", SUPPLIERS[0]),
    ("Оплата по счету №{n} от {d} за товар по договору поставки", SUPPLIERS[0]),
    ("Арендная плата за офис по договору {n} за {month}", LANDLORD),
    ("Оплата услуг связи по договору {n} за {month}", TELECOM),
    ("Перечисление заработной платы за {month} по реестру {n}", EMPLOYEE),
    ("Единый налоговый платеж за {month}", TAX),
    ("Комиссия банка за расчетно-кассовое обслуживание за {month}", BANK),
    ("Выдача под отчет по заявлению {n}", EMPLOYEE),
]
VAGUE = [
    "Перечисление средств по договору {n}",
    "Оплата согласно акту {n} от {d}",
    "Взаиморасчеты по соглашению {n}",
    "Перевод средств. Основание: письмо {n}",
    "Оплата счета {n}",
]

MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль"]


@dataclass
class Spec:
    clean_in: int = 18
    clean_out: int = 17
    unknown_counterparty: int = 8
    vague_purpose: int = 7
    ambiguous_name: int = 4
    over_limit: int = 3
    broken: int = 3

    @property
    def total(self) -> int:
        return (
            self.clean_in + self.clean_out + self.unknown_counterparty + self.vague_purpose
            + self.ambiguous_name + self.over_limit + self.broken
        )


def _amount(rnd: random.Random, low: int, high: int) -> Decimal:
    return Decimal(rnd.randrange(low, high, 50)).quantize(Decimal("0.01"))


def generate(spec: Spec | None = None, *, seed: int = 20260728,
             start: _dt.date | None = None) -> list[Payment]:
    spec = spec or Spec()
    rnd = random.Random(seed)
    start = start or _dt.date(2026, 7, 1)
    payments: list[Payment] = []
    number = 400

    def add(direction: Direction, name: str, inn: str, purpose: str,
            amount: Decimal, day_shift: int) -> None:
        nonlocal number
        number += 1
        date = start + _dt.timedelta(days=day_shift)
        if direction is Direction.IN:
            payer_name, payer_inn = f"ИНН {inn} {name}", inn
            payee_name, payee_inn = f"ИНН {OWN_INN} {OWN_NAME}", OWN_INN
            payer_account, payee_account = f"4070281090000009{rnd.randrange(1000, 9999)}", OWN_ACCOUNT
        else:
            payer_name, payer_inn = f"ИНН {OWN_INN} {OWN_NAME}", OWN_INN
            payee_name, payee_inn = f"ИНН {inn} {name}", inn
            payer_account, payee_account = OWN_ACCOUNT, f"4070281090000009{rnd.randrange(1000, 9999)}"
        payments.append(
            Payment(
                number=str(number),
                date=date,
                amount=amount,
                direction=direction,
                purpose=purpose,
                payer_name=payer_name,
                payer_inn=payer_inn,
                payer_account=payer_account,
                payee_name=payee_name,
                payee_inn=payee_inn,
                payee_account=payee_account,
            )
        )

    def purpose(template: str, amount: Decimal) -> str:
        return template.format(
            n=rnd.randrange(100, 999),
            d=(start + _dt.timedelta(days=rnd.randrange(0, 20))).strftime("%d.%m.%Y"),
            vat=f"{(amount / Decimal('6')).quantize(Decimal('0.01'))}",
            month=rnd.choice(MONTHS),
        )

    for _ in range(spec.clean_in):
        name, inn = rnd.choice(CUSTOMERS)
        amount = _amount(rnd, 15_000, 400_000)
        add(Direction.IN, name, inn, purpose(rnd.choice(CLEAR_IN), amount), amount,
            rnd.randrange(0, 25))

    for _ in range(spec.clean_out):
        template, (name, inn) = rnd.choice(CLEAR_OUT)
        amount = _amount(rnd, 5_000, 250_000)
        add(Direction.OUT, name, inn, purpose(template, amount), amount, rnd.randrange(0, 25))

    for i in range(spec.unknown_counterparty):
        name, inn = UNKNOWN[i % len(UNKNOWN)]
        amount = _amount(rnd, 10_000, 150_000)
        direction = Direction.IN if i % 2 == 0 else Direction.OUT
        template = (
            rnd.choice(CLEAR_IN) if direction is Direction.IN
            else "Оплата по счету №{n} от {d} за услуги субподряда"
        )
        add(direction, name, inn, purpose(template, amount), amount, rnd.randrange(0, 25))

    for _ in range(spec.vague_purpose):
        direction = rnd.choice([Direction.IN, Direction.OUT])
        name, inn = rnd.choice(CUSTOMERS if direction is Direction.IN else SUPPLIERS)
        amount = _amount(rnd, 8_000, 300_000)
        add(direction, name, inn, purpose(rnd.choice(VAGUE), amount), amount, rnd.randrange(0, 25))

    # контрагент без ИНН и с именем, похожим сразу на двух из справочника
    for _ in range(spec.ambiguous_name):
        amount = _amount(rnd, 20_000, 180_000)
        add(Direction.OUT, 'ООО "Строймонтаж"', "",
            purpose("Оплата по счету №{n} от {d} за строительно-монтажные работы", amount),
            amount, rnd.randrange(0, 25))

    for _ in range(spec.over_limit):
        name, inn = rnd.choice(CUSTOMERS)
        amount = _amount(rnd, 1_200_000, 4_000_000)
        add(Direction.IN, name, inn, purpose(CLEAR_IN[0], amount), amount, rnd.randrange(0, 25))

    broken_cases = [
        (Direction.IN, CUSTOMERS[0], "", _amount(rnd, 10_000, 50_000)),        # пустое назначение
        (Direction.OUT, SUPPLIERS[0], "Оплата по счету 777", Decimal("0.00")),  # нулевая сумма
        (Direction.IN, CUSTOMERS[1], "Оплата по счету 778 за услуги",
         _amount(rnd, 10_000, 90_000)),                                        # дата в будущем
    ]
    for i, (direction, (name, inn), text, amount) in enumerate(broken_cases[: spec.broken]):
        shift = 400 if i == 2 else rnd.randrange(0, 25)  # третий -- датой в будущем
        add(direction, name, inn, text, amount, shift)

    rnd.shuffle(payments)
    return payments


def write_client_bank(payments: Iterable[Payment], path: Path,
                      own_account: str = OWN_ACCOUNT) -> Path:
    """Выгрузка в формате 1CClientBankExchange (cp1251, как у реальных банков)."""
    payments = list(payments)
    dates = [p.date for p in payments]
    lines = [
        "1CClientBankExchange",
        "ВерсияФормата=1.03",
        "Кодировка=Windows",
        "Отправитель=СИНТЕТИКА (onec-bridge generator)",
        "Получатель=1С",
        f"ДатаНачала={min(dates).strftime('%d.%m.%Y')}",
        f"ДатаКонца={max(dates).strftime('%d.%m.%Y')}",
        f"РасчСчет={own_account}",
    ]
    for p in payments:
        lines += [
            "СекцияДокумент=Платежное поручение",
            f"Номер={p.number}",
            f"Дата={p.date.strftime('%d.%m.%Y')}",
            f"Сумма={p.amount}",
            f"ПлательщикСчет={p.payer_account}",
            f"Плательщик={p.payer_name}",
            f"ПлательщикИНН={p.payer_inn}",
            f"ПолучательСчет={p.payee_account}",
            f"Получатель={p.payee_name}",
            f"ПолучательИНН={p.payee_inn}",
            f"НазначениеПлатежа={p.purpose}",
        ]
        lines.append(
            f"ДатаПоступило={p.date.strftime('%d.%m.%Y')}"
            if p.direction is Direction.IN
            else f"ДатаСписано={p.date.strftime('%d.%m.%Y')}"
        )
        lines.append("КонецДокумента")
    lines.append("КонецФайла")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\r\n".join(lines) + "\r\n", encoding="cp1251")
    return path


def write_csv(payments: Iterable[Payment], path: Path) -> Path:
    import csv

    from .parsing import CSV_COLUMNS

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, delimiter=";")
        writer.writeheader()
        for p in payments:
            writer.writerow(
                {
                    "number": p.number,
                    "date": p.date.strftime("%d.%m.%Y"),
                    "amount": str(p.amount),
                    "direction": p.direction.value,
                    "purpose": p.purpose,
                    "payer_name": p.payer_name,
                    "payer_inn": p.payer_inn,
                    "payer_account": p.payer_account,
                    "payee_name": p.payee_name,
                    "payee_inn": p.payee_inn,
                    "payee_account": p.payee_account,
                }
            )
    return path
