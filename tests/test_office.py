import asyncio
from contextlib import closing
from datetime import date, datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp import types
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import account_views as views
import documents
import monitor
import server
from client import SabyError


class OfficeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.inn = "1234567890"
        self.org = "ООО Тест"
        self.enterContext(patch.dict(os.environ, {"SABY_STATE_DIR": folder, "SABY_NOTIFY_INN": self.inn,
            "SABY_NOTIFY_ORGANIZATION": self.org, "SABY_APP_CLIENT_ID": "test", "SABY_REPORT_WINDOWS": "",
            "SABY_TG_API_BASE": "http://127.0.0.1:8081", "SABY_TG_CHAT_ID": "123", "SABY_TG_BOT_TOKEN": "111:demo"}))
        self.db = self.enterContext(closing(monitor.database(monitor.profile()[2])))
        self.now = datetime(2026, 12, 1, 8, tzinfo=views.MOSCOW)

    async def test_inbox_uses_receipt_registry_and_allowlisted_fields(self):
        raw = {"Реестр": [{"ДатаВремя": "01.12.2026 09:00:00", "Документ": {"Идентификатор": "some-id",
               "НашаОрганизация": {"СвЮЛ": {"ИНН": self.inn}}, "Вложение": [{"Файл": "private"}]}}],
               "Навигация": {"ЕстьЕще": "Да"}}
        with patch.object(documents, "rpc", AsyncMock(return_value=raw)) as rpc:
            page = await server.invoke("list_incoming_documents", {"date_from": "2026-12-01", "date_to": "2026-12-06",
                                       "inn": self.inn, "page": 2}, None)
        self.assertEqual(rpc.await_args.args[1], "СБИС.СписокДокументовПоСобытиям")
        self.assertEqual(rpc.await_args.args[2]["Фильтр"]["ТипРеестра"], "Входящие")
        self.assertEqual((page["next_page"], page["items"][0]["organization"]["ИНН"]), (3, self.inn))
        self.assertNotIn("private", str(page))
        with patch.object(documents, "rpc", AsyncMock(return_value={})), self.assertRaises(SabyError):
            await documents.list_incoming(None, {"date_from":"2026-12-01","date_to":"2026-12-01"})

    async def test_sent_and_response_event_routing(self):
        doc = {"Идентификатор": "doc", "Контрагент": {"СвЮЛ": {"ИНН": self.inn}}, "СсылкаНаАрхив": "private"}
        result = {"Реестр": [{"Документ": doc, "ДатаВремя": "01.12.2026", "Состояние": {"Название": "Доставлен"}}],
                  "Навигация": {"ЕстьЕще": "Да"}}
        for name, registry, time_key, party_key in (
                ("list_sent_documents", "Отправленные", "sent_at", "recipient"),
                ("list_counterparty_responses", "Ответы контрагента", "event_at", "counterparty")):
            with self.subTest(name=name), patch.object(documents, "rpc", AsyncMock(return_value=result)) as rpc:
                page = await server.invoke(name, {"date_from": "2026-12-01", "date_to": "2026-12-02", "page": 1}, None)
                self.assertEqual(rpc.await_args.args[2]["Фильтр"]["ТипРеестра"], registry)
                self.assertEqual(page["next_page"], 2)
                self.assertEqual(page["items"][0][time_key], "01.12.2026")
                self.assertEqual(page["items"][0][party_key]["ИНН"], self.inn)
                self.assertNotIn("received_at", page["items"][0])
                self.assertNotIn("private", str(page))

    async def test_own_organizations_and_navigation(self):
        result = {"НашаОрганизация": [{"СвЮЛ": {"ИНН": self.inn, "КПП": "123456789", "Название": "Пример"},
                  "ДокументооборотПодключен": "Да"}, {"СвФЛ": {"Фамилия": "Примеров", "СНИЛС": "private"}}],
                  "Навигация": {"ЕстьЕще": "Нет"}}
        with patch.object(documents, "rpc", AsyncMock(return_value=result)) as rpc:
            page = await server.invoke("list_organizations", {"inn": self.inn, "kpp": "123456789"}, None)
            self.assertEqual(rpc.await_args.args[1], "СБИС.СписокНашихОрганизаций")
            self.assertEqual(rpc.await_args.args[2]["Фильтр"]["НашаОрганизация"]["СвЮЛ"]["КПП"], "123456789")
            self.assertTrue(page["items"][0]["edo_connected"])
            self.assertIsNone(page["items"][1]["edo_connected"])
            self.assertIsNone(page["next_page"])
            self.assertNotIn("private", str(page))
            with self.assertRaises(SabyError):
                await server.invoke("list_organizations", {"kpp": "123456789"}, None)
        for raw in ({}, {"НашаОрганизация": [], "Навигация": {"ЕстьЕще": "Да"}}):
            with patch.object(documents, "rpc", AsyncMock(return_value=raw)), self.assertRaises(SabyError):
                await server.invoke("list_organizations", {}, None)

    async def test_inbox_checkpoint_replay_and_tenant_filter(self):
        def page(doc, more):
            return {"items": [{"document_id": doc, "organization":{"ИНН":self.inn}, "title":"Акт",
                               "received_at":"01.12.2026", "type": "Акт"}], "has_more": more}
        first, last = page("a", True), page("b", False)
        with patch.object(monitor, "list_incoming", AsyncMock(side_effect=[first, SabyError("offline")])), self.assertRaises(SabyError):
            await monitor.collect_incoming(self.db, None, self.inn, self.org, self.now)
        self.assertIsNone(monitor.setting(self.db, "inbox_date"))
        with patch.object(monitor, "list_incoming", AsyncMock(side_effect=[first,last,first,last])):
            for _ in range(2):
                await monitor.collect_incoming(self.db, None, self.inn, self.org, self.now)
        self.assertEqual(monitor.setting(self.db,"inbox_date"), "2026-12-01")
        self.assertEqual(len(monitor.notification_feed()["items"]),2)
        with patch.dict(os.environ, {"SABY_NOTIFY_INN":"9876543210"}):
            self.assertEqual(monitor.notification_feed()["items"],[])
        last["items"][0]["organization"]["ИНН"] = "other"
        with patch.object(monitor, "list_incoming", AsyncMock(return_value=last)), self.assertRaises(SabyError):
            await monitor.collect_incoming(self.db, None, self.inn, self.org, self.now)

    async def test_filing_window_first_day_replay_unknown_and_filed(self):
        rows = [{"organization":self.org, "title":"Персонифицированные сведения за ноя'26", "due":"25.12.26",
                 "status":"Не создано","has_event":True},
                {"organization":self.org, "title":"ЕФС-1", "due":"25.12.26","status":"Не создано","has_event":True}]
        with patch.object(views, "snapshot", AsyncMock(return_value=rows)):
            prior = await views.report_calendar(self.org, date(2026,11,30))
            self.assertEqual(prior["reports"][0]["phase"],"upcoming")
            for _ in range(2):
                await monitor.collect_reports(self.db,self.org,self.now)
            feed = monitor.notification_feed()
            self.assertEqual(len(feed["items"]),2)
            self.assertIn("2026-12-01",feed["items"][0]["text"])
            self.assertIn("Уточните",feed["items"][1]["text"])
            self.assertEqual(monitor.notification_feed(after=feed["next_cursor"])["items"],[])
            rows[0]["status"]="Отчет сдан"
            await monitor.collect_reports(self.db,self.org,self.now)
            self.assertEqual(len(monitor.notification_feed()["items"]),1)

    async def test_org_specific_window_and_unassigned_column(self):
        path = views.profile_root() / "windows.json"
        rule = {"organization":self.org,"title":"Форма П","due":"2026-12-25","opens_on":"2026-12-03","source":"Указания к форме П"}
        path.write_text(json.dumps([rule]), encoding="utf-8")
        item = {"organization":self.org,"title":rule["title"],"due":"25.12.26","status":"Не создано","has_event":True}
        with patch.dict(os.environ, {"SABY_REPORT_WINDOWS":str(path)}), patch.object(views, "snapshot", AsyncMock(return_value=[item])):
            for day, phase in [(2,"upcoming"),(3,"open"),(27,"overdue")]:
                row = (await views.report_calendar(today=date(2026,12,day)))["reports"][0]
                self.assertEqual((row["phase"],row["opening_basis"]),(phase, rule["source"]))
            item["has_event"]=False
            self.assertEqual((await views.report_calendar())["reports"][0]["phase"],"assignment_unconfirmed")
        self.assertEqual(views.standard_opening("НД по НДС за IV кв'26"), date(2027,1,1))
        self.assertIsNone(views.standard_opening("Уведомление ЕНП за ноя'26"))

    async def test_balance_sign_zero_and_missing(self):
        rows = [{"account":"…0001", "balance":"−1 200 .07", "exchange":"Подключить"},
                {"account":"…0002", "balance":"0.00", "exchange":None},
                {"account":"…0003", "balance":"—", "exchange":None}]
        with patch.object(views, "snapshot", AsyncMock(return_value=rows)):
            balances = (await server.invoke("get_bank_balances",{},None))["accounts"]
        self.assertEqual([r["balance"] for r in balances],["-1200.07","0.00",None])
        self.assertEqual(balances[0]["exchange"],"Подключить")

    async def test_telegram_delivery_is_independent_of_mcp_cursor_and_checks_receipt(self):
        sent = []
        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok":True,"result":{"chat":{"id":123,"type":"private"},"message_id":7}})
        with self.db:
            monitor.add_event(self.db,"a","incoming","Новый документ",self.now)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            await monitor.deliver(self.db,http,True)
            await monitor.deliver(self.db,http,True)
            self.assertEqual(len(sent),1)
            self.assertEqual(monitor.notification_feed()["items"][0]["text"],"Новый документ")
            with patch.dict(os.environ, {"SABY_TG_CHAT_ID":"456"}), self.assertRaises(SabyError):
                await monitor.deliver(self.db,http,True)
        with self.db:
            monitor.add_event(self.db,"b","incoming","Второй документ",self.now)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(429, json={"ok":False}))) as http:
            with self.assertRaises(SabyError):
                await monitor.deliver(self.db,http,False)
        self.assertEqual(self.db.execute("SELECT sent FROM feed WHERE event_key='b'").fetchone()[0],0)

    async def test_stdio_subscriber_receives_update_and_reads_event(self):
        params = StdioServerParameters(command=sys.executable, args=["-B",str(Path(server.__file__).resolve())],
                                       env=dict(os.environ))
        arrived = asyncio.Event()
        async def handle(message):
            if isinstance(message, types.ResourceUpdatedNotification) and str(message.params.uri) == server.FEED_URI:
                arrived.set()
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer, message_handler=handle) as session:
            await session.initialize()
            listing = await session.list_resources()
            self.assertIn(server.FEED_URI,[str(r.uri) for r in listing.resources])
            await session.subscribe_resource(server.FEED_URI)
            with self.db:
                monitor.add_event(self.db,"new","incoming","Входящий акт",self.now)
            await asyncio.wait_for(arrived.wait(),timeout=15)
            result = await session.read_resource(server.FEED_URI)
            self.assertIn("Входящий акт",result.contents[0].text)

    async def test_real_browser_reads_local_account_and_report_fixtures(self):
        html = """<div column-key="A"><div class="EventsTable__GridBase__Head__Column">
          <div class="EventsTable__GridBase__Head__TextBlock" title="НД по НДС за IV кв'26"></div>
          <div class="EventsTable__GridBase__Head__ColumnBottomBlock" title="25.01.27"></div></div></div>
          <div data-qa="row"><div>ООО Тест</div><div column-key="A"><div data-name="EventsTable__GridBase__EventCell">
          <div title="Не создано"></div></div></div></div>
          <div data-qa="row" item-key="account"><div data-qa="money-bank-purseTree-name">Банк ..1234</div>
          <span class="controls-DecoratorMoney">− 12 003.42</span><div data-qa="bank-AccountsTree-integrationCol">Подключить</div></div>"""
        browser_context = views.browser_context
        async def with_fixture(pw):
            try:
                ctx = await browser_context(pw)
            except views.BrowserError as exc:
                if "not found" in str(exc) or "doesn't exist" in str(exc):
                    self.skipTest("Тесту DOM нужен установленный Edge/Chromium")
                raise
            await ctx.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
            return ctx
        (views.profile_root() / "saby-browser").mkdir()
        with patch.object(views,"browser_context",with_fixture):
            self.assertEqual((await views.bank_balances())["accounts"][0]["balance"],"-12003.42")
            reports = (await views.report_calendar(self.org,date(2027,1,1)))["reports"]
            self.assertEqual((reports[0]["phase"],reports[0]["opens_on"]),("open","2027-01-01"))
