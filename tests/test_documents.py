import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import documents
import server
from client import SabyClient, SabyError


class DocumentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {"SABY_APP_CLIENT_ID": "demo", "SABY_APP_SECRET": "demo-secret", "SABY_SECRET_KEY": "demo-key"})
        self.env.start()
        self.calls = []
        self.fail_rpc = False
        self.doc_id = str(uuid4())

        def handler(request):
            self.calls.append(request)
            if request.url.path == "/oauth/service/":
                return httpx.Response(200, json={"token": "secret-token"})
            if self.fail_rpc:
                return httpx.Response(500, json={"error": {"code": -32000, "message": "sensitive internal detail"}})
            body = json.loads(request.content)
            if body["method"] == "СБИС.СписокДокументов":
                return httpx.Response(200, json={"result": {"Документ": [{"Идентификатор": self.doc_id, "Тип": "СменаККМ", "СсылкаНаPDF": "https://private.invalid"}], "Навигация": {"ЕстьЕще": "Нет"}}, "id": 1})
            return httpx.Response(200, json={"result": {"Документ": {"Идентификатор": self.doc_id, "ИдентификаторСеанса": "secret", "Файл": {"Имя": "example", "Ссылка": "https://private.invalid"}, "Тип": "СменаККМ"}}, "id": 1})

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.api = SabyClient(self.http)

    async def asyncTearDown(self):
        await self.http.aclose()
        self.env.stop()

    async def test_list_schema_auth_navigation_and_redaction(self):
        result = await server.invoke("list_accounting_documents", {"document_type": "СменаККМ", "date_from": "2026-12-03", "date_to": "2026-12-04", "inn": "1234567890", "kpp": "123456789", "page": 1}, self.api)
        self.assertEqual(result["result"]["Документ"][0]["Тип"], "СменаККМ")
        self.assertNotIn("СсылкаНаPDF", result["result"]["Документ"][0])
        request = self.calls[-1]
        self.assertEqual(str(request.url), "https://online.sbis.ru/service/?srv=1")
        self.assertEqual(request.headers["X-SBISAccessToken"], "secret-token")
        self.assertEqual(request.headers["content-type"], "application/json-rpc;charset=utf-8")
        f = json.loads(request.content)["params"]["Фильтр"]
        self.assertEqual((f["ДатаС"], f["ДатаПо"], f["Навигация"]["Страница"]), ("03.12.2026", "04.12.2026", "1"))
        self.assertEqual(f["НашаОрганизация"]["СвЮЛ"]["КПП"], "123456789")

    async def test_read_is_scoped_and_removes_links_and_session(self):
        result = await server.invoke("read_accounting_document", {"document_id": self.doc_id}, self.api)
        self.assertNotIn("ИдентификаторСеанса", result["result"]["Документ"])
        self.assertNotIn("Ссылка", result["result"]["Документ"]["Файл"])
        self.assertEqual(json.loads(self.calls[-1].content)["method"], "СБИС.ПрочитатьДокумент")

    async def test_errors_and_invalid_arguments_are_safe(self):
        self.fail_rpc = True
        with self.assertRaises(SabyError) as error:
            await server.invoke("list_accounting_documents", {"document_type": "СменаККМ", "date_from": "2026-12-03", "date_to": "2026-12-04"}, self.api)
        self.assertNotIn("sensitive", str(error.exception))
        before = len(self.calls)
        for args in [{"document_type": "СменаККМ", "date_from": "2026-12-04", "date_to": "2026-12-03"}, {"document_type": "unsafe", "date_from": "2026-12-03", "date_to": "2026-12-04"}, {"document_type": "СменаККМ", "date_from": "2026-12-03", "date_to": "2026-12-04", "kpp": "123456789"}]:
            with self.assertRaises(Exception):
                await server.invoke("list_accounting_documents", args, self.api)
        self.assertEqual(len(self.calls), before)
        with self.assertRaises(SabyError):
            await documents.rpc(self.api, "СБИС.УдалитьДокумент", {})


if __name__ == "__main__":
    unittest.main()
