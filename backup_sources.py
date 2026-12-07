"""Monthly Saby exports. Each source writes only its documented, readable data."""

import json
import re
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx

import account_views
import business
import business_reports
import documents
import ofd
import statement
from client import SabyError, rpc
from document_files import attachment_archive

SERVICES = {
    "organizations": "Свои организации и реквизиты",
    "edo": "Три реестра ЭДО за месяц, карточки документов и доступные ZIP последних редакций с вложениями и ЭП",
    "accounting": "Бухгалтерские документы, счета и поступления за месяц, карточки и доступные ZIP последних редакций",
    "reporting": "События и статусы отчётности за месяц по организациям",
    "calendar": "Календарь отчётности в текущем браузерном профиле",
    "banks": "Видимые банковские счета, состояние обмена и остатки на момент чтения",
    "hr": "Сотрудники, подразделения, реестр документов отпусков и подключённый отчёт об отпусках",
    "warehouses": "Справочник складов, реестры складских документов и подключённый отчёт об остатках",
    "retail": "Торговые точки, опубликованные прайсы и каталог, продажи за месяц",
    "presto": "Ресторанные точки и доставка, прайсы, каталог, стоп-листы и продажи за месяц",
    "clients": "Точки услуг, прайсы, каталог, специалисты и доступные интервалы на момент чтения",
    "crm": "Карточки сделок по согласованным UUID и подключённая выгрузка CRM",
    "ofd": "Реестр ККТ и фискальные смены за месяц",
    "exports": "Подготовленные пользователем файлы из папки месячного экспорта других разделов Saby",
}


def fingerprint(data):
    return sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


async def pages(fetch, args, *, cursor=False):
    seen = set()
    continuations = set()
    while True:
        result = await fetch(args)
        rows = result["items"]
        if rows:
            key = fingerprint(rows)
            if key in seen:
                raise SabyError("Источник повторил страницу.")
            seen.add(key)
        yield rows
        if not result["has_more"]:
            return
        key = "next_cursor" if cursor else "next_page"
        if (not cursor and not rows) or result.get(key) is None:
            raise SabyError("Источник не вернул продолжение списка.")
        token = fingerprint(result[key])
        if token in continuations:
            raise SabyError("Источник повторил указатель следующей страницы.")
        continuations.add(token)
        args = {**args, "cursor" if cursor else "page": result[key]}


async def retail_pages(client, path, args, *, catalog=False):
    seen = set()
    for page in range(100000):
        result = await client.request(
            "GET", path, params=args if catalog else {**args, "page": page}
        )
        lists = [v for k, v in result.items() if isinstance(v, list) and k != "outcome"]
        more = (result.get("outcome") or {}).get("hasMore")
        if len(lists) != 1 or type(more) is not bool:
            raise SabyError("Не распознана страница торгового API.")
        rows = lists[0]
        sig = fingerprint(rows)
        if sig in seen or (more and not rows):
            raise SabyError("Торговый API не продвинулся к следующей странице.")
        seen.add(sig)
        yield rows
        if not more:
            return
        if catalog:
            args = {**args, "position": rows[-1]["hierarchicalId"], "order": "after"}
    raise SabyError("Список превысил предел страниц.")


async def trade(kind, client, put, start, end, observed):
    products = {
        "presto": ("restaurant", "delivery"),
        "retail": ("retail",),
        "clients": ("salon",),
    }[kind]
    point_ids = set()
    for product in products:
        async for rows in retail_pages(
            client, "/point/list", {"product": product, "pageSize": 100}
        ):
            put("points", rows)
            point_ids.update(int(row["id"]) for row in rows)
    for point in sorted(point_ids):
        prefix = f"point-{point}"
        base = {"pointId": point}
        price_ids = set()
        async for rows in retail_pages(
            client,
            "/nomenclature/price-list",
            {
                **base,
                "actualDate": observed.strftime("%d.%m.%Y %H:%M:%S"),
                "pageSize": 100,
            },
        ):
            put(prefix + "/prices", rows)
            price_ids.update(int(row["id"]) for row in rows)
        for price in sorted(price_ids):
            async for rows in retail_pages(
                client,
                "/v2/nomenclature/list",
                {
                    **base,
                    "priceListId": price,
                    "pageSize": 25,
                    "withBalance": "true",
                    "withBarcode": "true",
                },
                catalog=True,
            ):
                put(f"{prefix}/catalog-{price}", rows)
        if kind == "clients":
            async for rows in retail_pages(
                client, "/master/list", {**base, "pageSize": 100}
            ):
                put(prefix + "/staff", rows)
                for staff in rows:
                    async for slots in retail_pages(
                        client,
                        "/master/calendar",
                        {**base, "masters": [int(staff["id"])], "pageSize": 100},
                    ):
                        put(f"{prefix}/calendar-{int(staff['id'])}", slots)
        else:
            if kind == "presto":
                async for rows in retail_pages(
                    client, "/nomenclature/stop-list", {**base, "pageSize": 100}
                ):
                    put(prefix + "/stop-list", rows)
            day = start
            while day <= end:
                args = {
                    **base,
                    "fromDateTime": f"{day} 00:00:00",
                    "toDateTime": f"{day} 23:59:59",
                    "pageSize": 100,
                }
                async for rows in retail_pages(client, "/order/list", args):
                    put(f"{prefix}/sales-{day}", rows)
                day += timedelta(days=1)


async def document_copies(client, ids, put, archive, prefix):
    failed = 0
    for doc_id in sorted(ids):
        uid = str(UUID(doc_id))
        try:
            result = await rpc(
                client, "СБИС.ПрочитатьДокумент", {"Документ": {"Идентификатор": uid}}
            )
            doc = result.get("Документ", result)
            if not isinstance(doc, dict) or doc.get("Идентификатор", "").lower() != uid:
                raise SabyError("В ответе отсутствует запрошенная карточка документа.")
            put("cards", [documents.redact(doc)])
            if doc.get("СсылкаНаАрхив"):
                await attachment_archive(
                    client,
                    doc["СсылкаНаАрхив"],
                    archive,
                    f"{prefix}/originals/{uid}.zip",
                )
            elif doc.get("Вложение") or doc.get("Редакция"):
                raise SabyError("Ссылка на архив вложений недоступна.")
        except (SabyError, httpx.HTTPError, ValueError, KeyError):
            put("unavailable-documents", [{"document_id": uid}])
            failed += 1
    if failed:
        raise SabyError(f"Не удалось получить карточки или ZIP документов: {failed}.")


async def fiscal(inn, start, end, put):
    api = ofd.OfdClient()
    try:
        registers = ofd.registers(await api.get(inn, "kkts", {}))
        put("registers", registers)
        for register in registers:
            reg = str(register["regId"])
            if not re.fullmatch(r"[0-9]{1,32}", reg):
                raise SabyError("Некорректный номер ККТ.")
            day = start
            while day <= end:
                # One day is below the API window and page size normally covers all shifts on one register.
                args = {
                    "inn": inn,
                    "regId": reg,
                    "dateFrom": f"{day}T00:00:00",
                    "dateTo": f"{day}T23:59:59",
                    "limit": 100,
                }
                result = await ofd.shifts(api, args)
                if not result["complete"]:
                    raise SabyError("ОФД не подтвердил полную страницу смен.")
                put(f"shifts-{reg}", result["registers"][0]["shifts"])
                day += timedelta(days=1)
    finally:
        await api.close()


def include_exports(plan, start, archive):
    root = Path(plan["export_root"]) / start.strftime("%Y-%m")
    if (
        not root.is_dir()
        or root.is_symlink()
        or root.is_junction()
        or root.resolve() != root
    ):
        raise SabyError(
            "Папка выгрузок за этот месяц отсутствует или является ссылкой."
        )
    n = 0

    def on_error(error):
        raise error

    for here, dirs, files in root.walk(on_error=on_error):
        for name in dirs + files:
            path = here / name
            if name.startswith(".") or path.is_symlink() or path.is_junction():
                raise SabyError("В папке выгрузки обнаружен скрытый файл или ссылка.")
        for name in sorted(files):
            path = here / name
            if not path.is_file() or path.suffix.lower() not in {
                ".xml",
                ".pdf",
                ".zip",
                ".sig",
                ".p7s",
                ".xlsx",
                ".xls",
                ".csv",
                ".json",
                ".txt",
                ".doc",
                ".docx",
                ".png",
                ".jpg",
            }:
                raise SabyError("В каталоге выгрузки есть файл неподдерживаемого типа.")
            archive.write(path, "exports/files/" + path.relative_to(root).as_posix())
            n += 1
    if not n:
        raise SabyError("Папка месячной выгрузки пока пуста.")


async def collect(kind, plan, client, start, end, observed, archive):
    count = 0

    def put(label, rows):
        nonlocal count
        count += 1
        archive.writestr(
            f"{kind}/{label}/{count:06}.json",
            json.dumps(rows, ensure_ascii=False, indent=2).encode(),
        )

    if kind in plan.get("report_files", {}):
        path = Path(plan["report_files"][kind])
        if (
            not path.is_file()
            or path.resolve() != path
            or path.suffix.lower() not in (".xlsx", ".csv")
        ):
            raise SabyError("Подтверждённая выгрузка раздела недоступна.")
        table = {"warehouses": "stock", "hr": "leave", "crm": "crm"}[kind]
        for _ in business_reports.rows(table, path):
            pass
        archive.write(path, f"{kind}/report{path.suffix.lower()}")
    if kind == "exports":
        include_exports(plan, start, archive)
    elif kind in ("retail", "presto", "clients"):
        await trade(kind, client, put, start, end, observed)
    elif kind == "banks":
        if "statements_folder" in plan:
            folder = Path(plan["statements_folder"])
            if not folder.is_dir() or folder.resolve() != folder:
                raise SabyError("Подтверждённая папка банковских выписок недоступна.")
            for i, path in enumerate(sorted(folder.glob("*.txt"))):
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or path.stat().st_size > 128 * 1024 * 1024
                ):
                    raise SabyError("Некорректный файл в папке банковских выписок.")
                raw = path.read_bytes()
                accounts, _ = statement.parse_statement(raw)
                if any(
                    statement.day(a["ДатаНачала"]) <= end
                    and statement.day(a["ДатаКонца"]) >= start
                    for a in accounts
                ):
                    archive.writestr(f"banks/statements/{i:06}.txt", raw)
        put("snapshot", await account_views.bank_balances())
    elif kind == "calendar":
        put("snapshot", await account_views.report_calendar())
    elif kind == "crm":
        for uid in plan["lead_ids"]:
            put("leads", await business.get_crm_lead_status(client, {"lead_id": uid}))
    else:
        if kind == "warehouses":
            async for rows in pages(
                lambda a: business.list_warehouses(client, a), {"page_size": 100}
            ):
                put("directory", rows)
        args = {"page_size": 100}
        orgs = []
        async for rows in pages(
            lambda a: documents.list_organizations(client, a), args
        ):
            orgs.extend(rows)
        if kind == "organizations":
            put("directory", orgs)
            return
        ids = set()
        fiscal_inns = set()
        for org in orgs:
            org_filter = {"inn": org["ИНН"]}
            if org.get("КПП"):
                org_filter["kpp"] = org["КПП"]
            label = "-".join(org_filter.values())
            if not re.fullmatch(r"(?:[0-9]{10}(?:-[0-9]{9})?|[0-9]{12})", label):
                raise SabyError("Источник вернул некорректные реквизиты организации.")
            period = {
                **org_filter,
                "date_from": start.isoformat(),
                "date_to": end.isoformat(),
            }
            if kind == "hr":
                for key in ("departments", "employees"):
                    async for rows in pages(
                        lambda a, key=key: business.hr_directory(
                            client, a, employees=key == "employees"
                        ),
                        {**org_filter, "page_size": 100},
                    ):
                        put(f"{label}/{key}", rows)
            elif kind == "edo":
                for registry in ("Входящие", "Отправленные", "Ответы контрагента"):
                    async for rows in pages(
                        lambda a, registry=registry: documents.event_registry(client, a, registry),
                        {**period, "page_size": 100},
                    ):
                        put(f"{label}/{registry}", rows)
                        ids.update(row["document_id"] for row in rows)
            elif kind == "reporting":
                async for rows in pages(
                    lambda a: documents.reporting_events(client, a),
                    {**period, "page_size": 50},
                    cursor=True,
                ):
                    put(label, rows)
            if kind in ("accounting", "warehouses", "hr"):
                types = {
                    "accounting": documents.ACCOUNT_TYPES,
                    "warehouses": documents.STOCK_TYPES,
                    "hr": ("Отпуск",),
                }[kind]
                for typ in types:

                    async def list_type(a, typ=typ):
                        result = await documents.list_documents(
                            client, {**a, "document_type": typ}
                        )
                        rows, more = documents.page_rows(result["result"], "Документ")
                        return {
                            "items": rows,
                            "has_more": more,
                            "next_page": a.get("page", 0) + 1,
                        }

                    async for rows in pages(list_type, {**period, "page_size": 100}):
                        put(f"{label}/{typ}", rows)
                        ids.update(row["Идентификатор"] for row in rows)
            elif kind == "ofd" and org_filter["inn"] not in fiscal_inns:
                fiscal_inns.add(org_filter["inn"])
                await fiscal(
                    org_filter["inn"],
                    start,
                    end,
                    lambda k, rows, label=label: put(f"{label}/{k}", rows),
                )
        if kind in ("edo", "accounting"):
            await document_copies(client, ids, put, archive, kind)
