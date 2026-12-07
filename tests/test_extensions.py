import base64
import os
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID
from zipfile import ZipFile

import httpx
from openpyxl import Workbook

import account_views
import backup_sources
import business_reports
import document_files
import documents
import monitor
import server
import statement
from client import SabyClient, SabyError

ACCOUNT = "0" * 20
INN = "1234567890"
PARTY = "9876543210"
DOC, EVENT = str(UUID(int=1)), str(UUID(int=2))
PERIOD = {"inn": INN, "date_from": "2026-12-01", "date_to": "2026-12-07"}


def bank_data():
    return f"""1CClientBankExchange
СекцияРасчСчет
РасчСчет={ACCOUNT}
ДатаНачала=01.12.2026
ДатаКонца=07.12.2026
НачальныйОстаток=100.00
ВсегоПоступило=50.00
ВсегоСписано=10.00
КонечныйОстаток=140.00
КонецРасчСчет
СекцияДокумент=Платежное поручение
Сумма=50.00
Номер=1
ПолучательСчет={ACCOUNT}
ПолучательИНН={INN}
ДатаПоступило=02.12.2026
ПлательщикИНН={PARTY}
НазначениеПлатежа=По счёту № 42 от 01.12.2026
КонецДокумента
СекцияДокумент=Платежное поручение
Сумма=10.00
ПлательщикСчет={ACCOUNT}
ПлательщикИНН={INN}
ДатаСписано=03.12.2026
КонецДокумента
КонецФайла"""


class ExtensionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "SABY_STATE_DIR": str(self.folder),
                    "SABY_STATEMENTS_DIR": str(self.folder),
                },
            )
        )

    async def test_bank_reconstruction_and_reconciliation(self):
        body = bank_data().encode("cp1251")
        (self.folder / "1.txt").write_bytes(body)
        (self.folder / "2.txt").write_bytes(body)
        args = {**PERIOD, "account": ACCOUNT, "as_of": "2026-12-02"}
        self.assertEqual(len(statement.index()["items"]), 1)
        row = statement.statement(ACCOUNT, "2026-12-03")
        self.assertEqual((row["opening"], row["closing"]), ("150.00", "140.00"))

        async def docs(client, args):
            bills = [
                {
                    "Идентификатор": DOC,
                    "Номер": "42",
                    "Сумма": "50",
                    "НашаОрганизация": {"СвЮЛ": {"ИНН": INN}},
                    "Контрагент": {"СвЮЛ": {"ИНН": PARTY}},
                }
            ]
            return {
                "result": {
                    "Документ": bills if args["document_type"] == "СчетИсх" else [],
                    "Навигация": {"ЕстьЕще": "Нет"},
                }
            }

        with patch("documents.list_documents", side_effect=docs):
            report = await statement.reconcile(None, args)
            self.assertEqual(
                report["payments"][0]["invoice_candidates"],
                [{"document_id": DOC, "number": "42"}],
            )
            self.assertEqual(report["payments"][0]["invoice_match"]["status"], "full")
            with self.assertRaises(SabyError):
                await statement.reconcile(None, {**args, "inn": PARTY})
        (self.folder / "2.txt").write_bytes(body.replace(b"140.00", b"145.00"))
        with self.assertRaises(SabyError):
            statement.statement(ACCOUNT, "2026-12-02")

    def test_partial_and_grouped_invoice_suggestions(self):
        from decimal import Decimal
        bills = [{"document_id": DOC, "party_inn": PARTY, "number": "42", "amount": Decimal("70")},
                 {"document_id": EVENT, "party_inn": PARTY, "number": "AB-5", "amount": Decimal("30")}]
        def match(purpose, amount, registry=bills):
            return statement.match_bills({"purpose": purpose, "amount": amount, "party_inn": PARTY}, registry)

        part = match("По счёту №42", "50")
        self.assertEqual((part["status"], part["payment_minus_face"]), ("partial", "-20.00"))
        group = match("По счетам №42 от 01.12.2026 и №AB-5, в том числе НДС", "100")
        self.assertEqual((group["status"], group["referenced_total"]), ("group_total", "100.00"))
        self.assertEqual(match("По счетам №42 и №AB-5", "90")["status"], "review")
        self.assertEqual(match("По счетам 42, 9", "70")["unresolved_references"], ["9"])
        self.assertEqual(match("По счету №42", "70", bills + [dict(bills[0], document_id=EVENT)])["status"], "review")
        self.assertEqual(match("Оплата по договору №42", "70")["status"], "unmatched")
        self.assertEqual(match("По счету №42", "70", [dict(bills[0], party_inn=INN)])["invoices"], [])

    async def test_xlsx_stock_and_csv_hr_crm(self):
        stock = self.folder / "stock.xlsx"
        wb = Workbook()
        wb.active.append(["Склад", "Наименование", "Остаток", "Ед. изм."])
        wb.active.append(["Основной", "Бумага", 21.5, "кг"])
        wb.save(stock)
        wb.close()
        hr = self.folder / "hr.csv"
        hr.write_text(
            "Сотрудник;Начало;Окончание;Статус\nПример;20.11.2026;02.12.2026;Утвержден\nДругой;05.12.2026;08.12.2026;Отменен",
            encoding="utf-8-sig",
        )
        crm = self.folder / "crm.csv"
        crm.write_text(
            "Сделка;Контрагент;ИНН;Открыта\nПервая;Пример;1234567890;Да\nВторая;Пример;1234567890;Нет",
            encoding="cp1251",
        )
        with patch.dict(
            os.environ,
            {
                "SABY_STOCK_EXPORT": str(stock),
                "SABY_LEAVE_EXPORT": str(hr),
                "SABY_CRM_EXPORT": str(crm),
            },
        ):
            self.assertEqual(
                (
                    await server.invoke(
                        "get_stock_balances", {"warehouse": "Основной"}, None
                    )
                )["items"][0]["quantity"],
                "21.5",
            )
            self.assertEqual(len(business_reports.query("leave", PERIOD)["items"]), 1)
            self.assertEqual(
                business_reports.query("crm", {"party": INN, "only_open": True})[
                    "items"
                ][0]["name"],
                "Первая",
            )

    async def test_regulator_classification_and_filtered_cursor(self):
        doc = {
            "Идентификатор": DOC,
            "Направление": "Входящий",
            "Расширение": {"ТипКомплекта": "ИстребованиеФНС"},
            "НашаОрганизация": {"СвЮЛ": {"ИНН": INN}},
            "Состояние": {"Название": "Отправлена квитанция"},
            "Срок": "20.12.2026",
            "Событие": [{"ДатаВремя": "04.12.2026 01.02.03", "Идентификатор": EVENT}],
        }
        payload = {"Документ": [doc], "Навигация": {"ЕстьЕще": "Да"}}
        with patch("documents.rpc", new=AsyncMock(return_value=payload)):
            notices = await documents.reporting_events(None, PERIOD, notices_only=True)
            self.assertIsNone(notices["items"][0]["response_due"])
            self.assertEqual(notices["items"][0]["notice_kind"], "fns_demand")
            doc["Расширение"]["ТипКомплекта"] = "РассылкаЭО"
            self.assertEqual(
                (await documents.reporting_events(None, PERIOD, notices_only=True))[
                    "items"
                ][0]["notice_kind"],
                "agency_letter",
            )
            doc["Направление"] = "Исходящий"
            filtered = await documents.reporting_events(None, PERIOD, notices_only=True)
            self.assertEqual(filtered["items"], [])
            self.assertIsNotNone(filtered["next_cursor"])
        db = self.enterContext(closing(monitor.database("demo")))
        notices.update(has_more=False, next_cursor=None)
        with patch("monitor.reporting_events", new=AsyncMock(return_value=notices)):
            for _ in range(2):
                await monitor.collect_regulators(
                    db,
                    None,
                    INN,
                    "Пример",
                    datetime(2026, 12, 7, tzinfo=account_views.MOSCOW),
                )
        self.assertEqual(
            db.execute("select count(*) from feed where kind='regulator'").fetchone()[
                0
            ],
            1,
        )

    async def test_archive_content_binding_and_download_origin(self):
        buf = BytesIO()
        with ZipFile(buf, "w") as z:
            z.writestr("original.xml", b"<test/>")

        def reply(req):
            self.assertEqual(req.url.host, "online.sbis.ru")
            return httpx.Response(200, content=buf.getvalue())

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
            client = SabyClient(http)
            client.get_token = AsyncMock(return_value="demo")
            row = {
                "Идентификатор": DOC,
                "СсылкаНаАрхив": "https://online.sbis.ru/example",
            }
            with patch("document_files.rpc", new=AsyncMock(return_value=row)):
                args = {"document_id": DOC}
                listing = await document_files.read(client, args, listing=True)
                sha = listing["files"][0]["file_sha256"]
                single = await document_files.read(
                    client, {**args, "index": 0, "file_sha256": sha}, listing=False
                )
                self.assertEqual(
                    base64.b64decode(single.content[1].resource.blob), b"<test/>"
                )
                with self.assertRaises(SabyError):
                    await document_files.read(
                        client,
                        {**args, "index": 0, "file_sha256": "0" * 64},
                        listing=False,
                    )
                row["СсылкаНаАрхив"] = "https://example.invalid/f"
                with self.assertRaises(SabyError):
                    await document_files.read(client, args, listing=True)

    async def test_export_refuses_repeated_page(self):
        async def repeat(args):
            return {"items": [{"id": 1}], "has_more": True, "next_page": 1}

        with self.assertRaises(SabyError):
            async for _ in backup_sources.pages(repeat, {}):
                pass
