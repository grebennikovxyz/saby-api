"""Queries against business report exports explicitly provided to this MCP profile."""

import csv
import io
import os
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook

from client import SabyError
from statement import money

TABLES = {
    "stock": (
        "SABY_STOCK_EXPORT",
        {
            "warehouse": ("Склад",),
            "item": ("Наименование", "Номенклатура", "Товар"),
            "quantity": ("Остаток", "Количество", "Конечный остаток"),
            "unit": ("Ед. изм.", "Единица измерения"),
            "as_of": ("Дата остатка", "На дату"),
            "sku": ("Артикул", "Код"),
        },
        {"warehouse", "item", "quantity"},
    ),
    "leave": (
        "SABY_LEAVE_EXPORT",
        {
            "employee": ("Сотрудник", "ФИО"),
            "from": ("Начало отпуска", "Начало", "Дата начала"),
            "to": ("Конец отпуска", "Окончание", "Дата окончания"),
            "department": ("Подразделение",),
            "status": ("Статус", "Состояние"),
            "kind": ("Вид отпуска",),
        },
        {"employee", "from", "to"},
    ),
    "crm": (
        "SABY_CRM_EXPORT",
        {
            "party": ("Контрагент", "Клиент"),
            "inn": ("ИНН", "ИНН контрагента"),
            "name": ("Сделка", "Название", "Тема сделки"),
            "lead_id": ("UUID", "UUID сделки", "Идентификатор сделки"),
            "status": ("Статус", "Состояние"),
            "open": ("Открыта",),
            "owner": ("Ответственный", "Менеджер"),
        },
        {"name", "party"},
    ),
}


def path_for(table):
    key = TABLES[table][0]
    raw = os.getenv(key)
    if not raw or not Path(raw).is_absolute() or not Path(raw).is_file():
        raise SabyError(f"Для этого отчёта укажите файл XLSX или CSV в {key} на хосте.")
    return Path(raw)


@contextmanager
def sheet_rows(path):
    if path.stat().st_size > 64 * 1024 * 1024:
        raise SabyError("Отчёт превышает 64 МиБ.")
    if path.suffix.lower() == ".csv":
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1251")
        sample = text[:8192]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=";,\t")
        except csv.Error:
            yield csv.reader(io.StringIO(text), delimiter=";" if ";" in sample else ",")
            return
        yield csv.reader(io.StringIO(text), dialect)
    elif path.suffix.lower() == ".xlsx":
        with ZipFile(path) as archive:
            if sum(f.file_size for f in archive.infolist()) > 256 * 1024 * 1024:
                raise SabyError("Распакованный отчёт превышает 256 МиБ.")
        wb = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            yield wb.active.iter_rows(values_only=True)
        finally:
            wb.close()
    else:
        raise SabyError("Поддерживаются XLSX и CSV.")


def rows(table, path):
    _, columns, required = TABLES[table]
    aliases = {
        label.casefold(): key for key, names in columns.items() for label in names
    }
    with sheet_rows(path) as reader:
        for line_no, line in enumerate(reader):
            names = [aliases.get(str(cell).strip().casefold()) for cell in line]
            if required.issubset(names):
                used = [v for v in names if v]
                if len(set(used)) != len(used):
                    raise SabyError("В отчёте неоднозначные заголовки колонок.")
                break
            if line_no > 30:
                raise SabyError("Не найдены обязательные заголовки отчёта.")
        else:
            raise SabyError("Не найдены обязательные заголовки отчёта.")
        for line in reader:
            row = {k: v for k, v in zip(names, line) if k and v is not None and v != ""}
            if row and str(next(iter(row.values()))).strip().lower() not in (
                "итого",
                "всего",
            ):
                if not required.issubset(row):
                    raise SabyError(
                        "В строке отчёта отсутствуют обязательные поля. Используйте плоскую таблицу без группировок."
                    )
                yield row


def business_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(value).strip(), pattern).date()
        except ValueError:
            pass
    raise SabyError("В отчёте встречается дата неизвестного формата.")


def query(table, args):
    path = path_for(table)
    limit, offset = args.get("limit", 100), args.get("offset", 0)
    found = []
    skipped = 0
    for row in rows(table, path):
        if table == "stock":
            if any(
                args.get(k) and args[k].casefold() not in str(row[k]).casefold()
                for k in ("warehouse", "item")
            ):
                continue
            row["quantity"] = str(money(row["quantity"]))
        elif table == "leave":
            start, end = business_date(row["from"]), business_date(row["to"])
            if start > end:
                raise SabyError("В отчёте конец отпуска раньше начала.")
            if end < date.fromisoformat(
                args["date_from"]
            ) or start > date.fromisoformat(args["date_to"]):
                continue
            if str(row.get("status", "")).casefold() in (
                "отменен",
                "отменён",
                "отменено",
                "аннулирован",
                "отклонен",
                "отклонён",
            ):
                continue
            row.update({"from": start.isoformat(), "to": end.isoformat()})
        else:
            if (
                str(row["party"]).strip().casefold() != args["party"].strip().casefold()
                and str(row.get("inn", "")).strip() != args["party"].strip()
            ):
                continue
            if args.get("only_open"):
                flag = str(row.get("open", "")).strip().casefold()
                if flag in ("нет", "false", "0"):
                    continue
                if flag not in ("да", "true", "1"):
                    raise SabyError(
                        "Для отбора открытых сделок в выгрузке нужна колонка «Открыта» со значением Да или Нет."
                    )
        if skipped < offset:
            skipped += 1
            continue
        found.append(row)
        if len(found) > limit:
            break
    return {
        "source": "Предоставленная выгрузка Saby",
        "file": path.name,
        "file_modified": datetime.fromtimestamp(path.stat().st_mtime)
        .astimezone()
        .isoformat(),
        "items": found[:limit],
        "next_offset": offset + limit if len(found) > limit else None,
    }
