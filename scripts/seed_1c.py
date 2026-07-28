"""Наполнение справочников стенда через сам OData.

Справочники заполняются тем же клиентом, что и рабочий конвейер: если seed
проходит, значит запись в 1С работает end-to-end ещё до прогона выписки.

    python scripts\\seed_1c.py --url http://127.0.0.1:8081/onec_bridge/odata/standard.odata
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from onec_bridge.odata import BridgeRepository, ODataError, OneCODataClient  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--user", default="")
    parser.add_argument("--password", default="")
    args = parser.parse_args()

    seed = json.loads((ROOT / "config" / "seed_1c.json").read_text(encoding="utf-8"))
    repo = BridgeRepository(OneCODataClient(args.url, args.user, args.password))

    plans = [
        (repo.map.counterparties, seed["Catalog_Контрагенты"],
         lambda row: {"Description": row["Description"], "ИНН": row["ИНН"]}),
        (repo.map.cashflow_items, seed["Catalog_СтатьиДвиженияДенежныхСредств"],
         lambda row: {"Description": row["Description"]}),
        (repo.map.bank_accounts, seed["Catalog_БанковскиеСчета"],
         lambda row: {"Description": row["Description"], "НомерСчета": row["НомерСчета"]}),
    ]

    for entity, rows, build in plans:
        existing = {
            item.get("Description")
            for item in repo.client.select(entity, select=["Description"])
        }
        created = 0
        for row in rows:
            if row["Description"] in existing:
                continue  # повторный запуск seed не должен плодить дубли
            try:
                repo.client.create(entity, build(row))
                created += 1
            except ODataError as exc:
                print(f"  ОШИБКА {entity}: {exc.message}")
                return 1
        total = len(repo.client.select(entity, select=["Ref_Key"]))
        print(f"{entity}: создано {created}, всего в базе {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
