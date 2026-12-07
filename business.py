"""Read warehouse, CRM and HR directories using the service user's permissions."""
from client import SabyClient, SabyError, rpc
from documents import organization_filter, page_rows


def fields(row, names):
    return {name: row[name] for name in names if name in row}


def warehouse(row):
    if not isinstance(row, dict) or not row.get("id"):
        raise SabyError("Saby вернул карточку склада без идентификатора.")
    item = fields(row, ("id", "name", "code", "address"))
    org = row.get("organization")
    if isinstance(org, dict):
        item["organization"] = fields(org, ("inn", "kpp", "branchCode"))
    return item


async def list_warehouses(client: SabyClient, args: dict):
    page = args.get("page", 0)
    result = await rpc(client, "sabyWarehouse.List", {"filter": {"page": page, "limit": args.get("page_size", 20)}})
    if not isinstance(result, dict) or not isinstance(result.get("warehouses"), list) or type(result.get("hasMore")) is not bool:
        raise SabyError("Неполная страница справочника складов.")
    more = result["hasMore"]
    if more and not result["warehouses"]:
        raise SabyError("Saby сообщил о продолжении списка складов при пустой странице.")
    return {"items": [warehouse(row) for row in result["warehouses"]], "has_more": more, "next_page": page + 1 if more else None}


async def get_warehouse(client: SabyClient, args: dict):
    return warehouse(await rpc(client, "sabyWarehouse.Read", {"requisites": {"id": args["warehouse_id"]}}))


async def get_crm_lead_status(client: SabyClient, args: dict):
    record = await rpc(client, "CRMLead.getLeadStatus", {"ИдентификаторДокумента": args["lead_id"]})
    if not isinstance(record, dict) or record.get("_type") != "record":
        raise SabyError("Saby CRM вернул ответ без записи о сделке.")
    columns, values = record.get("s"), record.get("d")
    if not isinstance(columns, list) or not isinstance(values, list) or len(columns) != len(values):
        raise SabyError("Некорректная структура карточки сделки Saby CRM.")
    if any(not isinstance(col, dict) or not isinstance(col.get("n"), str) for col in columns):
        raise SabyError("В ответе Saby CRM отсутствует имя поля.")
    row = {col["n"]: value for col, value in zip(columns, values, strict=True)}
    if row.get("Статус") != "success":
        raise SabyError("Не удалось получить сделку. Проверьте UUID и доступ к Saby CRM.")
    return fields(row, ("ИдентификаторДокумента", "Активность", "Результат", "ПоследнийКомментарий", "ДатаКомментария", "Статус"))


async def hr_directory(client: SabyClient, args: dict, *, employees: bool):
    filt = organization_filter(args)
    navigation = filt.pop("Навигация")
    if employees:
        filt["ВернутьУволенных"] = "Нет"
    method, key = ("СБИС.СписокСотрудников", "Сотрудник") if employees else ("СБИС.СписокПодразделений", "Подразделение")
    result = await rpc(client, method, {"Параметр": {"Фильтр": filt, "Навигация": navigation}})
    rows, more = page_rows(result, key)
    items = []
    for row in rows:
        if employees:
            item = fields(row, ("Идентификатор", "Фамилия", "Имя", "Отчество"))
            for name in ("Должность", "Подразделение"):
                if isinstance(row.get(name), dict):
                    item[name] = fields(row[name], ("Название",))
        else:
            item = fields(row, ("Идентификатор", "Название", "Код"))
            if isinstance(row.get("Раздел"), dict):
                item["Раздел"] = fields(row["Раздел"], ("Идентификатор", "Название", "Код"))
        items.append(item)
    return {"items": items, "has_more": more, "next_page": args.get("page", 0) + 1 if more else None}
