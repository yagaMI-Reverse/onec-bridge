"""Сквозные тесты против мока 1С: клиент OData, идемпотентность, конвейер."""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal
from pathlib import Path

import pytest
import requests
from onec_bridge.generate import generate, write_client_bank
from onec_bridge.models import Action, Direction, Light
from onec_bridge.odata import ODataError, OneCODataClient
from onec_bridge.pipeline import run

TODAY = _dt.date(2026, 7, 28)
DOC_IN = "Document_ПоступлениеНаРасчетныйСчет"
DOC_OUT = "Document_СписаниеСРасчетногоСчета"


@pytest.fixture()
def statement(tmp_path: Path) -> Path:
    return write_client_bank(generate(), tmp_path / "statement.txt")


def test_metadata_lists_entity_sets(repo):
    sets = repo.client.entity_sets()
    assert DOC_IN in sets and "Catalog_Контрагенты" in sets


def test_wrong_password_gives_1c_error(base_url):
    client = OneCODataClient(base_url, "bridge", "неверный")
    with pytest.raises(ODataError) as exc:
        client.select("Catalog_Контрагенты")
    assert exc.value.status == 401


def test_required_field_is_checked_by_1c(repo):
    with pytest.raises(ODataError) as exc:
        repo.client.create(DOC_IN, {"Date": "2026-07-14T00:00:00", "СуммаДокумента": 100})
    assert "не заполнено" in exc.value.message


def test_document_is_not_posted_until_post_action(repo, state):
    created = repo.client.create(
        DOC_IN,
        {
            "Date": "2026-07-14T00:00:00", "СуммаДокумента": 100.0,
            "Контрагент_Key": "11111111-0000-0000-0000-000000000001",
            "КлючОперации": "manual-1", "Posted": True,  # 1С это поле при записи игнорирует
        },
    )
    assert created["Posted"] is False
    repo.client.post_document(DOC_IN, created["Ref_Key"])
    assert state(DOC_IN)["rows"][0]["Posted"] is True


def test_run_creates_documents_and_second_run_creates_none(statement, repo, ruleset, state):
    first = run(statement, repo, ruleset, today=TODAY)
    created_first = first.counts[Action.CREATED.value]
    docs_after_first = state(DOC_IN)["count"] + state(DOC_OUT)["count"]

    assert created_first > 0
    assert docs_after_first == created_first

    second = run(statement, repo, ruleset, today=TODAY)
    docs_after_second = state(DOC_IN)["count"] + state(DOC_OUT)["count"]

    # главный инвариант: N платежей, прогнанных дважды, дают N документов, а не 2N
    assert docs_after_second == docs_after_first
    assert second.counts[Action.CREATED.value] == 0
    assert second.counts[Action.DUPLICATE_SKIPPED.value] == created_first


def test_filter_by_operation_key_really_filters(statement, repo, ruleset, state):
    """Защита от фиктивной идемпотентности.

    Если бы $filter молча игнорировался, поиск по ключу возвращал бы первый
    попавшийся документ -- и «дубль отсечён» печаталось бы даже для платежей,
    которых в базе нет. Поэтому проверяем обе стороны: чужой ключ не находится,
    свой -- находится и совпадает.
    """
    run(statement, repo, ruleset, today=TODAY)

    assert repo.find_by_op_key(Direction.IN, "ключа-такого-нет") is None
    assert repo.find_by_op_key(Direction.OUT, "ключа-такого-нет") is None

    rows = state(DOC_IN)["rows"]
    assert len(rows) >= 2
    for row in rows:
        found = repo.find_by_op_key(Direction.IN, row["КлючОперации"])
        assert found is not None
        assert found["Ref_Key"] == row["Ref_Key"]

    # номера документов не повторяются -- значит поиск не отдаёт всем один и тот же
    numbers = [row["Number"] for row in rows]
    assert len(set(numbers)) == len(numbers)


def test_filter_spaces_are_encoded_as_percent20(repo):
    """Пробел в $filter должен уходить как %20, а не как '+'.

    Живая 1С на '+' отвечает 500 «Операция не разрешена в предложении ГДЕ»
    (а на булевых условиях молча возвращает пустоту). requests кодирует пробел
    плюсом, поэтому клиент собирает query сам -- тест сторожит это поведение.
    """
    rows = repo.client.select("Catalog_Контрагенты", filter="DeletionMark eq false")
    assert rows, "фильтр с пробелами вернул пусто -- проверь кодирование query"


def test_no_payment_is_lost(statement, repo, ruleset):
    result = run(statement, repo, ruleset, today=TODAY)
    counts = result.counts
    assert counts["green"] + counts["yellow"] + counts["red"] == counts["total"]
    assert (
        counts[Action.CREATED.value] + counts[Action.DUPLICATE_SKIPPED.value]
        + counts[Action.CLARIFICATION.value] + counts[Action.EXCEPTION.value]
        + counts[Action.ERROR.value]
    ) == counts["total"]


def test_dry_run_writes_nothing(statement, repo, ruleset, state):
    result = run(statement, repo, ruleset, dry_run=True, today=TODAY)
    assert result.counts[Action.CREATED.value] > 0
    assert state(DOC_IN)["count"] == 0 and state(DOC_OUT)["count"] == 0


def test_created_documents_carry_operation_key_and_are_posted(statement, repo, ruleset, state):
    run(statement, repo, ruleset, today=TODAY)
    rows = state(DOC_IN)["rows"] + state(DOC_OUT)["rows"]
    assert rows
    assert all(row["КлючОперации"] for row in rows)
    assert all(row["Posted"] for row in rows)
    assert len({row["КлючОперации"] for row in rows}) == len(rows)


def test_llm_is_only_called_for_yellow_without_item(statement, repo, ruleset):
    """Модель не должна вызываться там, где справились правила."""

    class SpyClassifier:
        def __init__(self):
            self.calls = 0
            self.seen: list[str] = []

        def classify(self, payment, allowed_items):
            from onec_bridge.llm import Classification

            self.calls += 1
            self.seen.append(payment.purpose)
            return Classification(None, 0.0, "", False, "spy")

    spy = SpyClassifier()
    result = run(statement, repo, ruleset, classifier=spy, today=TODAY)

    rules_greens = [
        o for o in result.outcomes
        if o.decision.light is Light.GREEN and o.decision.source == "rules"
    ]
    assert spy.calls > 0
    assert all(o.payment.purpose not in spy.seen for o in rules_greens)


def test_report_and_journal_are_written(statement, repo, ruleset, tmp_path):
    from onec_bridge.pipeline import write_journal
    from onec_bridge.report import render

    result = run(statement, repo, ruleset, today=TODAY)
    paths = write_journal(result, tmp_path / "run")
    report = render(result, tmp_path / "run" / "report.html")

    assert paths["journal"].read_text(encoding="utf-8").count("\n") == result.counts["total"]
    html = report.read_text(encoding="utf-8")
    assert "Журнал операций" in html and "синтетические" in html
