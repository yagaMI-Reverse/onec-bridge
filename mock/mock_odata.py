"""Мок стандартного интерфейса OData 1С.

Зачем он есть: конвейер и тесты должны гоняться без поднятой 1С (в CI, на чужой
машине, до получения лицензии). Мок намеренно повторяет НЕУДОБНЫЕ стороны 1С,
а не удобный REST:

  * без ?$format=json отдаёт Atom/XML;
  * ошибки в формате {"odata.error": {"message": {"value": ...}}};
  * $metadata может быть пустым, если "состав стандартного интерфейса" не задан
    (переменная окружения ONEC_MOCK_EMPTY_ODATA=1) -- это самая частая грабля;
  * запись Posted=true при создании документ НЕ проводит, нужен /Post();
  * обязательные поля проверяются на записи, а не на клиенте.

Это МОК. Все цифры, полученные против него, в README помечены как мок-прогон.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

SEED_PATH = Path(__file__).resolve().parents[1] / "config" / "seed_1c.json"
BASE = "/onec_bridge/odata/standard.odata"
AUTH_USER = os.environ.get("ONEC_MOCK_USER", "bridge")
AUTH_PASSWORD = os.environ.get("ONEC_MOCK_PASSWORD", "bridge")

app = FastAPI(title="1C OData mock", docs_url=None, redoc_url=None)


class JSON1C(JSONResponse):
    """1С отдаёт Content-Type с charset=utf-8.

    Без charset клиенты (в том числе PowerShell Invoke-RestMethod) декодируют
    кириллицу как ANSI и получают кракозябры -- мок повторяет поведение 1С.
    """

    media_type = "application/json; charset=utf-8"


STORE: dict[str, list[dict[str, Any]]] = {}
COUNTERS: dict[str, int] = {}

REQUIRED_DOC_FIELDS = ["Date", "СуммаДокумента", "Контрагент_Key", "КлючОперации"]


def reset(seed: Optional[dict[str, list[dict[str, Any]]]] = None) -> None:
    """Сброс состояния (используется тестами и при старте)."""
    STORE.clear()
    COUNTERS.clear()
    data = seed if seed is not None else json.loads(SEED_PATH.read_text(encoding="utf-8"))
    for entity, rows in data.items():
        STORE[entity] = [dict(row) for row in rows]
    STORE.setdefault("Document_ПоступлениеНаРасчетныйСчет", [])


def _error(status: int, message: str) -> JSONResponse:
    return JSON1C(
        status_code=status,
        content={"odata.error": {"code": str(status), "message": {"lang": "ru", "value": message}}},
    )


def _unauthorized(request: Request) -> Optional[JSONResponse]:
    import base64

    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return _error(401, "Пользователь не аутентифицирован")
    try:
        user, _, password = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except Exception:
        return _error(401, "Некорректный заголовок Authorization")
    if (user, password) != (AUTH_USER, AUTH_PASSWORD):
        return _error(401, "Неверные имя пользователя или пароль")
    return None


def _wants_json(request: Request) -> bool:
    if request.query_params.get("$format") == "json":
        return True
    return "application/json" in request.headers.get("Accept", "")


# --------------------------------------------------------------------- $filter
_COND = re.compile(
    r"(?P<field>[\wЀ-ӿ_]+)\s+eq\s+(?:guid'(?P<guid>[^']*)'|'(?P<str>(?:[^']|'')*)'"
    r"|(?P<bool>true|false)|(?P<num>-?\d+(?:\.\d+)?))",
    re.IGNORECASE,
)


def _apply_filter(rows: list[dict[str, Any]], expression: str) -> list[dict[str, Any]]:
    """Поддержан ровно тот минимум, которым пользуется слой: A eq X [and B eq Y]."""
    conditions: list[tuple[str, Any]] = []
    for m in _COND.finditer(expression):
        if m.group("guid") is not None:
            value: Any = m.group("guid")
        elif m.group("str") is not None:
            value = m.group("str").replace("''", "'")
        elif m.group("bool") is not None:
            value = m.group("bool").lower() == "true"
        else:
            value = float(m.group("num"))
        conditions.append((m.group("field"), value))
    if not conditions:
        return rows
    out = []
    for row in rows:
        ok = True
        for fieldname, expected in conditions:
            actual = row.get(fieldname)
            if isinstance(expected, float) and isinstance(actual, (int, float)):
                ok = ok and float(actual) == expected
            else:
                ok = ok and actual == expected
            if not ok:
                break
        if ok:
            out.append(row)
    return out


def _metadata_xml() -> str:
    if os.environ.get("ONEC_MOCK_EMPTY_ODATA") == "1":
        entity_sets = ""  # состав интерфейса не задан -- 1С отдаёт пустую схему
    else:
        entity_sets = "".join(
            f'<EntitySet Name="{name}" EntityType="StandardOData.{name}"/>' for name in STORE
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<edmx:Edmx xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0">'
        '<edmx:DataServices xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">'
        '<Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="StandardOData">'
        f'<EntityContainer Name="StandardOData" m:IsDefaultEntityContainer="true">{entity_sets}'
        "</EntityContainer></Schema></edmx:DataServices></edmx:Edmx>"
    )


@app.get(BASE + "/$metadata")
async def metadata(request: Request) -> Response:
    if (denied := _unauthorized(request)) is not None:
        return denied
    return PlainTextResponse(_metadata_xml(), media_type="application/xml")


@app.get(BASE + "/{entity_set}")
async def select(entity_set: str, request: Request) -> Response:
    if (denied := _unauthorized(request)) is not None:
        return denied
    if entity_set not in STORE:
        return _error(404, f"Не найден набор сущностей {entity_set}")
    rows = list(STORE[entity_set])
    params = request.query_params
    # Живая 1С не считает '+' пробелом внутри $filter: строковые условия падают
    # с 500, булевы молча возвращают пустоту. Мок воспроизводит это, иначе тесты
    # пропустят возврат к стандартному кодированию query в requests.
    if "+" in (request.scope.get("query_string", b"").decode("latin-1")):
        return _error(500, '{(3, 1)}: Операция не разрешена в предложении "ГДЕ"')
    if (flt := params.get("$filter")):
        rows = _apply_filter(rows, flt)
    if (orderby := params.get("$orderby")):
        key = orderby.split()[0]
        rows = sorted(rows, key=lambda r: r.get(key) or "")
    if (top := params.get("$top")):
        rows = rows[: int(top)]
    if (select_fields := params.get("$select")):
        names = [s.strip() for s in select_fields.split(",")]
        rows = [{k: v for k, v in row.items() if k in names} for row in rows]
    if not _wants_json(request):
        # 1С по умолчанию отвечает Atom -- клиент, забывший $format=json, это увидит
        return PlainTextResponse(
            '<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"/>',
            media_type="application/atom+xml",
        )
    return JSON1C(
        {"odata.metadata": f"http://mock{BASE}/$metadata#{entity_set}", "value": rows}
    )


@app.post(BASE + "/{entity_set}")
async def create(entity_set: str, request: Request) -> Response:
    if (denied := _unauthorized(request)) is not None:
        return denied
    if entity_set not in STORE:
        return _error(404, f"Не найден набор сущностей {entity_set}")
    try:
        payload = json.loads((await request.body()).decode("utf-8"))
    except Exception:
        return _error(400, "Тело запроса не является корректным JSON")

    is_document = entity_set.startswith("Document_")
    if is_document:
        missing = [f for f in REQUIRED_DOC_FIELDS if not payload.get(f)]
        if missing:
            return _error(
                400,
                "Поле объекта не заполнено: " + ", ".join(missing),
            )
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", str(payload.get("Date", ""))):
            return _error(400, "Преобразование данных XML/JSON: неверный формат даты (Date)")

    unknown = [
        k for k in payload
        if STORE[entity_set] and k not in STORE[entity_set][0] and not is_document
    ]
    if unknown:
        return _error(400, f"Неизвестное поле объекта: {', '.join(unknown)}")

    row = dict(payload)
    row["Ref_Key"] = str(uuid.uuid4())
    row["DataVersion"] = "AAAAAA"
    row.setdefault("DeletionMark", False)
    if is_document:
        COUNTERS[entity_set] = COUNTERS.get(entity_set, 0) + 1
        row["Number"] = f"ББ-{COUNTERS[entity_set]:06d}"
        row["Posted"] = False  # запись Posted=true при создании ничего не проводит
    STORE[entity_set].append(row)
    return JSON1C(row, status_code=201)


@app.post(BASE + "/{entity_set}(guid'{ref_key}')/Post")
async def post_document(entity_set: str, ref_key: str, request: Request) -> Response:
    if (denied := _unauthorized(request)) is not None:
        return denied
    for row in STORE.get(entity_set, []):
        if row.get("Ref_Key") == ref_key:
            row["Posted"] = True
            return JSON1C(row)
    return _error(404, f"Объект не найден: {entity_set}(guid'{ref_key}')")


@app.get("/__state/{entity_set}")
async def state(entity_set: str) -> Response:
    """Служебная ручка ТОЛЬКО для тестов: сколько объектов реально лежит в базе.

    На неизвестное имя отвечает 404, а не нулём: "0 документов" должно означать
    пустую таблицу, а не опечатку в имени объекта.
    """
    if entity_set not in STORE:
        return _error(404, f"Не найден набор сущностей {entity_set}")
    rows = STORE[entity_set]
    return JSON1C({"count": len(rows), "rows": rows})


@app.get("/__counts")
async def counts() -> Response:
    """Сводка по всем наборам -- без Cyrillic-имён в URL."""
    return JSON1C({name: len(rows) for name, rows in STORE.items()})


@app.post("/__reset")
async def reset_endpoint() -> Response:
    reset()
    return JSON1C({"ok": True})


reset()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8099")), log_level="warning")
