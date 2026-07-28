"""Разбор входных выписок: формат 1CClientBankExchange и CSV.

1CClientBankExchange -- текстовый формат обмена "клиент-банк <-> 1С".
Структура (упрощённо):

    1CClientBankExchange
    ВерсияФормата=1.03
    Кодировка=Windows
    Отправитель=Банк
    Получатель=1С
    РасчСчет=40702810900000012345
    СекцияДокумент=Платежное поручение
    Номер=451
    Дата=14.07.2026
    Сумма=125000.00
    ПлательщикСчет=...
    Плательщик=ИНН 7701234567 ООО "Ромашка"
    ПлательщикИНН=7701234567
    ПолучательСчет=...
    НазначениеПлатежа=Оплата по счету 118 от 01.07.2026, в т.ч. НДС 20%
    ДатаПоступило=14.07.2026
    КонецДокумента

Кодировка по умолчанию cp1251 (Кодировка=Windows). Это не опция, а реальность
большинства банковских выгрузок -- utf-8 встречается только при Кодировка=DOS/UTF8.
"""

from __future__ import annotations

import csv
import datetime as _dt
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterator, Optional

from .models import Direction, Payment


class StatementError(ValueError):
    """Выписку не удалось разобрать -- дальше конвейер идти не должен."""


def _parse_date(value: str) -> _dt.date:
    value = value.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return _dt.datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise StatementError(f"не распознана дата: {value!r}")


def _parse_amount(value: str) -> Decimal:
    cleaned = value.strip().replace(" ", "").replace("\xa0", "").replace(",", ".")
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise StatementError(f"не распознана сумма: {value!r}") from exc


def detect_encoding(path: Path) -> str:
    """Кодировку берём из заголовка файла, а не угадываем."""
    head = path.read_bytes()[:512]
    for enc in ("cp1251", "utf-8-sig", "utf-8"):
        try:
            text = head.decode(enc)
        except UnicodeDecodeError:
            continue
        for line in text.splitlines():
            if line.startswith("Кодировка="):
                mode = line.split("=", 1)[1].strip().lower()
                return {"windows": "cp1251", "dos": "cp866", "utf8": "utf-8-sig"}.get(mode, enc)
        return enc
    raise StatementError(f"не удалось определить кодировку файла {path}")


def _iter_sections(lines: list[str]) -> Iterator[dict[str, str]]:
    current: Optional[dict[str, str]] = None
    for raw in lines:
        line = raw.rstrip("\r\n")
        if line.startswith("СекцияДокумент="):
            current = {"_kind": line.split("=", 1)[1].strip()}
            continue
        if line.startswith("КонецДокумента"):
            if current:
                yield current
            current = None
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        # Назначение платежа банк иногда шлёт несколькими строками подряд.
        if key in current:
            current[key] = f"{current[key]} {value.strip()}"
        else:
            current[key] = value.strip()


def parse_client_bank(path: Path, own_account: Optional[str] = None) -> list[Payment]:
    """Разбирает файл 1CClientBankExchange.

    own_account -- расчётный счёт организации. Если не задан, берётся из
    заголовка (РасчСчет=). Он нужен, чтобы понять направление операции.
    """
    encoding = detect_encoding(path)
    lines = path.read_text(encoding=encoding, errors="strict").splitlines()

    header_account = own_account
    for line in lines:
        if line.startswith("РасчСчет=") and not header_account:
            header_account = line.split("=", 1)[1].strip()
            break
    if not header_account:
        raise StatementError("в выписке нет РасчСчет= и счёт не передан явно")

    payments: list[Payment] = []
    for section in _iter_sections(lines):
        payer_account = section.get("ПлательщикСчет", "").strip()
        payee_account = section.get("ПолучательСчет", "").strip()
        if payee_account == header_account:
            direction = Direction.IN
        elif payer_account == header_account:
            direction = Direction.OUT
        else:
            raise StatementError(
                f"документ {section.get('Номер')!r}: ни один из счетов не равен {header_account}"
            )
        payments.append(
            Payment(
                number=section.get("Номер", "").strip(),
                date=_parse_date(section["Дата"]),
                amount=_parse_amount(section["Сумма"]),
                direction=direction,
                purpose=section.get("НазначениеПлатежа", "").strip(),
                payer_name=section.get("Плательщик", "").strip(),
                payer_inn=section.get("ПлательщикИНН", "").strip(),
                payer_account=payer_account,
                payee_name=section.get("Получатель", "").strip(),
                payee_inn=section.get("ПолучательИНН", "").strip(),
                payee_account=payee_account,
            )
        )
    if not payments:
        raise StatementError(f"в файле {path.name} не найдено ни одной СекцииДокумент")
    return payments


CSV_COLUMNS = [
    "number",
    "date",
    "amount",
    "direction",
    "purpose",
    "payer_name",
    "payer_inn",
    "payer_account",
    "payee_name",
    "payee_inn",
    "payee_account",
]


def parse_csv(path: Path) -> list[Payment]:
    """Разбирает плоский CSV (utf-8, разделитель ';')."""
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh, delimiter=";")
        missing = set(CSV_COLUMNS) - set(reader.fieldnames or [])
        if missing:
            raise StatementError(f"в CSV нет колонок: {', '.join(sorted(missing))}")
        return [
            Payment(
                number=row["number"].strip(),
                date=_parse_date(row["date"]),
                amount=_parse_amount(row["amount"]),
                direction=Direction(row["direction"].strip()),
                purpose=row["purpose"].strip(),
                payer_name=row["payer_name"].strip(),
                payer_inn=row["payer_inn"].strip(),
                payer_account=row["payer_account"].strip(),
                payee_name=row["payee_name"].strip(),
                payee_inn=row["payee_inn"].strip(),
                payee_account=row["payee_account"].strip(),
            )
            for row in reader
        ]


def parse_statement(path: Path, own_account: Optional[str] = None) -> list[Payment]:
    """Точка входа: определяет формат по расширению."""
    if path.suffix.lower() == ".csv":
        return parse_csv(path)
    return parse_client_bank(path, own_account)
