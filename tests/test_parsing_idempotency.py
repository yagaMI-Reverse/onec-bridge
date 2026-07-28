"""Разбор выписки и ключ операции."""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal
from pathlib import Path

import pytest
from onec_bridge.generate import OWN_ACCOUNT, generate, write_client_bank, write_csv
from onec_bridge.idempotency import operation_key
from onec_bridge.models import Direction, Payment
from onec_bridge.parsing import StatementError, parse_client_bank, parse_statement

SAMPLE = """1CClientBankExchange
ВерсияФормата=1.03
Кодировка=Windows
Отправитель=СИНТЕТИКА
Получатель=1С
РасчСчет={acc}
СекцияДокумент=Платежное поручение
Номер=451
Дата=14.07.2026
Сумма=125000.00
ПлательщикСчет=40702810900000099999
Плательщик=ИНН 7701234567 ООО "Ромашка"
ПлательщикИНН=7701234567
ПолучательСчет={acc}
Получатель=ИНН 7700000000 ООО "Синтетика-Тест"
ПолучательИНН=7700000000
НазначениеПлатежа=Оплата по счету 118 от 01.07.2026 за услуги,
НазначениеПлатежа=в т.ч. НДС 20%
ДатаПоступило=14.07.2026
КонецДокумента
КонецФайла
""".format(acc=OWN_ACCOUNT)


def _payment(**over) -> Payment:
    base = dict(
        number="451", date=_dt.date(2026, 7, 14), amount=Decimal("125000.00"),
        direction=Direction.IN, purpose="Оплата по счету 118",
        payer_name='ООО "Ромашка"', payer_inn="7701234567",
        payer_account="40702810900000099999",
        payee_name="ООО Синтетика-Тест", payee_inn="7700000000",
        payee_account=OWN_ACCOUNT,
    )
    base.update(over)
    return Payment(**base)


def test_client_bank_cp1251_and_multiline_purpose(tmp_path: Path):
    path = tmp_path / "statement.txt"
    path.write_text(SAMPLE, encoding="cp1251")

    payments = parse_client_bank(path)

    assert len(payments) == 1
    p = payments[0]
    assert p.direction is Direction.IN
    assert p.amount == Decimal("125000.00")
    assert p.date == _dt.date(2026, 7, 14)
    # склеенное из двух строк назначение
    assert "НДС 20%" in p.purpose and "Оплата по счету 118" in p.purpose


def test_unknown_account_is_an_error(tmp_path: Path):
    path = tmp_path / "statement.txt"
    path.write_text(SAMPLE.replace(OWN_ACCOUNT, "40702810900000012345", 1), encoding="cp1251")
    with pytest.raises(StatementError):
        parse_client_bank(path, own_account="40702810111111111111")


def test_generated_statement_round_trips(tmp_path: Path):
    payments = generate()
    txt = write_client_bank(payments, tmp_path / "s.txt")
    csv_path = write_csv(payments, tmp_path / "s.csv")

    from_txt = parse_statement(txt)
    from_csv = parse_statement(csv_path)

    assert len(from_txt) == len(payments) == len(from_csv)
    # ключ операции не зависит от того, каким форматом пришла выписка
    assert {operation_key(p) for p in from_txt} == {operation_key(p) for p in from_csv}


def test_operation_key_is_stable_to_cosmetics():
    base = operation_key(_payment())
    assert base == operation_key(_payment(amount=Decimal("125000.0")))
    assert base == operation_key(_payment(number=" 451 "))
    assert base == operation_key(_payment(purpose="совсем другое назначение"))


def test_operation_key_changes_on_real_difference():
    base = operation_key(_payment())
    assert base != operation_key(_payment(amount=Decimal("125000.01")))
    assert base != operation_key(_payment(number="452"))
    assert base != operation_key(_payment(date=_dt.date(2026, 7, 15)))
    assert base != operation_key(_payment(payer_inn="7709999999"))
