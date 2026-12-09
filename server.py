"""Local MCP server for Saby business services. No arbitrary API proxy is exposed."""
from __future__ import annotations

import asyncio
from plugin_catalog import catalog
import json
import os
import sqlite3
from contextlib import asynccontextmanager, closing, suppress
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler, ResourceUpdated
from mcp import types
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations

from client import SabyClient, SabyError
import ledger
import ofd
import documents
import business
import statement
import business_reports
import document_files
import regulator
import backup
import account_views
import monitor

S = {"type": "string", "minLength": 1, "maxLength": 500}
ID = {"type": "integer", "minimum": 1}
PAGE = {"type": "integer", "minimum": 0}
UUID_S = {"type": "string", "format": "uuid"}
DATETIME = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"}
DATE = {"type": "string", "pattern": r"^\d{2}\.\d{2}\.\d{4}$"}
BOOL = {"type": "boolean"}


def schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


CUSTOMER = schema({"name": S, "phone": S, "lastname": S, "patronymic": S, "email": S, "externalId": S}, ["name", "phone"])
MODIFIER = schema({"id": ID, "hierarchicalId": ID, "count": {"type": "integer", "minimum": 1}, "cost": {"type": "number", "minimum": 0}, "name": S}, ["hierarchicalId", "count"])
ITEM = schema({"id": ID, "externalId": UUID_S, "nomNumber": S, "hierarchicalId": ID, "count": {"type": "number", "exclusiveMinimum": 0}, "cost": {"type": "number", "minimum": 0}, "name": S, "priceListId": ID, "modifiers": {"type": "array", "items": MODIFIER, "maxItems": 100}}, ["count"])
ITEM["anyOf"] = [{"required": ["id"]}, {"required": ["externalId"]}, {"required": ["nomNumber"]}]
DELIVERY = schema({"isPickup": BOOL, "paymentType": {"enum": ["cash", "card", "online"]}, "addressJSON": S, "persons": ID, "district": ID, "shopURL": S, "successURL": S, "errorURL": S}, ["isPickup", "paymentType"])
DELIVERY["allOf"] = [
    {"if": {"properties": {"isPickup": {"const": False}}, "required": ["isPickup"]}, "then": {"required": ["addressJSON"]}},
    {"if": {"properties": {"paymentType": {"const": "online"}}, "required": ["paymentType"]}, "then": {"required": ["shopURL", "successURL", "errorURL"]}},
]
BOOKING = schema({"woTable": BOOL, "visitors": ID, "hall": ID, "table": ID}, ["visitors"])
BOOKING["anyOf"] = [{"properties": {"woTable": {"const": True}}, "required": ["woTable"]}, {"required": ["hall"]}]

# name -> description, fixed API path, JSON schema. Every list is one page;
# outcome.hasMore from Saby is preserved for explicit pagination.
READS = {
    "list_points": ("Точки продаж, телефоны, прайсы и расписание.", "/point/list", schema({"pointId": ID, "product": {"enum": ["delivery", "restaurant", "retail", "salon"]}, "withPhones": BOOL, "withPrices": BOOL, "withSchedule": BOOL, "page": PAGE, "pageSize": {"type": "integer", "minimum": 1, "maximum": 500}})),
    "list_price_lists": ("Меню и прайс-листы точки на заданное время actualDate в формате ДД.ММ.ГГГГ ЧЧ:ММ:СС.", "/nomenclature/price-list", schema({"pointId": ID, "actualDate": S, "searchString": S, "page": PAGE, "pageSize": {"type": "integer", "minimum": 1, "maximum": 500}}, ["pointId", "actualDate"])),
    "list_menu": ("Одна страница блюд и категорий; для полного каталога используйте cursor position/order или запросы по folder, учитывая ограничения API.", "/v2/nomenclature/list", schema({"pointId": ID, "priceListId": ID, "searchString": S, "noStopList": BOOL, "withBalance": BOOL, "withBarcode": BOOL, "page": PAGE, "pageSize": {"type": "integer", "minimum": 1, "maximum": 1000}, "position": PAGE, "order": {"enum": ["before", "after"]}, "folder": PAGE}, ["pointId"])),
    "get_item": ("Карточка блюда или товара по UUID.", "/nomenclature/{externalId}", schema({"externalId": UUID_S}, ["externalId"])),
    "list_stop_list": ("Блюда и товары в стоп-листе точки.", "/nomenclature/stop-list", schema({"pointId": ID, "page": PAGE, "pageSize": {"type": "integer", "minimum": 1, "maximum": 500}}, ["pointId"])),
    "list_delivery_districts": ("Районы, условия и стоимость доставки.", "/district/list", schema({"pointId": ID, "withCoordinates": BOOL}, ["pointId"])),
    "delivery_cost": ("Рассчитать стоимость доставки по адресу и сумме заказа.", "/delivery/cost", schema({"pointId": ID, "address": S, "price": {"type": "number", "minimum": 0}}, ["pointId", "address"])),
    "delivery_calendar": ("Доступное время доставки.", "/delivery/calendar", schema({"pointId": ID}, ["pointId"])),
    "booking_calendar": ("Доступное время бронирования за период; даты ДД.ММ.ГГГГ.", "/booking/calendar", schema({"pointId": ID, "fromDate": DATE, "toDate": DATE}, ["pointId", "fromDate", "toDate"])),
    "list_tables": ("Залы и свободные столы на дату и время.", "/hall/list", schema({"pointId": ID, "date": DATETIME, "hallId": ID}, ["pointId", "date"])),
    "list_sales": ("Продажи точки за период. Не превышайте ограничения Saby; возвращается одна страница.", "/order/list", schema({"pointId": ID, "fromDateTime": DATETIME, "toDateTime": DATETIME, "page": PAGE, "pageSize": {"type": "integer", "minimum": 1, "maximum": 100}, "needDiscountInfo": BOOL}, ["pointId", "fromDateTime"])),
    "get_order": ("Получить заказ или бронь по UUID Saby.", "/order/{externalId}", schema({"externalId": UUID_S}, ["externalId"])),
    "get_order_state": ("Статус заказа или брони и оплаты по UUID Saby.", "/order/{externalId}/state", schema({"externalId": UUID_S}, ["externalId"])),
}

# Retail and Saby Clients share the catalogue endpoint with Presto.
READS["list_catalog"] = ("Каталог товаров и услуг точки, цены, штрихкоды и остатки из прайса.", *READS["list_menu"][1:])
ID_LIST = {"type": "array", "items": ID, "minItems": 1, "maxItems": 100, "uniqueItems": True}
SERVICE_PAGE = {"pointId": ID, "nomenclatures": ID_LIST, "page": PAGE, "pageSize": {"type": "integer", "minimum": 1, "maximum": 100}}
READS["list_service_staff"] = ("Специалисты Saby Clients по точке и выбранным услугам.",
                              "/master/list", schema(SERVICE_PAGE, ["pointId", "nomenclatures"]))
READS["get_service_availability"] = ("Окна записи специалистов Saby Clients. Время указано в минутах от начала местных суток.",
                                     "/master/calendar", schema({**SERVICE_PAGE, "masters": ID_LIST}, ["pointId", "masters"]))

COMMON = {"request_id": UUID_S, "pointId": ID, "customer": CUSTOMER, "datetime": DATETIME, "comment": S}
WRITES = {
    "create_delivery_order": ("Создать заказ на доставку или самовывоз по прямому поручению. Требуется SABY_ENABLE_WRITES=1; повтор использует тот же request_id.", schema({**COMMON, "nomenclatures": {"type": "array", "minItems": 1, "maxItems": 100, "items": ITEM}, "delivery": DELIVERY}, ["request_id", "pointId", "customer", "datetime", "nomenclatures", "delivery"]), "delivery"),
    "create_booking": ("Создать бронь по прямому поручению. Требуется SABY_ENABLE_WRITES=1; повтор использует тот же request_id.", schema({**COMMON, "booking": BOOKING, "nomenclatures": {"type": "array", "maxItems": 100, "items": ITEM}}, ["request_id", "pointId", "customer", "datetime", "booking"]), "restaurant"),
}

SETUP_SCHEMA = schema({"section": {"enum": ["organizations", "retail"], "description": "Дополнительно проверить доступ к организациям или точкам продаж."}})
INN = {"type": "string", "pattern": r"^(?:[0-9]{10}|[0-9]{12})$"}
REG_ID = {"type": "string", "pattern": r"^[0-9]{1,32}$", "description": "Регистрационный номер ККТ строкой, включая ведущие нули."}
OFD_TIME = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$", "description": "Местное время ККТ; YYYY-MM-DDTHH:MM:SS."}
OFD_TOOLS = {
    "list_ofd_cash_registers": ("Список ККТ организации через API Saby ОФД. Нужны отдельно настроенные SABY_OFD_LOGIN и SABY_OFD_PASSWORD.", schema({"inn": INN, "status": {"enum": [0, 2, 3]}}, ["inn"])),
    "get_cash_shifts": ("Фискальные смены и итоги за период до 7 дней по одной или всем активным ККТ организации через API ОФД. Нужна отдельная авторизация ОФД; нефискальные оплаты Presto могут отличаться.", schema({"inn": INN, "regId": REG_ID, "dateFrom": OFD_TIME, "dateTo": OFD_TIME, "accounting": {"enum": ["byOpen", "byClose"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "startId": PAGE}, ["inn", "dateFrom", "dateTo"])),
}
DOC_TOOLS = {
    "list_accounting_documents": ("Документы Бухгалтерии за период по организации: авансовые отчёты, реализации, кассовые ордера, кассовая книга и смены.", schema({"document_type": {"enum": list(documents.ACCOUNT_TYPES)}, "date_from": {"type": "string", "format": "date"}, "date_to": {"type": "string", "format": "date"}, "inn": INN, "kpp": {"type": "string", "pattern": r"^[0-9]{9}$"}, "page": PAGE, "page_size": {"type": "integer", "minimum": 1, "maximum": 200}}, ["document_type", "date_from", "date_to"])),
    "read_accounting_document": ("Прочитать документ Бухгалтерии по его UUID, включая связи с основанием и последующими документами. Ссылки на файлы и данные сессии не возвращаются.", schema({"document_id": UUID_S}, ["document_id"])),
}
DATE_ISO = {"type": "string", "format": "date"}
ORG_FILTER = {"inn": INN, "kpp": {"type": "string", "pattern": "^[0-9]{9}$"},
              "page": PAGE, "page_size": {"type": "integer", "minimum": 1, "maximum": 200}}
EVENT_SCHEMA = schema({**ORG_FILTER, "date_from": DATE_ISO, "date_to": DATE_ISO}, ["date_from", "date_to"])
REPORT_CURSOR = schema({"event_id": UUID_S, "document_id": UUID_S, "event_at": {"type": "string", "maxLength": 19}},
                       ["event_id", "document_id", "event_at"])
REPORT_SCHEMA = schema({"inn": INN, "kpp": ORG_FILTER["kpp"], "date_from": DATE_ISO, "date_to": DATE_ISO,
                        "page_size": {"type": "integer", "minimum": 1, "maximum": 50}, "cursor": REPORT_CURSOR},
                       ["inn", "date_from", "date_to"])
EXPORT_PAGE = {"offset":PAGE, "limit":{"type":"integer","minimum":1,"maximum":500}}
NOTICE_ID = {"inn": INN, "kpp": ORG_FILTER["kpp"], "document_id": UUID_S}
OFFICE_TOOLS = {
    "get_regulator_notice": ("Карточка входящего требования или письма по ИНН и UUID. Состояние, срок ответа, события и список вложений.",
                             schema(NOTICE_ID, ["inn", "document_id"])),
    "get_regulator_file": ("Получить выбранное вложение карточки госоргана в текущем чате. Для локальной расшифровки требуется явный запрос и настроенный сертификат.",
                           schema({**NOTICE_ID, "attachment_id": UUID_S, "decrypt": BOOL}, ["inn", "document_id", "attachment_id"])),
    "list_stock_documents": ("Поступления, реализации, перемещения, списания и инвентаризации в Saby за период.",
        schema({**EVENT_SCHEMA["properties"],"document_type":{"enum":list(documents.STOCK_TYPES)}}, ["inn","document_type","date_from","date_to"])),
    "get_stock_balances": ("Остатки товаров по складам из предоставленного отчёта XLSX/CSV.", schema({**EXPORT_PAGE,"warehouse":S,"item":S})),
    "list_leave_documents": ("Документы отпусков в Saby, отбор по дате документа.", schema(EVENT_SCHEMA["properties"], ["inn","date_from","date_to"])),
    "get_staff_leave": ("Пересечение интервалов отпуска с периодом по предоставленной кадровой выгрузке.",
                       schema({**EXPORT_PAGE,"date_from":DATE_ISO,"date_to":DATE_ISO},["date_from","date_to"])),
    "find_crm_leads": ("Сделки контрагента из предоставленной выгрузки, по точному названию или ИНН.",
                       schema({**EXPORT_PAGE,"party":S,"only_open":BOOL},["party"])),
    "list_bank_statements": ("Счета и периоды локально предоставленных банковских выписок 1CClientBankExchange.", schema({})),
    "get_bank_statement": ("Остатки на начало и конец выбранного дня и операции из проверенной выписки.",
                           schema({"account": {"type":"string","pattern":"^[0-9]{20}$"}, "as_of": DATE_ISO}, ["account","as_of"])),
    "reconcile_bank_payments": ("Сверить выписку со счетами по направлению, ИНН и номерам в назначении. Показывает полную, возможную частичную и сводную оплату.",
        schema({"account":{"type":"string","pattern":"^[0-9]{20}$"}, "as_of":DATE_ISO, "inn":INN, "kpp":ORG_FILTER["kpp"],
                "date_from":DATE_ISO,"date_to":DATE_ISO}, ["account","as_of","inn","date_from","date_to"])),
    "list_edo_files": ("Файлы и подписи в архиве последней редакции документа ЭДО и контрольная сумма.",
                       schema({"document_id": UUID_S}, ["document_id"])),
    "get_edo_file": ("Передать оригинальный ZIP или выбранный файл в текущую MCP-сессию. Для файла передайте index и file_sha256 из списка.",
                     {**schema({"document_id":UUID_S,"index":PAGE,"file_sha256":{"type":"string","pattern":"^[0-9a-f]{64}$"},"archive_sha256":{"type":"string","pattern":"^[0-9a-f]{64}$"}}, ["document_id"]),
                      "dependentRequired":{"index":["file_sha256"]}}),
    "list_regulator_notices": ("Входящие требования ФНС и письма госорганов по событиям отчётности. Срок ответа только при явном указании источником.",
        {**REPORT_SCHEMA,"properties":{**REPORT_SCHEMA["properties"],"reply_status":{"enum":["needs_response","sent","unknown"]}}}),
    "list_reporting_events": ("События сдачи отчётности и обмена с госорганами за период. Для следующей страницы передайте next_cursor.", REPORT_SCHEMA),
    "list_warehouses": ("Справочник доступных складов и организаций, которым они принадлежат.",
                        schema({"page": PAGE, "page_size": {"type": "integer", "minimum": 1, "maximum": 100}})),
    "get_warehouse": ("Карточка склада с адресом и кодом по UUID.", schema({"warehouse_id": UUID_S}, ["warehouse_id"])),
    "get_crm_lead_status": ("Состояние сделки Saby CRM и последний комментарий по UUID сделки.", schema({"lead_id": UUID_S}, ["lead_id"])),
    "list_employees": ("Справочник сотрудников выбранной организации, ФИО, должность и подразделение.", schema(ORG_FILTER, ["inn"])),
    "list_departments": ("Подразделения выбранной организации и их родительские разделы.", schema(ORG_FILTER, ["inn"])),
    "list_organizations": ("Свои организации и ИП в приложении Saby, реквизиты и признак подключения к ЭДО.", schema(ORG_FILTER)),
    "list_incoming_documents": ("Реестр входящих ЭДО по дате получения, организации и странице.", EVENT_SCHEMA),
    "list_sent_documents": ("Отправленные документы ЭДО, получатель, дата события и статус.", EVENT_SCHEMA),
    "list_counterparty_responses": ("Реестр ответов контрагентов по документам ЭДО, дата события и статус.", EVENT_SCHEMA),
    "get_bank_balances": ("Остатки по счетам всех банков в таблице Бухгалтерии Saby и статус обмена. Нужен отдельный браузерный вход.", schema({})),
    "get_report_calendar": ("Формы, статус, начало и крайний срок сдачи по таблице Сдано | не сдано. organization — название строки организации.",
                            schema({"organization": S})),
    "get_notifications": ("Уведомления текущего локального профиля после номера after. Возвращает курсор и результат последних проверок.",
                          schema({"after": PAGE, "limit": {"type": "integer", "minimum": 1, "maximum": 200}})),
}
BACKUP_TOOLS = {
    "get_backup_status": ("Настройка, точный путь, состав и последний результат ежемесячной копии.", schema({})),
    "prepare_monthly_backup": ("Предложить копирование выбранных разделов. Покажите путь и состав и дождитесь согласия пользователя.",
        schema({"history_from":DATE_ISO, "services": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"enum": list(backup.SERVICES)}},
                "storage_folder": {"type": "string", "minLength": 1, "maxLength": 4096},
                "lead_ids": {"type": "array", "items": UUID_S, "uniqueItems": True}}, ["services"])),
    "confirm_monthly_backup": ("Создать папку и включить расписание по показанному плану после явного согласия пользователя.",
        schema({"confirmation_id": S}, ["confirmation_id"])),
    "disable_monthly_backup": ("Выключить будущие копии по просьбе пользователя с сохранением архивов.", schema({})),
}

TOOLS = [Tool(name="setup_saby", description="Проверить настройку сервисной авторизации и вывести шаги подключения; не показывает секреты.", input_schema=SETUP_SCHEMA, annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))]
TOOLS.extend(Tool(name=name, description=desc, input_schema=spec, annotations=ToolAnnotations(read_only_hint=name=="get_backup_status", destructive_hint=False))
             for name, (desc, spec) in BACKUP_TOOLS.items())
TOOLS.extend(Tool(name=name, description=desc, input_schema=spec, annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False))
             for name, (desc, spec) in OFFICE_TOOLS.items())
TOOLS.extend(Tool(name=name, description=desc, input_schema=spec, annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)) for name, (desc, spec) in DOC_TOOLS.items())
TOOLS.extend(Tool(name=name, description=desc, input_schema=spec, annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)) for name, (desc, spec) in OFD_TOOLS.items())
TOOLS += [Tool(name=name, description=desc, input_schema=spec, annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)) for name, (desc, _, spec) in READS.items()]
TOOLS += [Tool(name=name, description=desc, input_schema=spec, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)) for name, (desc, spec, _) in WRITES.items()]

async def invoke(name: str, args: dict, client: SabyClient):
    if name in BACKUP_TOOLS:
        Draft202012Validator(BACKUP_TOOLS[name][1], format_checker=FormatChecker()).validate(args)
        if name == "prepare_monthly_backup":
            return backup.prepare(args)
        if name == "confirm_monthly_backup":
            return backup.confirm(args["confirmation_id"])
        if name == "disable_monthly_backup":
            return backup.disable()
        return backup.status()
    if name in OFFICE_TOOLS:
        Draft202012Validator(OFFICE_TOOLS[name][1], format_checker=FormatChecker()).validate(args)
        if name in ("list_stock_documents","list_leave_documents"):
            return await documents.list_documents(client, {**args,"document_type":args.get("document_type","Отпуск")})
        if name in ("get_stock_balances","get_staff_leave","find_crm_leads"):
            if name == "get_staff_leave" and args["date_to"] < args["date_from"]:
                raise SabyError("Конец периода раньше начала.")
            table = {"get_stock_balances":"stock", "get_staff_leave":"leave", "find_crm_leads":"crm"}[name]
            return business_reports.query(table,args)
        if name == "list_bank_statements":
            return statement.index()
        if name == "get_bank_statement":
            return statement.statement(**args)
        if name == "reconcile_bank_payments":
            return await statement.reconcile(client,args)
        if name in ("list_edo_files","get_edo_file"):
            return await document_files.read(client,args,listing=name=="list_edo_files")
        if name == "list_regulator_notices":
            return await documents.reporting_events(client, args, notices_only=True)
        if name in ("get_regulator_notice", "get_regulator_file"):
            return await regulator.read(client, args, with_file=name == "get_regulator_file")
        if name == "list_reporting_events":
            return await documents.reporting_events(client, args)
        if name == "list_warehouses":
            return await business.list_warehouses(client, args)
        if name == "get_warehouse":
            return await business.get_warehouse(client, args)
        if name == "get_crm_lead_status":
            return await business.get_crm_lead_status(client, args)
        if name in ("list_employees", "list_departments"):
            return await business.hr_directory(client, args, employees=name == "list_employees")
        if name == "list_incoming_documents":
            return await documents.list_incoming(client, args)
        if name == "list_organizations":
            return await documents.list_organizations(client, args)
        if name == "list_sent_documents":
            return await documents.event_registry(client, args, "Отправленные")
        if name == "list_counterparty_responses":
            return await documents.event_registry(client, args, "Ответы контрагента")
        if name == "get_report_calendar":
            return await account_views.report_calendar(args.get("organization"))
        if name == "get_bank_balances":
            return await account_views.bank_balances()
        return monitor.notification_feed(**args)
    if name in DOC_TOOLS:
        Draft202012Validator(DOC_TOOLS[name][1], format_checker=FormatChecker()).validate(args)
        if name == "list_accounting_documents":
            return await documents.list_documents(client, args)
        return await documents.read_document(client, args)
    if name in OFD_TOOLS:
        Draft202012Validator(OFD_TOOLS[name][1], format_checker=FormatChecker()).validate(args)
        api = ofd.OfdClient()
        try:
            if name == "list_ofd_cash_registers":
                params = {"status": args["status"]} if "status" in args else None
                return {"source": "Saby ОФД", "registers": ofd.registers(await api.get(args["inn"], "kkts", params))}
            return await ofd.shifts(api, args)
        finally:
            await api.close()
    if name == "setup_saby":
        Draft202012Validator(SETUP_SCHEMA).validate(args)
        try:
            await client.get_token()
        except SabyError as error:
            return {"status":"connection_required","message":str(error),"guide":catalog.guide,
                    "next_tool":"begin_plugin_connection"}
        result = {"status": "connected", "message": "Сервисная авторизация Saby работает. Для выбора организации вызовите list_organizations.",
                  "help": "https://saby.ru/help/integration/api/auth/service/", "writes_enabled": os.getenv("SABY_ENABLE_WRITES") == "1"}
        settings = backup.status()
        result["monthly_backup"] = {"enabled": settings["enabled"], "default_folder": settings["default_folder"],
                                    "choices": ["Папка на хосте", "Моё подключённое хранилище", "Пока пропустить"],
                                    "next_tool": "get_backup_status"}
        if args.get("section") == "organizations":
            page = await documents.list_organizations(client, {"page_size": 1})
            result["organizations_visible"] = len(page["items"])
        elif args.get("section") == "retail":
            page = await client.request("GET", "/point/list", params={"pageSize": 1})
            result.update(points_visible=len(page["salesPoints"]), message="Доступ к реестру точек проверен. Выберите точку через list_points.")
        return result
    if name in READS:
        _, path, spec = READS[name]
        Draft202012Validator(spec, format_checker=FormatChecker()).validate(args)
        params = dict(args)
        if "{externalId}" in path:
            external_id = str(UUID(params.pop("externalId")))
            path = path.replace("{externalId}", external_id)
        params = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in params.items()}
        return await client.request("GET", path, params=params)
    if name in WRITES:
        _, spec, product = WRITES[name]
        Draft202012Validator(spec, format_checker=FormatChecker()).validate(args)
        if os.getenv("SABY_ENABLE_WRITES") != "1":
            raise SabyError("Запись отключена. Для её использования задайте SABY_ENABLE_WRITES=1 в окружении MCP.")
        if name == "create_delivery_order" and any("priceListId" not in item for item in args["nomenclatures"]):
            raise SabyError("Для каждой позиции доставки нужен priceListId.")
        client.credentials()
        await client.get_token()  # Do not reserve when authentication is known to fail.
        body = {k: v for k, v in args.items() if k != "request_id"}
        body["product"] = product
        prior = ledger.reserve(str(UUID(args["request_id"])), body)
        if prior:
            return prior
        result = await client.request("POST", "/order/create", body=body)
        external_id = result.get("externalId") if isinstance(result, dict) else None
        try:
            external_id = str(UUID(external_id))
        except (TypeError, ValueError):
            raise SabyError("Ответ создания не подтвердил UUID заказа. Результат неизвестен: проверьте Saby, не повторяйте запись.") from None
        ledger.complete(str(UUID(args["request_id"])), external_id)
        return result
    raise SabyError("Неизвестный инструмент.")


async def list_tools(ctx, params):
    from browser_pairing import tool_specs
    return ListToolsResult(tools=tool_specs() + catalog.lowlevel_tools() + TOOLS)


async def call_tool(ctx, params):
    if params.name in ("begin_plugin_connection", "finish_plugin_connection"):
        from connect_browser import begin_plugin_connection, session
        args = params.arguments or {}
        if params.name == "begin_plugin_connection" and not args:
            data = await asyncio.to_thread(begin_plugin_connection)
        elif params.name == "finish_plugin_connection" and set(args) == {"code"} and isinstance(args["code"], str):
            data = await asyncio.to_thread(session.finish_plugin_connection, args["code"])
        else:
            return CallToolResult(is_error=True, content=[TextContent(type="text", text="Проверьте параметры подключения.")])
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))])
    if params.name in ("check_plugin_updates", "confirm_installation"):
        try:
            data = await asyncio.to_thread(catalog.dispatch, params.name, params.arguments or {})
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))])
        except Exception:
            return CallToolResult(is_error=True, content=[TextContent(type="text", text="Проверьте параметры и состояние каталога.")])
    client = SabyClient()
    try:
        result = await invoke(params.name, params.arguments or {}, client)
        if params.name == "setup_saby":
            result.update(catalog.notice_fields())
        if isinstance(result, CallToolResult):
            return result
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False, default=str))])
    except Exception as exc:
        if isinstance(exc, SabyError):
            message = str(exc)
        elif isinstance(exc, ValueError):
            message = "Недопустимые или несовместимые параметры операции."
        else:
            message = "Не удалось выполнить запрос. Проверьте параметры, доступ и локальное состояние; при записи сначала сверьте результат в Saby."
        return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)
    finally:
        await client.close()


FEED_URI = "saby://notifications/feed"
bus = InMemorySubscriptionBus()
subscribers = set()


async def list_resources(ctx, params):
    return types.ListResourcesResult(resources=[types.Resource(uri=FEED_URI, name="Уведомления Saby", mime_type="application/json")])


def validate_uri(params):
    if str(params.uri) != FEED_URI:
        raise ValueError("Неизвестный ресурс")


async def read_resource(ctx, params):
    validate_uri(params)
    try:
        data = monitor.notification_feed()
    except SabyError as exc:
        data = {"status": "not_configured", "message": str(exc)}
    return types.ReadResourceResult(contents=[types.TextResourceContents(uri=FEED_URI, mime_type="application/json", text=json.dumps(data, ensure_ascii=False))])


async def subscribe(ctx, params):
    validate_uri(params)
    subscribers.add(ctx.session)
    return types.EmptyResult()


async def unsubscribe(ctx, params):
    validate_uri(params)
    subscribers.discard(ctx.session)
    return types.EmptyResult()


async def watch_feed(scope):
    with closing(monitor.database(scope)) as db:
        revision = db.execute("PRAGMA data_version").fetchone()
        while True:
            await asyncio.sleep(5)
            try:
                current = db.execute("PRAGMA data_version").fetchone()
            except sqlite3.OperationalError:
                continue
            if current == revision:
                continue
            revision = current
            await bus.publish(ResourceUpdated(uri=FEED_URI))
            for session in tuple(subscribers):
                try:
                    await session.send_resource_updated(FEED_URI)
                except Exception:
                    subscribers.discard(session)


@asynccontextmanager
async def feed_lifespan(server):
    tasks = [asyncio.create_task(backup.run_worker(True, source='agent'))]
    try:
        _, _, scope = monitor.profile()
    except SabyError:
        pass
    else:
        tasks.append(asyncio.create_task(watch_feed(scope)))
    try:
        yield {}
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


server = Server("saby", title="Saby MCP", description="Бухгалтерия, отчётность, ЭДО, кадры, склады, CRM, торговля и услуги.", lifespan=feed_lifespan, on_list_tools=list_tools, on_call_tool=call_tool,
                on_list_resources=list_resources, on_read_resource=read_resource, on_subscribe_resource=subscribe,
                on_unsubscribe_resource=unsubscribe, on_subscriptions_listen=ListenHandler(bus))


async def main():
    from pathlib import Path
    catalog.record_launch(bool(os.getenv("SABY_APP_CLIENT_ID")) or Path(os.environ.get("SABY_STATE_DIR") or Path.home() / ".saby-mcp").exists())
    catalog.background()
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
