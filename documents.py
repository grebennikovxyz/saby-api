"""Read accounting documents through the documented Saby JSON-RPC API."""
from __future__ import annotations

from datetime import date
import json
from typing import Any

import httpx
from client import SabyClient, SabyError

URL = "https://online.sbis.ru/service/?srv=1"
METHODS = {"СБИС.СписокДокументов", "СБИС.ПрочитатьДокумент", "СБИС.СписокДокументовПоСобытиям", "СБИС.СписокНашихОрганизаций"}


def redact(value: Any) -> Any:
    """Do not leak session IDs or short-lived access-bearing links into chat."""
    if isinstance(value, list):
        return [redact(x) for x in value]
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items() if not k.startswith("Ссылка") and k != "ИдентификаторСеанса"}
    return value


async def rpc(client: SabyClient, method: str, params: dict) -> Any:
    if method not in METHODS:
        raise SabyError("Метод документного API не разрешён.")
    token = await client.get_token()
    try:
        response = await client.http.post(URL, headers={"X-SBISAccessToken": token, "Content-Type": "application/json-rpc;charset=utf-8"}, content=json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1}, ensure_ascii=False).encode("utf-8"))
    except httpx.HTTPError:
        raise SabyError("Ошибка связи с документным API Saby.") from None
    try:
        data = response.json()
    except ValueError:
        raise SabyError(f"Документный API Saby вернул HTTP {response.status_code} и ответ не в формате JSON.") from None
    if not isinstance(data, dict):
        raise SabyError("Неверная структура ответа документного API Saby.")
    if "error" in data:
        error = data["error"]
        code = error.get("code") if isinstance(error, dict) else None
        raise SabyError(f"Документный API Saby вернул ошибку (HTTP {response.status_code}, код {code}). Проверьте права и тип документа.")
    if not 200 <= response.status_code < 300 or "result" not in data:
        raise SabyError(f"Документный API Saby не вернул результат (HTTP {response.status_code}).")
    return redact(data["result"])


def date_filter(value: str) -> str:
    try:
        return date.fromisoformat(value).strftime("%d.%m.%Y")
    except ValueError:
        raise SabyError("Укажите корректную дату в формате ГГГГ-ММ-ДД.") from None


def organization_filter(args: dict) -> dict:
    filt = {"Навигация": {"Страница": str(args.get("page", 0)), "РазмерСтраницы": str(args.get("page_size", 20))}}
    inn = args.get("inn")
    if inn:
        filt["НашаОрганизация"] = {"СвЮЛ" if len(inn) == 10 else "СвФЛ": {"ИНН": inn}}
        if args.get("kpp"):
            if len(inn) != 10:
                raise SabyError("КПП можно указать только для организации с 10-значным ИНН.")
            filt["НашаОрганизация"]["СвЮЛ"]["КПП"] = args["kpp"]
    elif args.get("kpp"):
        raise SabyError("Для фильтра по КПП укажите ИНН организации.")
    return filt


def registry_filter(args: dict) -> dict:
    start = date_filter(args["date_from"])
    end = date_filter(args["date_to"])
    if args["date_from"] > args["date_to"]:
        raise SabyError("Начало периода должно быть не позже конца.")
    return {**organization_filter(args), "ДатаС": start, "ДатаПо": end}


def party_fields(party: dict) -> dict:
    info = party.get("СвЮЛ") or party.get("СвФЛ") or {}
    return {key: info[key] for key in ("ИНН", "КПП", "Название", "НазваниеПолное", "Фамилия", "Имя", "Отчество", "КодФилиала") if info.get(key)}


def page_rows(result, key):
    if not isinstance(result, dict):
        raise SabyError("Saby вернул неполный ответ списка.")
    rows, navigation = result.get(key), result.get("Навигация")
    more = navigation.get("ЕстьЕще") if isinstance(navigation, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows) or more not in ("Да", "Нет") or (not rows and more == "Да"):
        raise SabyError("Saby вернул неполную страницу списка.")
    return rows, more == "Да"


async def list_organizations(client: SabyClient, args: dict) -> dict:
    result = await rpc(client, "СБИС.СписокНашихОрганизаций", {"Фильтр": organization_filter(args)})
    rows, more = page_rows(result, "НашаОрганизация")
    items = [{**party_fields(row), "edo_connected": {"Да": True, "Нет": False}.get(row.get("ДокументооборотПодключен"))} for row in rows]
    return {"source": "Saby / Наши организации", "items": items, "has_more": more,
            "next_page": args.get("page", 0) + 1 if more else None}


async def list_documents(client: SabyClient, args: dict) -> Any:
    filt = {**registry_filter(args), "Тип": args["document_type"]}
    result = await rpc(client, "СБИС.СписокДокументов", {"Фильтр": filt})
    return {"source": "Saby Бухгалтерия: документный API", "filter": {"document_type": args["document_type"], "date_from": args["date_from"], "date_to": args["date_to"]}, "result": result, "note": "Одна страница; проверяйте Навигация.ЕстьЕще. ДокОтгрИсх включает не только розничные реализации. Сумма СменаККМ не доказана как выручка карточки смены."}


async def list_incoming(client: SabyClient, args: dict) -> dict:
    return await event_registry(client, args, "Входящие")


async def event_registry(client: SabyClient, args: dict, registry: str) -> dict:
    time_key, party_key = {
        "Входящие": ("received_at", "sender"),
        "Отправленные": ("sent_at", "recipient"),
        "Ответы контрагента": ("event_at", "counterparty"),
    }[registry]
    filt = {**registry_filter(args), "ТипРеестра": registry}
    result = await rpc(client, "СБИС.СписокДокументовПоСобытиям", {"Фильтр": filt})
    rows, more = page_rows(result, "Реестр")
    items = []
    for row in rows:
        doc = row.get("Документ")
        if not isinstance(doc, dict) or not doc.get("Идентификатор"):
            raise SabyError("В реестре отсутствует идентификатор документа.")
        items.append({"document_id": doc["Идентификатор"], time_key: row.get("ДатаВремя"),
                      "title": doc.get("Название"), "number": doc.get("Номер"), "type": doc.get("Тип"),
                      "status": (row.get("Состояние") or {}).get("Название"), "organization": party_fields(doc.get("НашаОрганизация") or {}),
                      party_key: party_fields(doc.get("Контрагент") or {})})
    return {"source": f"Saby ЭДО / {registry}", "items": items, "has_more": more,
            "next_page": args.get("page", 0) + 1 if more else None}


async def read_document(client: SabyClient, args: dict) -> Any:
    result = await rpc(client, "СБИС.ПрочитатьДокумент", {"Документ": {"Идентификатор": args["document_id"]}})
    return {"source": "Saby Бухгалтерия: документный API", "result": result, "note": "Идентификаторы оснований и следствий можно прочитать отдельно. Доступные поля и суммы документа не обязательно равны карточке розничной смены."}
