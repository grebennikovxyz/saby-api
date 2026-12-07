"""Read accounting documents through the documented Saby JSON-RPC API."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from client import SabyClient, SabyError, rpc

ACCOUNT_TYPES = ("СменаККМ", "ДокОтгрИсх", "ДокОтгрВх", "СчетВх", "СчетИсх", "АвансОтчет", "ПриходныйОрдер", "РасходныйОрдер", "КассовыйДень")
STOCK_TYPES = ("ДокОтгрВх", "ДокОтгрИсх", "ВнутрПрм", "АктСписания", "АктИнв")


def redact(value: Any) -> Any:
    """Do not leak session IDs or short-lived access-bearing links into chat."""
    if isinstance(value, list):
        return [redact(x) for x in value]
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items() if not k.startswith("Ссылка") and k != "ИдентификаторСеанса"}
    return value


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
    return {"source": "Saby Бухгалтерия: документный API", "filter": {"document_type": args["document_type"], "date_from": args["date_from"], "date_to": args["date_to"]}, "result": redact(result), "note": "Одна страница. Для продолжения проверьте Навигация.ЕстьЕще."}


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
    return {"source": "Saby Бухгалтерия: документный API", "result": redact(result), "note": "Связанные документы можно прочитать по их идентификаторам."}


def report_time(value):
    for pattern in ("%d.%m.%Y %H.%M.%S", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(value, pattern)
        except (TypeError, ValueError):
            continue
    raise SabyError("Некорректная дата события отчётности.")


def regulator_kind(doc):
    if doc.get("Направление") != "Входящий":
        return None
    ext = doc.get("Расширение") or {}
    codes = {v for v in (doc.get("Тип"), doc.get("Подтип"), ext.get("ТипКомплекта"), ext.get("ПодТипКомплекта"), ext.get("ПодТип")) if isinstance(v, str)}
    if any(v.split("/")[0] in {"RequirementFNS", "ИстребованиеФНС"} or v in {"ОтчетФНС/1165013", "1165013", "ПрилТребНДС"} for v in codes):
        return "fns_demand"
    if "РассылкаЭО" in codes:
        return "agency_letter"
    return None


def same_organization(doc, args):
    org = party_fields(doc.get("НашаОрганизация") or {})
    if not org.get("ИНН"):
        raise SabyError("Saby не указал ИНН владельца документа отчётности.")
    return org["ИНН"] == args["inn"] and (not args.get("kpp") or org.get("КПП") == args["kpp"])


def notice_fields(doc):
    state = (doc.get("Состояние") or {}).get("Название")
    reply = {"требует ответа": "needs_response", "ожидает ответа": "needs_response",
             "ответ отправлен": "sent", "ответ принят": "sent"}.get(str(state).casefold(), "unknown")
    raw_due = (doc.get("Расширение") or {}).get("СрокОтвета")
    try:
        deadline = datetime.strptime(raw_due, "%d.%m.%Y").date().isoformat()
    except (ValueError, TypeError):
        deadline = None
    party = doc.get("Контрагент") or {}
    sender = party_fields(party)
    if not sender and isinstance(party.get("Описание"), str):
        sender = {"Название": party["Описание"]}
    return {"notice_kind": regulator_kind(doc), "organization": party_fields(doc.get("НашаОрганизация") or {}),
            "sender": sender, "document_due": doc.get("Срок") or None, "response_due": deadline, "reply_status": reply}


async def reporting_events(client: SabyClient, args: dict, *, notices_only=False):
    filt = registry_filter(args)
    start = report_time(filt.pop("ДатаС") + " 00.00.00")
    end = report_time(filt.pop("ДатаПо") + " 23.59.59")
    cursor = args.get("cursor")
    if cursor:
        start_at = report_time(cursor["event_at"])
        if not start <= start_at <= end:
            raise SabyError("Курсор события находится вне запрошенного периода.")
        start = start_at
        filt.update({"ИдентификаторСобытия": cursor["event_id"], "ИдентификаторДокумента": cursor["document_id"]})
    filt.update({"Навигация": {"РазмерСтраницы": str(args.get("page_size", 20))},
                 "ДатаВремяС": start.strftime("%d.%m.%Y %H.%M.%S"), "ДатаВремяПо": end.strftime("%d.%m.%Y %H.%M.%S"),
                 "ТолькоОтчетность": "Да", "ТолькоЭДО": "Нет"})
    result = await rpc(client, "СБИС.СписокИзменений", {"Фильтр": filt})
    rows, more = page_rows(result, "Документ")
    items = []
    next_cursor = None
    for row in rows:
        events = row.get("Событие")
        if not row.get("Идентификатор") or not isinstance(events, list) or not events:
            raise SabyError("Saby вернул документ отчётности без идентификатора или событий.")
        in_scope = same_organization(row, args)
        fields = notice_fields(row) if in_scope else {}
        for event in events:
            if not isinstance(event, dict) or not event.get("Идентификатор"):
                raise SabyError("В истории отчётности отсутствует идентификатор события.")
            when = report_time(event.get("ДатаВремя")).strftime("%d.%m.%Y %H.%M.%S")
            if more:
                next_cursor = {"document_id": row["Идентификатор"], "event_id": event["Идентификатор"], "event_at": when}
            if not in_scope:
                continue
            items.append({"document_id": row["Идентификатор"], "title": row.get("Название"), "direction": row.get("Направление"),
                          "status": (row.get("Состояние") or {}).get("Название"),
                          "event_id": event["Идентификатор"], "event_at": when, "event": event.get("Название"),
                          "group": (event.get("Группа") or {}).get("Название"),
                          **fields})
    if more and next_cursor == cursor:
        raise SabyError("Saby повторил курсор событий отчётности.")
    if notices_only:
        items = [item for item in items if item["notice_kind"] and (not args.get("reply_status") or item["reply_status"] == args["reply_status"])]
    return {"items": items, "has_more": more, "next_cursor": next_cursor}
