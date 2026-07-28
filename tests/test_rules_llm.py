"""Светофор правил и проверки ответа LLM."""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal

from onec_bridge.llm import Classification, validate
from onec_bridge.models import Direction, Light, Payment
from onec_bridge.rules import Counterparty, decide, normalize_name

TODAY = _dt.date(2026, 7, 28)

CATALOG = [
    Counterparty("ref-1", 'ООО "Ромашка"', "7701234567"),
    Counterparty("ref-2", 'ООО "Строймонтаж"', "7709012345"),
    Counterparty("ref-3", 'ООО "Строй-Монтаж"', "7710123456"),
]


def _p(**over) -> Payment:
    base = dict(
        number="1", date=_dt.date(2026, 7, 10), amount=Decimal("50000.00"),
        direction=Direction.IN, purpose="Оплата по счету 118 от 01.07.2026 за услуги",
        payer_name='ИНН 7701234567 ООО "Ромашка"', payer_inn="7701234567",
        payer_account="40702810900000099999",
        payee_name="ООО Синтетика-Тест", payee_inn="7700000000",
        payee_account="40702810900000012345",
    )
    base.update(over)
    return Payment(**base)


def test_normalize_name_strips_inn_and_legal_form():
    assert normalize_name('ИНН 7701234567 ООО "Ромашка"') == "РОМАШКА"
    assert normalize_name("ИП Кузнецов А.В.") == "КУЗНЕЦОВ А В"


def test_green_when_inn_matches_and_rule_hits(ruleset):
    d = decide(_p(), CATALOG, ruleset, today=TODAY)
    assert d.light is Light.GREEN
    assert d.cashflow_item == "Оплата от покупателей"
    assert d.counterparty.method == "inn"
    assert d.source == "rules"


def test_yellow_when_counterparty_unknown(ruleset):
    d = decide(
        _p(payer_inn="7799000111", payer_name='ИНН 7799000111 ООО "Новый Партнёр"'),
        CATALOG, ruleset, today=TODAY,
    )
    assert d.light is Light.YELLOW
    assert d.question and "Новый Партнёр" in d.question


def test_yellow_when_no_rule_matches(ruleset):
    d = decide(_p(purpose="Перечисление средств по договору 14/2026"), CATALOG, ruleset,
               today=TODAY)
    assert d.light is Light.YELLOW
    assert d.cashflow_item is None
    assert "ни одно правило" in " ".join(d.reasons)


def test_red_when_name_is_ambiguous(ruleset):
    d = decide(
        _p(direction=Direction.OUT, payer_name="ООО Синтетика-Тест", payer_inn="7700000000",
           payer_account="40702810900000012345",
           payee_name='ООО "Строймонтаж"', payee_inn="",
           payee_account="40702810900000099999",
           purpose="Оплата по счету 55 по договору подряда"),
        CATALOG, ruleset, today=TODAY,
    )
    assert d.light is Light.RED
    assert d.counterparty.ref_key is None


def test_red_when_amount_over_threshold(ruleset):
    d = decide(_p(amount=Decimal("2500000.00")), CATALOG, ruleset, today=TODAY)
    assert d.light is Light.RED
    assert "порога автопроведения" in " ".join(d.reasons)


def test_red_on_broken_input(ruleset):
    assert decide(_p(amount=Decimal("0.00")), CATALOG, ruleset, today=TODAY).light is Light.RED
    assert decide(_p(date=_dt.date(2027, 1, 1)), CATALOG, ruleset, today=TODAY).light is Light.RED
    assert decide(_p(purpose="   "), CATALOG, ruleset, today=TODAY).light is Light.YELLOW


def test_every_payment_gets_exactly_one_light(ruleset):
    from onec_bridge.generate import generate

    lights = [decide(p, CATALOG, ruleset, today=TODAY).light for p in generate()]
    assert len(lights) == len(generate())
    assert set(lights) <= {Light.GREEN, Light.YELLOW, Light.RED}


# ------------------------------------------------------------------ LLM guards
ITEMS = ["Аренда", "Оплата поставщикам", "Банковские комиссии"]


def _validate(data: dict, purpose: str = "Оплата по договору 14 за пользование складом"):
    return validate(data, _p(purpose=purpose), ITEMS, threshold=0.75)


def test_llm_answer_outside_catalog_rejected():
    r = _validate({"item": "Прочее движение", "confidence": 0.99, "evidence": "за пользование"})
    assert not r.accepted and "вне справочника" in r.reason


def test_llm_answer_with_invented_evidence_rejected():
    r = _validate({"item": "Аренда", "confidence": 0.95,
                   "evidence": "договор аренды помещения"})  # такой фразы в назначении нет
    assert not r.accepted and "цитата" in r.reason


def test_llm_low_confidence_rejected():
    r = _validate({"item": "Аренда", "confidence": 0.4, "evidence": "за пользование складом"})
    assert not r.accepted and "ниже порога" in r.reason


def test_llm_good_answer_accepted():
    r: Classification = _validate(
        {"item": "Аренда", "confidence": 0.88, "evidence": "за пользование складом"}
    )
    assert r.accepted and r.item == "Аренда"
