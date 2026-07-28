"""CLI интеграционного слоя.

    python -m onec_bridge.cli generate --count-preset default
    python -m onec_bridge.cli check
    python -m onec_bridge.cli run data/synthetic/statement.txt --out runs/run1
    python -m onec_bridge.cli eval-llm eval/ambiguous_gold.jsonl

Адрес 1С берётся из --url или переменных окружения ONEC_ODATA_URL / ONEC_USER /
ONEC_PASSWORD. По умолчанию -- локальный мок (см. mock/mock_odata.py).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
from pathlib import Path

from .generate import Spec, generate, write_client_bank, write_csv
from .llm import DisabledClassifier, GeminiClassifier
from .odata import BridgeRepository, ODataError, OneCODataClient
from .pipeline import run as run_pipeline
from .pipeline import write_journal
from .report import render
from .rules import RuleSet

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_URL = "http://127.0.0.1:8099/onec_bridge/odata/standard.odata"


def _repo(args: argparse.Namespace) -> BridgeRepository:
    # Пустой логин -- намеренно допустимое значение (анонимный доступ к базе без
    # списка пользователей), поэтому `or` тут нельзя: он подменил бы "" дефолтом,
    # слой послал бы Basic с несуществующим пользователем и получил 401.
    user = args.user if args.user is not None else os.environ.get("ONEC_USER", "")
    password = (
        args.password if args.password is not None else os.environ.get("ONEC_PASSWORD", "")
    )
    client = OneCODataClient(
        args.url or os.environ.get("ONEC_ODATA_URL", DEFAULT_URL), user, password
    )
    return BridgeRepository(client)


def cmd_generate(args: argparse.Namespace) -> int:
    payments = generate(Spec(), seed=args.seed)
    out_dir = Path(args.out or ROOT / "data" / "synthetic")
    txt = write_client_bank(payments, out_dir / "statement.txt")
    csv_path = write_csv(payments, out_dir / "statement.csv")
    print(f"Сгенерировано операций: {len(payments)}")
    print(f"  1CClientBankExchange (cp1251): {txt}")
    print(f"  CSV (utf-8): {csv_path}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    repo = _repo(args)
    print(f"Подключение: {repo.client.base_url}")
    try:
        sets = repo.client.entity_sets()
    except ODataError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 2
    if not sets:
        print(
            "$metadata пуст. Почти наверняка не задан состав стандартного интерфейса OData "
            "(см. INSTALL_1C.md, раздел «грабли»).",
            file=sys.stderr,
        )
        return 3
    print(f"Опубликовано наборов сущностей: {len(sets)}")
    for name in sets:
        print(f"  - {name}")
    missing = [
        name for name in (repo.map.document_in, repo.map.document_out,
                          repo.map.counterparties, repo.map.cashflow_items)
        if name not in sets
    ]
    if missing:
        print("НЕ опубликованы нужные слою объекты: " + ", ".join(missing), file=sys.stderr)
        return 4
    print(f"Контрагентов: {len(repo.counterparties())}, статей ДДС: {len(repo.cashflow_items())}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    ruleset = RuleSet.load(Path(args.rules or ROOT / "config" / "rules.yml"))
    repo = _repo(args)
    classifier = DisabledClassifier()
    if not args.no_llm:
        try:
            classifier = GeminiClassifier(threshold=ruleset.llm_accept)
        except RuntimeError as exc:
            print(f"LLM отключён: {exc}", file=sys.stderr)

    today = _dt.date.fromisoformat(args.today) if args.today else None
    result = run_pipeline(
        Path(args.statement), repo, ruleset,
        classifier=classifier, dry_run=args.dry_run, today=today,
    )
    out_dir = Path(args.out or ROOT / "runs" / _dt.datetime.now().strftime("run-%Y%m%d-%H%M%S"))
    paths = write_journal(result, out_dir)
    report_path = render(result, out_dir / "report.html", note=args.note or "")

    counts = result.counts
    print(json.dumps(result.to_json_dict(), ensure_ascii=False, indent=2))
    print(f"\nзелёные {counts['green']} / жёлтые {counts['yellow']} / красные {counts['red']}")
    print(f"создано {counts['created']}, дублей отсечено {counts['duplicate_skipped']}, "
          f"ошибок {counts['error']}")
    print(f"отчёт: {report_path}")
    print(f"журнал: {paths['journal']}")
    return 0


def cmd_eval_llm(args: argparse.Namespace) -> int:
    """Точность LLM на размеченном вручную наборе спорных платежей."""
    from .eval_llm import evaluate

    ruleset = RuleSet.load(Path(args.rules or ROOT / "config" / "rules.yml"))
    out = Path(args.out) if args.out else ROOT / "eval" / "results.json"
    report = evaluate(
        Path(args.gold), ruleset, limit=args.limit, pause=args.sleep,
        resume_from=out if args.resume else None,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {k: v for k, v in report.items() if k not in ("answers", "errors", "api_errors")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\nполный отчёт: {out}")
    if report["errors"]:
        print("\nневерные ответы:")
        for item in report["errors"]:
            print(f"  «{item['purpose'][:60]}…» ожидалось {item['expected']!r}, "
                  f"получено {item['got']!r} ({item['reason']})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="onec-bridge", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_conn(p: argparse.ArgumentParser) -> None:
        p.add_argument("--url", help=f"адрес OData (по умолчанию {DEFAULT_URL})")
        p.add_argument("--user")
        p.add_argument("--password")

    g = sub.add_parser("generate", help="сгенерировать синтетическую выписку")
    g.add_argument("--out")
    g.add_argument("--seed", type=int, default=20260728)
    g.set_defaults(func=cmd_generate)

    c = sub.add_parser("check", help="проверить публикацию OData и состав интерфейса")
    add_conn(c)
    c.set_defaults(func=cmd_check)

    r = sub.add_parser("run", help="прогнать выписку через конвейер")
    r.add_argument("statement")
    r.add_argument("--out")
    r.add_argument("--rules")
    r.add_argument("--note", help="пометка в шапке отчёта (например, «прогон №2»)")
    r.add_argument("--today", help="дата «сегодня» в формате ГГГГ-ММ-ДД (для воспроизводимости)")
    r.add_argument("--dry-run", action="store_true", help="не писать документы в 1С")
    r.add_argument("--no-llm", action="store_true", help="только правила, без модели")
    add_conn(r)
    r.set_defaults(func=cmd_run)

    e = sub.add_parser("eval-llm", help="точность LLM на эталонном наборе")
    e.add_argument("gold")
    e.add_argument("--rules")
    e.add_argument("--limit", type=int)
    e.add_argument("--sleep", type=float, default=4.0,
                   help="пауза между запросами, сек (бесплатный тариф ограничен по RPM)")
    e.add_argument("--out", help="файл отчёта (по умолчанию eval/results.json)")
    e.add_argument("--resume", action="store_true",
                   help="переспрашивать только строки, на которые ответа ещё нет")
    e.set_defaults(func=cmd_eval_llm)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
