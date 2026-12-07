import json
import unittest
from unittest.mock import AsyncMock
from uuid import UUID

import httpx

import server
from client import SabyClient, SabyError


DOC = str(UUID(int=1))
EVENT = str(UUID(int=2))
ORG = {"inn": "1234567890", "kpp": "123456789"}
PERIOD = {**ORG, "date_from": "2026-11-01", "date_to": "2026-11-30"}


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.result = None

        def respond(request):
            self.calls.append(request)
            if request.method == "GET":
                return httpx.Response(200, json=self.result)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": self.result})

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(self.http.aclose)
        self.client = SabyClient(self.http)
        self.client.get_token = AsyncMock(return_value="test")

    async def run_tool(self, name, args):
        return await server.invoke(name, args, self.client)

    def body(self):
        return json.loads(self.calls[-1].content)

    async def test_setup_for_office_without_sales_point(self):
        profile = await self.run_tool("setup_saby", {})
        self.assertEqual(profile["status"], "connected")
        self.assertEqual(self.calls, [])
        self.result = {"НашаОрганизация": [], "Навигация": {"ЕстьЕще": "Нет"}}
        self.assertEqual((await self.run_tool("setup_saby", {"section": "organizations"}))["organizations_visible"], 0)
        self.assertEqual(self.body()["method"], "СБИС.СписокНашихОрганизаций")
        self.result = {"salesPoints": []}
        self.assertEqual((await self.run_tool("setup_saby", {"section": "retail"}))["points_visible"], 0)

    async def test_hr_selected_organization_and_allowed_fields(self):
        self.result = {"Сотрудник": [{"Имя": "Пример", "Должность": {"Название": "Мастер"}, "ИНН": "private", "ЛичныеДанные": {"АдресРег": "private"}}],
                       "Навигация": {"ЕстьЕще": "Да"}}
        page = await self.run_tool("list_employees", {**ORG, "page": 2})
        self.assertEqual(page["items"], [{"Имя": "Пример", "Должность": {"Название": "Мастер"}}])
        self.assertEqual(page["next_page"], 3)
        params = self.body()["params"]["Параметр"]
        self.assertEqual(params["Фильтр"]["НашаОрганизация"]["СвЮЛ"]["КПП"], ORG["kpp"])
        self.assertEqual(params["Навигация"]["Страница"], "2")
        self.result = {"Подразделение": [], "Навигация": {"ЕстьЕще": "Нет"}}
        self.assertIsNone((await self.run_tool("list_departments", ORG))["next_page"])
        self.assertEqual(self.body()["method"], "СБИС.СписокПодразделений")

    async def test_warehouse_list_and_read(self):
        row = {"id": DOC, "name": "Склад", "code": "1", "address": None, "organization": {**ORG, "private": True}}
        self.result = {"warehouses": [row], "hasMore": True}
        page = await self.run_tool("list_warehouses", {"page_size": 1, "page": 2})
        self.assertEqual(page["next_page"], 3)
        self.assertEqual(self.body()["params"], {"filter": {"page": 2, "limit": 1}})
        self.assertEqual(self.body()["protocol"], 5)
        self.assertEqual(str(self.calls[-1].url), "https://online.sbis.ru/service/")
        self.result = row
        self.assertEqual((await self.run_tool("get_warehouse", {"warehouse_id": DOC}))["organization"], ORG)
        self.assertEqual(self.body()["params"], {"requisites": {"id": DOC}})
        self.result = {"warehouses": [], "hasMore": True}
        with self.assertRaises(SabyError):
            await self.run_tool("list_warehouses", {})

    async def test_crm_protocol_uses_column_names_and_preserves_null(self):
        self.result = {"_type": "record", "s": [{"n": k} for k in ("Результат", "Статус", "Активность", "Ошибка")], "d": [None, "success", False, "private"]}
        row = await self.run_tool("get_crm_lead_status", {"lead_id": DOC})
        self.assertEqual(row, {"Результат": None, "Статус": "success", "Активность": False})
        self.assertEqual(self.body()["protocol"], 6)
        self.assertEqual(self.body()["params"], {"ИдентификаторДокумента": DOC})
        self.result["d"][1] = "fail"
        with self.assertRaises(SabyError) as error:
            await self.run_tool("get_crm_lead_status", {"lead_id": DOC})
        self.assertNotIn("private", str(error.exception))

    async def test_reporting_continuation_and_event_metadata(self):
        event = {"Идентификатор": EVENT, "ДатаВремя": "02.11.2026 10:00:02", "Название": "Доставка", "Вложение": [{"Ссылка": "private"}]}
        self.result = {"Документ": [{"Идентификатор": DOC, "НашаОрганизация": {"СвЮЛ": {"ИНН": ORG["inn"], "КПП": ORG["kpp"]}},
                                    "Состояние": {"Название": "Отправлен"}, "Событие": [event]}], "Навигация": {"ЕстьЕще": "Да"}}
        page = await self.run_tool("list_reporting_events", PERIOD)
        self.assertNotIn("private", str(page))
        self.assertEqual(page["items"][0]["status"], "Отправлен")
        cursor = page["next_cursor"]
        self.result = {"Документ": [], "Навигация": {"ЕстьЕще": "Нет"}}
        self.assertIsNone((await self.run_tool("list_reporting_events", {**PERIOD, "cursor": cursor}))["next_cursor"])
        filt = self.body()["params"]["Фильтр"]
        self.assertEqual((filt["ТолькоОтчетность"], filt["ТолькоЭДО"]), ("Да", "Нет"))
        self.assertEqual((filt["ИдентификаторСобытия"], filt["ИдентификаторДокумента"]), (EVENT, DOC))
        self.assertEqual(filt["ДатаВремяС"], "02.11.2026 10.00.02")
        with self.assertRaises(SabyError):
            await self.run_tool("list_reporting_events", {**PERIOD, "cursor": {**cursor, "event_at": "01.10.2026 00.00.00"}})

    async def test_clients_and_retail_use_read_only_routes(self):
        self.result = {"outcome": {"hasMore": False}}
        for name, args, path in [
            ("list_service_staff", {"pointId": 7, "nomenclatures": [2, 4]}, "/master/list"),
            ("get_service_availability", {"pointId": 7, "masters": [2, 4]}, "/master/calendar"),
            ("list_catalog", {"pointId": 7}, "/v2/nomenclature/list")
        ]:
            self.assertEqual(await self.run_tool(name, args), self.result)
            req = self.calls[-1]
            self.assertEqual((req.method, req.url.path), ("GET", "/retail" + path))
            for key in ("masters", "nomenclatures"):
                if key in args:
                    self.assertEqual(req.url.params.get_list(key), ["2", "4"])
