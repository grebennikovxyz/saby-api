"""Read 1CClientBankExchange statements provided by the profile owner."""

import os
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import documents
from client import SabyError


def day(value):
    return datetime.strptime(value, "%d.%m.%Y").date()


def money(value):
    amount = Decimal(str(value).replace(" ", "").replace("\xa0", "").replace(",", "."))
    if not amount.is_finite():
        raise ValueError
    return amount


def parse_statement(raw):
    for enc in ("utf-8-sig", "cp1251", "cp866"):
        try:
            lines = raw.decode(enc).splitlines()
        except UnicodeDecodeError:
            continue
        if (
            lines
            and lines[0].strip() == "1CClientBankExchange"
            and "КонецФайла" in lines
        ):
            break
    else:
        raise SabyError(
            "Файл не распознан как завершённая выписка 1CClientBankExchange."
        )
    accounts, payments = [], []
    row = None
    section = None
    for line in lines[1:]:
        k, sep, value = line.partition("=")
        if k in ("СекцияРасчСчет", "СекцияДокумент"):
            if row is not None:
                raise SabyError("Незакрытая секция банковской выписки.")
            section, row = k, {}
        elif k in ("КонецРасчСчет", "КонецДокумента"):
            if row is None or (section == "СекцияРасчСчет") != (k == "КонецРасчСчет"):
                raise SabyError("Нарушена структура секций выписки.")
            (accounts if section == "СекцияРасчСчет" else payments).append(row)
            row = section = None
        elif row is not None and sep:
            row[k] = value.strip()
    if row is not None or not accounts:
        raise SabyError("В выписке отсутствует завершённая секция расчётного счёта.")
    return accounts, payments


def files():
    folder = os.getenv("SABY_STATEMENTS_DIR")
    if not folder or not Path(folder).is_absolute() or not Path(folder).is_dir():
        raise SabyError(
            "Укажите локальную папку выписок 1CClientBankExchange в SABY_STATEMENTS_DIR."
        )
    paths = sorted(
        p
        for p in Path(folder).iterdir()
        if p.suffix.lower() == ".txt" and p.is_file() and not p.is_symlink()
    )
    if not paths:
        raise SabyError("В папке выписок пока нет TXT-файлов.")
    for path in paths:
        if path.stat().st_size > 128 * 1024 * 1024:
            raise SabyError("Файл выписки превышает 128 МиБ.")
        yield parse_statement(path.read_bytes())


def index():
    rows = set()
    for accounts, _ in files():
        for a in accounts:
            rows.add(
                (
                    a["РасчСчет"],
                    day(a["ДатаНачала"]).isoformat(),
                    day(a["ДатаКонца"]).isoformat(),
                )
            )
    return {
        "source": "1CClientBankExchange",
        "items": [
            {"account": acc, "from": start, "to": end}
            for acc, start, end in sorted(rows)
        ],
    }


def summarize(account, target, a, payments):
    begin, end = day(a["ДатаНачала"]), day(a["ДатаКонца"])
    received = spent = received_before = spent_before = Decimal(0)
    rows = []
    owner_inns = set()
    for p in payments:
        for side, date_key, sign in (
            ("Плательщик", "ДатаСписано", -1),
            ("Получатель", "ДатаПоступило", 1),
        ):
            own = p.get(side + "РасчСчет") or p.get(side + "Счет")
            if own != account or not p.get(date_key):
                continue
            at = day(p[date_key])
            if not begin <= at <= end:
                continue
            amount = money(p["Сумма"])
            if p.get(side + "ИНН"):
                owner_inns.add(p[side + "ИНН"])
            if amount < 0:
                raise SabyError("В выписке встречается отрицательная сумма платежа.")
            if sign < 0:
                spent += amount
                if at < target:
                    spent_before += amount
            else:
                received += amount
                if at < target:
                    received_before += amount
            if at == target:
                party = "Получатель" if sign < 0 else "Плательщик"
                rows.append(
                    {
                        "direction": "out" if sign < 0 else "in",
                        "number": p.get("Номер"),
                        "amount": format(amount, ".2f"),
                        "party_inn": p.get(party + "ИНН"),
                        "party": p.get(party + "1") or p.get(party),
                        "purpose": p.get("НазначениеПлатежа")
                        or " ".join(
                            p.get("НазначениеПлатежа" + str(i), "") for i in range(1, 7)
                        ).strip(),
                    }
                )
    opening, closing = money(a["НачальныйОстаток"]), money(a["КонечныйОстаток"])
    if (
        spent != money(a["ВсегоСписано"])
        or received != money(a["ВсегоПоступило"])
        or opening + received - spent != closing
    ):
        raise SabyError(
            "Обороты или остатки расходятся с контрольными суммами выписки. Сверка нужна до расчёта остатка."
        )
    opening += received_before - spent_before
    net = sum(
        (money(r["amount"]) * (-1 if r["direction"] == "out" else 1) for r in rows),
        Decimal(0),
    )
    rows.sort(
        key=lambda r: (
            r["direction"],
            str(r["number"]),
            r["amount"],
            str(r["party_inn"]),
            r["purpose"],
        )
    )
    return {
        "account": account,
        "date": target.isoformat(),
        "opening": format(opening, ".2f"),
        "closing": format(opening + net, ".2f"),
        "payments": rows,
        "account_owner_inns": sorted(owner_inns),
        "source": "Контрольные остатки и операции выписки 1CClientBankExchange",
    }


def statement(account, as_of):
    target = date.fromisoformat(as_of)
    result = None
    for accounts, payments in files():
        for a in accounts:
            if a["РасчСчет"] != account or not day(a["ДатаНачала"]) <= target <= day(
                a["ДатаКонца"]
            ):
                continue
            current = summarize(account, target, a, payments)
            if result is not None and result != current:
                raise SabyError("Две выписки дают разные результаты за этот день.")
            result = current
    if result is None:
        raise SabyError("Нет выписки по указанному счёту и дате.")
    return result


# In free text a number counts only after a bill reference or in its continued list.
BILL_LABEL = re.compile(r"\bсч[её]т(?:ам|ов|у|а|ы)?\b(?!-)\s*(?:на\s+оплату\s*)?", re.I)
BILL_NUMBER = re.compile(r"(?:№\s*|N(?:o\.?)?\s*(?=\d))?([\w]+(?:[./-][\w]+)*)(?![\w/-])", re.I)
BILL_NEXT = re.compile(r"\s*(?:от\s+\d{1,2}\.\d{1,2}\.\d{2,4}\b\s*)?(?:,\s*|;\s*|\s*\bи\b\s*)", re.I)


def bill_references(purpose, known_numbers):
    numbers = []
    for label in BILL_LABEL.finditer(purpose):
        pos = label.end()
        while match := BILL_NUMBER.match(purpose, pos):
            number = match[1].casefold()
            if (not any(c.isdigit() for c in number) and number not in known_numbers
                    and not match[0].startswith("№")):
                break
            tail = purpose[match.end():]
            # A list separator followed by a monetary amount is not another invoice number.
            if pos != label.end() and re.match(r"\s*(?:руб\b|рубл|₽|%)", tail, re.I):
                break
            if number not in numbers:
                numbers.append(number)
            sep = BILL_NEXT.match(purpose, match.end())
            if not sep:
                break
            pos = sep.end()
    return numbers


def match_bills(payment, bills):
    by_number = {}
    for bill in bills:
        if bill["party_inn"] and bill["party_inn"] == payment["party_inn"]:
            by_number.setdefault(bill["number"].casefold(), []).append(bill)
    refs = bill_references(payment["purpose"], by_number)
    candidates = []
    unresolved = []
    for ref in refs:
        hits = by_number.get(ref, [])
        if len(hits) != 1:
            unresolved.append(ref)
        candidates.extend(hits)
    paid = money(payment["amount"])
    public = [{"document_id": b["document_id"], "number": b["number"], "face_amount": format(b["amount"], ".2f")}
              for b in candidates]
    match = {"status": "unmatched", "invoices": public, "unresolved_references": unresolved}
    if unresolved:
        match["status"] = "review"
    elif candidates:
        face = sum(b["amount"] for b in candidates)
        if paid == face:
            match["status"] = "full" if len(candidates) == 1 else "group_total"
        elif len(candidates) == 1 and 0 < paid < face:
            match["status"] = "partial"
        else:
            match["status"] = "review"
        match["referenced_total"] = format(face, ".2f")
        match["payment_minus_face"] = format(paid - face, ".2f")
    return match


async def reconcile(client, args):
    bank = statement(args["account"], args["as_of"])
    if bank["payments"] and bank["account_owner_inns"] != [args["inn"]]:
        raise SabyError(
            "В выписке не подтверждены реквизиты владельца счёта для этой организации."
        )
    docs = {"in": [], "out": []}
    for direction, typ in (("in", "СчетИсх"), ("out", "СчетВх")):
        page, seen = 0, set()
        while True:
            opts = {
                k: args[k] for k in ("inn", "kpp", "date_from", "date_to") if k in args
            }
            result = await documents.list_documents(
                client, {**opts, "document_type": typ, "page": page, "page_size": 100}
            )
            rows, more = documents.page_rows(result["result"], "Документ")
            for row in rows:
                uid = row.get("Идентификатор")
                if not uid or uid in seen:
                    raise SabyError(
                        "Реестр счетов вернул повтор или строку без идентификатора."
                    )
                seen.add(uid)
                owner = documents.party_fields(row.get("НашаОрганизация") or {})
                if owner.get("ИНН") != args["inn"] or (args.get("kpp") and owner.get("КПП") != args["kpp"]):
                    raise SabyError("Saby не подтвердил принадлежность счёта выбранной организации.")
                party = documents.party_fields(row.get("Контрагент") or {})
                try:
                    amount = money(row.get("Сумма"))
                except (ValueError, InvalidOperation):
                    continue
                if row.get("Номер"):
                    docs[direction].append({"party_inn": party.get("ИНН"), "amount": amount,
                                            "number": str(row["Номер"]), "document_id": uid})
            if not more:
                break
            page += 1
    for row in bank["payments"]:
        candidates = []
        bills = docs[row["direction"]]
        for bill in bills:
            inn, amount, num, uid = bill["party_inn"], bill["amount"], bill["number"], bill["document_id"]
            if (
                not num
                or not inn
                or inn != row["party_inn"]
                or amount != money(row["amount"])
            ):
                continue
            # An invoice number must actually occur as a reference to a bill in the purpose.
            if re.search(
                r"\bсч[её]т(?:у|а)?\s*(?:на\s+оплату\s*)?(?:№|N)?\s*"
                + re.escape(str(num))
                + r"(?![\w/-])",
                row["purpose"],
                re.IGNORECASE,
            ):
                candidates.append({"document_id": uid, "number": num})
        row["invoice_candidates"] = candidates
        row["invoice_match"] = match_bills(row, bills)
    bank["matching_basis"] = (
        "Номера счетов в назначении, направление, ИНН контрагента и сумма. Разница рассчитана от номинала счетов. Более ранние оплаты и остаток долга не учтены."
    )
    return bank
