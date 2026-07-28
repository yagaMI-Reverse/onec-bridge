"""Конвейер: выписка -> правила -> (LLM) -> 1С.

Порядок жёсткий и односторонний:
    разбор файла -> сопоставление контрагента -> правила -> при провале правил LLM
    -> проверка идемпотентности в 1С -> запись документа -> проведение -> журнал.

В 1С пишутся только зелёные. Жёлтые уходят в файл уточнений, красные -- в очередь
исключений. Ни один цвет не теряется: сумма зелёных, жёлтых и красных всегда равна
числу платежей в выписке (это проверяется тестом).
"""

from __future__ import annotations

import datetime as _dt
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .llm import Classifier, DisabledClassifier
from .models import Action, Decision, Light, Outcome, Payment
from .odata import BridgeRepository, ODataError
from .parsing import parse_statement
from .rules import Counterparty, RuleSet, decide


@dataclass
class RunResult:
    source: str
    outcomes: list[Outcome] = field(default_factory=list)
    elapsed_s: float = 0.0
    odata_requests: int = 0
    llm_calls: int = 0
    dry_run: bool = False

    @property
    def counts(self) -> dict[str, int]:
        by_light = {light.value: 0 for light in Light}
        by_action = {action.value: 0 for action in Action}
        for outcome in self.outcomes:
            by_light[outcome.decision.light.value] += 1
            by_action[outcome.action.value] += 1
        return {"total": len(self.outcomes), **by_light, **by_action}

    @property
    def auto_rate(self) -> float:
        """Доля операций, разнесённых без человека."""
        if not self.outcomes:
            return 0.0
        auto = sum(
            1 for o in self.outcomes
            if o.action in (Action.CREATED, Action.DUPLICATE_SKIPPED)
        )
        return auto / len(self.outcomes)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "dry_run": self.dry_run,
            "elapsed_s": round(self.elapsed_s, 2),
            "odata_requests": self.odata_requests,
            "llm_calls": self.llm_calls,
            "auto_rate": round(self.auto_rate, 4),
            "counts": self.counts,
        }


def _catalog(repo: BridgeRepository) -> list[Counterparty]:
    return [
        Counterparty(row["Ref_Key"], row.get("Description", ""), row.get("ИНН", "") or "")
        for row in repo.counterparties()
    ]


def _apply_llm(
    payment: Payment, decision: Decision, ruleset: RuleSet, classifier: Classifier
) -> Decision:
    """Модель зовётся ТОЛЬКО когда правила не нашли статью, а контрагент известен."""
    result = classifier.classify(payment, ruleset.cashflow_items)
    if result.accepted and result.item:
        decision.light = Light.GREEN
        decision.cashflow_item = result.item
        decision.source = "llm"
        decision.confidence = result.confidence
        decision.question = None
        decision.reasons.append(
            f"LLM: «{result.item}» (уверенность {result.confidence:.2f}, "
            f"цитата: «{result.evidence}»)"
        )
        return decision
    decision.light = Light.RED
    decision.source = "llm"
    decision.confidence = result.confidence
    decision.reasons.append(f"LLM не дал пригодного ответа: {result.reason}")
    return decision


def run(
    statement: Path,
    repo: BridgeRepository,
    ruleset: RuleSet,
    *,
    classifier: Optional[Classifier] = None,
    dry_run: bool = False,
    today: Optional[_dt.date] = None,
) -> RunResult:
    classifier = classifier or DisabledClassifier()
    started = time.perf_counter()
    result = RunResult(source=str(statement), dry_run=dry_run)

    payments = parse_statement(statement)
    catalog = _catalog(repo)
    items = repo.cashflow_items()

    for payment in payments:
        t0 = time.perf_counter()
        decision = decide(payment, catalog, ruleset, today=today)

        needs_llm = (
            decision.light is Light.YELLOW
            and decision.cashflow_item is None
            and decision.counterparty.ref_key is not None
            and payment.purpose.strip()
        )
        if needs_llm and not isinstance(classifier, DisabledClassifier):
            decision = _apply_llm(payment, decision, ruleset, classifier)

        outcome = _write(payment, decision, repo, items, dry_run=dry_run)
        outcome.elapsed_ms = (time.perf_counter() - t0) * 1000
        result.outcomes.append(outcome)

    result.elapsed_s = time.perf_counter() - started
    result.odata_requests = repo.client.request_count
    result.llm_calls = getattr(classifier, "calls", 0)
    return result


def _write(
    payment: Payment,
    decision: Decision,
    repo: BridgeRepository,
    items: dict[str, str],
    *,
    dry_run: bool,
) -> Outcome:
    if decision.light is Light.YELLOW:
        return Outcome(payment, decision, Action.CLARIFICATION)
    if decision.light is Light.RED:
        return Outcome(payment, decision, Action.EXCEPTION)

    item_ref = items.get(decision.cashflow_item or "")
    if decision.cashflow_item and item_ref is None:
        decision.reasons.append(
            f"статья «{decision.cashflow_item}» есть в правилах, но её нет в справочнике 1С"
        )
        decision.light = Light.RED
        return Outcome(payment, decision, Action.EXCEPTION)

    try:
        existing = repo.find_by_op_key(payment.direction, decision.op_key)
        if existing:
            decision.reasons.append(
                f"документ с ключом операции уже есть в 1С: {existing.get('Number')}"
            )
            return Outcome(
                payment, decision, Action.DUPLICATE_SKIPPED,
                doc_ref=existing.get("Ref_Key"), doc_number=existing.get("Number"),
            )
        if dry_run:
            decision.reasons.append("dry-run: документ не создавался")
            return Outcome(payment, decision, Action.CREATED)

        created = repo.create_payment_document(
            direction=payment.direction,
            op_key=decision.op_key,
            date=payment.date,
            amount=payment.amount,
            counterparty_ref=decision.counterparty.ref_key or "",
            cashflow_item_ref=item_ref,
            purpose=payment.purpose,
            incoming_number=payment.number,
        )
        return Outcome(
            payment, decision, Action.CREATED,
            doc_ref=created.get("Ref_Key"), doc_number=created.get("Number"),
        )
    except ODataError as exc:
        return Outcome(payment, decision, Action.ERROR, error=exc.message)


def write_journal(result: RunResult, out_dir: Path) -> dict[str, Path]:
    """Журнал прогона: JSONL по операциям + сводка + два файла для человека."""
    out_dir.mkdir(parents=True, exist_ok=True)
    journal = out_dir / "journal.jsonl"
    with journal.open("w", encoding="utf-8") as fh:
        for outcome in result.outcomes:
            fh.write(json.dumps(outcome.to_json_dict(), ensure_ascii=False) + "\n")

    summary = out_dir / "summary.json"
    summary.write_text(
        json.dumps(result.to_json_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )

    clarifications = [o for o in result.outcomes if o.action is Action.CLARIFICATION]
    exceptions = [o for o in result.outcomes if o.action is Action.EXCEPTION]

    q_path = out_dir / "clarifications.md"
    q_path.write_text(
        "# Запросы на уточнение (жёлтые)\n\n"
        + (
            "\n".join(
                f"- **№{o.payment.number} от {o.payment.date:%d.%m.%Y}, "
                f"{o.payment.amount} ₽, {o.payment.counterparty_name}**\n"
                f"  - назначение: {o.payment.purpose or '—'}\n"
                f"  - вопрос: {o.decision.question}\n"
                for o in clarifications
            )
            or "_пусто_\n"
        ),
        encoding="utf-8",
    )

    e_path = out_dir / "exceptions.md"
    e_path.write_text(
        "# Очередь исключений (красные)\n\n"
        + (
            "\n".join(
                f"- **№{o.payment.number} от {o.payment.date:%d.%m.%Y}, "
                f"{o.payment.amount} ₽, {o.payment.counterparty_name}**\n"
                f"  - назначение: {o.payment.purpose or '—'}\n"
                f"  - причины: {'; '.join(o.decision.reasons)}\n"
                for o in exceptions
            )
            or "_пусто_\n"
        ),
        encoding="utf-8",
    )
    return {"journal": journal, "summary": summary, "clarifications": q_path,
            "exceptions": e_path}
