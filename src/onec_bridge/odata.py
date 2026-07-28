"""Клиент стандартного интерфейса OData 1С:Предприятия 8.

Слой знает про особенности 1С, а не про HTTP вообще:
  * без ?$format=json 1С отвечает Atom/XML, а не JSON;
  * ответ коллекции -- {"odata.metadata": ..., "value": [...]};
  * ошибка -- {"odata.error": {"message": {"value": "..."}}} с кодом 400/500;
  * ссылка на объект в URL -- Catalog_Имя(guid'0000-...');
  * пустая ссылка -- нулевой GUID, а не null;
  * дата -- "2026-07-14T00:00:00" без таймзоны; пустая дата -- 0001-01-01T00:00:00;
  * провести документ через запись поля Posted нельзя -- есть действие /Post().

Имена объектов конфигурации вынесены в ObjectMap: перенос слоя на типовую
конфигурацию -- это правка карты, а не кода.
"""

from __future__ import annotations

import base64
import datetime as _dt
import json
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional
from urllib.parse import quote, urlencode
from xml.etree import ElementTree

import requests

from .models import Direction

EMPTY_GUID = "00000000-0000-0000-0000-000000000000"
EMPTY_DATE = "0001-01-01T00:00:00"


class ODataError(RuntimeError):
    """Ошибка, которую вернула сама 1С (а не сеть)."""

    def __init__(self, status: int, message: str, url: str, payload: Any = None):
        super().__init__(f"1С OData {status}: {message} ({url})")
        self.status = status
        self.message = message
        self.url = url
        self.payload = payload


def format_date(value: _dt.date | _dt.datetime | None) -> str:
    if value is None:
        return EMPTY_DATE
    if isinstance(value, _dt.datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%S")
    return value.strftime("%Y-%m-%dT00:00:00")


def escape_literal(value: str) -> str:
    """Экранирование строкового литерала внутри $filter (одинарная кавычка -> '')."""
    return value.replace("'", "''")


@dataclass
class ObjectMap:
    """Карта имён объектов конфигурации, с которой работает слой."""

    document_in: str = "Document_ПоступлениеНаРасчетныйСчет"
    document_out: str = "Document_СписаниеСРасчетногоСчета"
    counterparties: str = "Catalog_Контрагенты"
    cashflow_items: str = "Catalog_СтатьиДвиженияДенежныхСредств"
    bank_accounts: str = "Catalog_БанковскиеСчета"
    op_key_field: str = "КлючОперации"
    doc_fields: dict[str, str] = field(
        default_factory=lambda: {
            "date": "Date",
            "number": "Number",
            "amount": "СуммаДокумента",
            "counterparty": "Контрагент_Key",
            "cashflow_item": "СтатьяДвиженияДенежныхСредств_Key",
            "purpose": "НазначениеПлатежа",
            "incoming_number": "ВходящийНомер",
            "incoming_date": "ВходящаяДата",
        }
    )


class OneCODataClient:
    """Тонкий HTTP-клиент поверх standard.odata."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        timeout: float = 30.0,
        retries: int = 3,
        backoff: float = 0.5,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.session = session or requests.Session()
        self.session.headers.update(
            {"Accept": "application/json", "Content-Type": "application/json; charset=utf-8"}
        )
        # Пустой логин = анонимный доступ. В базе без списка пользователей 1С
        # пускает без аутентификации, а присланный Basic с несуществующим
        # пользователем она отвергает -- 401 приходит именно на "лишний" заголовок.
        if username:
            # Basic-заголовок собираем сами: requests кодирует логин/пароль в
            # latin-1 и падает на пользователе "Администратор" -- а в 1С такие
            # как раз обычны.
            credentials = base64.b64encode(
                f"{username}:{password}".encode("utf-8")
            ).decode("ascii")
            self.session.headers["Authorization"] = f"Basic {credentials}"
        self.request_count = 0

    # ------------------------------------------------------------------ core
    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                 json_body: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        params = dict(params or {})
        params.setdefault("$format", "json")
        # Query собираем сами и кодируем пробелы как %20. requests кодирует их
        # как '+', а 1С внутри $filter '+' пробелом НЕ считает: строковые условия
        # падают с 500 "Операция не разрешена в предложении ГДЕ", а булевы
        # молча дают пустой результат -- худший вид ошибки.
        query = urlencode(
            {k: v for k, v in params.items() if v is not None}, quote_via=quote, safe="$,"
        )
        if query:
            url = f"{url}?{query}"
        body = (
            json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            if json_body is not None
            else None
        )
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            self.request_count += 1
            try:
                response = self.session.request(
                    method, url, data=body, timeout=self.timeout
                )
            except requests.RequestException as exc:  # сеть/таймаут -- повторяем
                last_exc = exc
                time.sleep(self.backoff * attempt)
                continue
            if response.status_code >= 500 and attempt < self.retries:
                time.sleep(self.backoff * attempt)
                continue
            return self._parse(response, url)
        raise ODataError(0, f"нет связи с 1С после {self.retries} попыток: {last_exc}", url)

    @staticmethod
    def _parse(response: requests.Response, url: str) -> Any:
        if response.status_code == 204 or not response.content:
            return None
        text = response.content.decode("utf-8", errors="replace")
        content_type = response.headers.get("Content-Type", "")
        if "json" not in content_type:
            if response.ok:
                return text  # $metadata приходит как XML -- это нормально
            raise ODataError(response.status_code, text.strip()[:500], url)
        data = json.loads(text)
        if not response.ok or (isinstance(data, dict) and "odata.error" in data):
            message = ""
            if isinstance(data, dict):
                err = data.get("odata.error", {})
                msg = err.get("message")
                message = msg.get("value") if isinstance(msg, dict) else str(msg or err)
            raise ODataError(response.status_code, message or text[:500], url, data)
        return data

    # --------------------------------------------------------------- queries
    def entity_sets(self) -> list[str]:
        """Список опубликованных наборов сущностей из $metadata.

        Пустой список -- почти всегда не «нет прав», а незаданный состав
        стандартного интерфейса OData (см. INSTALL_1C.md).
        """
        raw = self._request("GET", "$metadata", params={"$format": None})
        if isinstance(raw, (dict, list)):
            return []
        root = ElementTree.fromstring(raw)
        return sorted(
            el.attrib["Name"]
            for el in root.iter()
            if el.tag.endswith("}EntitySet") and "Name" in el.attrib
        )

    def select(
        self,
        entity_set: str,
        *,
        filter: Optional[str] = None,
        select: Optional[list[str]] = None,
        top: Optional[int] = None,
        orderby: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if filter:
            params["$filter"] = filter
        if select:
            params["$select"] = ",".join(select)
        if top:
            params["$top"] = top
        if orderby:
            params["$orderby"] = orderby
        data = self._request("GET", entity_set, params=params)
        return list(data.get("value", [])) if isinstance(data, dict) else []

    def create(self, entity_set: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", entity_set, json_body=payload)

    def post_document(self, entity_set: str, ref_key: str, *, operational: bool = False) -> Any:
        """Проведение документа: отдельное действие, не поле Posted."""
        return self._request(
            "POST",
            f"{entity_set}(guid'{ref_key}')/Post",
            params={"PostingModeOperational": "true" if operational else "false"},
        )


class BridgeRepository:
    """Прикладной слой: знает, что такое контрагент и поступление на счёт."""

    def __init__(self, client: OneCODataClient, objects: Optional[ObjectMap] = None) -> None:
        self.client = client
        self.map = objects or ObjectMap()

    def doc_entity(self, direction: "Direction") -> str:
        return self.map.document_in if direction is Direction.IN else self.map.document_out

    def counterparties(self) -> list[dict[str, Any]]:
        return self.client.select(
            self.map.counterparties,
            select=["Ref_Key", "Description", "ИНН"],
            filter="DeletionMark eq false",
        )

    def cashflow_items(self) -> dict[str, str]:
        rows = self.client.select(
            self.map.cashflow_items, select=["Ref_Key", "Description"],
            filter="DeletionMark eq false",
        )
        return {row["Description"]: row["Ref_Key"] for row in rows}

    def bank_account_ref(self, account_number: str) -> Optional[str]:
        rows = self.client.select(
            self.map.bank_accounts,
            select=["Ref_Key", "НомерСчета"],
            filter=f"НомерСчета eq '{escape_literal(account_number)}'",
            top=1,
        )
        return rows[0]["Ref_Key"] if rows else None

    def find_by_op_key(self, direction: "Direction", op_key: str) -> Optional[dict[str, Any]]:
        """Единственный источник правды по идемпотентности."""
        rows = self.client.select(
            self.doc_entity(direction),
            select=["Ref_Key", "Number", "Date", self.map.op_key_field],
            filter=f"{self.map.op_key_field} eq '{escape_literal(op_key)}'",
            top=1,
        )
        return rows[0] if rows else None

    def create_payment_document(
        self,
        *,
        direction: "Direction",
        op_key: str,
        date: _dt.date,
        amount: Decimal,
        counterparty_ref: str,
        cashflow_item_ref: Optional[str],
        purpose: str,
        incoming_number: str,
        bank_account_ref: Optional[str] = None,
        post: bool = True,
    ) -> dict[str, Any]:
        f = self.map.doc_fields
        payload: dict[str, Any] = {
            f["date"]: format_date(date),
            f["amount"]: float(amount),
            f["counterparty"]: counterparty_ref,
            f["cashflow_item"]: cashflow_item_ref or EMPTY_GUID,
            f["purpose"]: purpose,
            f["incoming_number"]: incoming_number,
            f["incoming_date"]: format_date(date),
            self.map.op_key_field: op_key,
        }
        if bank_account_ref:
            payload["БанковскийСчет_Key"] = bank_account_ref
        entity = self.doc_entity(direction)
        created = self.client.create(entity, payload)
        if post and created.get("Ref_Key"):
            self.client.post_document(entity, created["Ref_Key"])
        return created
