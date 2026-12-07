import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import client
import server


class SabyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.env = patch.dict(os.environ, {"SABY_APP_CLIENT_ID": "demo", "SABY_APP_SECRET": "demo-secret", "SABY_SECRET_KEY": "demo-key", "SABY_ENABLE_WRITES": "1", "SABY_STATE_DIR": self.tmp.name})
        self.env.start()
        self.calls = []
        self.fail_create = False
        self.external_id = str(uuid4())

        def handler(request):
            self.calls.append(request)
            if request.url.host == "online.sbis.ru":
                return httpx.Response(200, json={"token": "secret-token"})
            if request.url.path.endswith("/order/create"):
                if self.fail_create:
                    raise httpx.ReadTimeout("lost response")
                return httpx.Response(200, json={"externalId": self.external_id})
            return httpx.Response(200, json={"salesPoints": [{"id": 4}], "outcome": {"hasMore": False}})

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.api = client.SabyClient(self.http)

    async def asyncTearDown(self):
        await self.http.aclose()
        self.env.stop()
        self.tmp.cleanup()

    def order(self):
        return {"request_id": str(uuid4()), "pointId": 4, "customer": {"name": "Учебный", "phone": "000"}, "datetime": "2026-12-04 12:00:00", "nomenclatures": [{"id": 5, "count": 1, "priceListId": 8}], "delivery": {"isPickup": True, "paymentType": "cash"}}

    async def test_fixed_auth_and_read(self):
        result = await server.invoke("list_points", {"withPrices": True}, self.api)
        self.assertEqual(result["salesPoints"][0]["id"], 4)
        self.assertEqual(self.calls[0].url.host, "online.sbis.ru")
        self.assertEqual(self.calls[1].url.host, "api.sbis.ru")
        self.assertEqual(self.calls[1].headers["X-SBISAccessToken"], "secret-token")
        self.assertEqual(self.calls[1].url.params["withPrices"], "true")

    async def test_order_repeat_and_parameter_change(self):
        order = self.order()
        result = await server.invoke("create_delivery_order", order, self.api)
        self.assertEqual(result["externalId"], self.external_id)
        repeat = await server.invoke("create_delivery_order", order, self.api)
        self.assertEqual(repeat["status"], "created")
        self.assertEqual(sum(r.method == "POST" and r.url.host == "api.sbis.ru" for r in self.calls), 1)
        changed = {**order, "pointId": 7}
        with self.assertRaises(ValueError):
            await server.invoke("create_delivery_order", changed, self.api)

    async def test_unknown_result_is_never_retried(self):
        order = self.order()
        self.fail_create = True
        with self.assertRaises(client.SabyError):
            await server.invoke("create_delivery_order", order, self.api)
        self.fail_create = False
        result = await server.invoke("create_delivery_order", order, self.api)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(sum(r.method == "POST" and r.url.host == "api.sbis.ru" for r in self.calls), 1)

    async def test_reject_invalid_inputs_and_disabled_write(self):
        with self.assertRaises(Exception):
            await server.invoke("get_item", {"externalId": "../../other"}, self.api)
        order = self.order()
        order["delivery"] = {"isPickup": False, "paymentType": "cash"}
        with self.assertRaises(Exception):
            await server.invoke("create_delivery_order", order, self.api)
        os.environ["SABY_ENABLE_WRITES"] = "0"
        with self.assertRaises(client.SabyError):
            await server.invoke("create_delivery_order", self.order(), self.api)
        self.assertEqual(self.calls, [])

    async def test_booking_and_scope(self):
        booking = {"request_id": str(uuid4()), "pointId": 4, "customer": {"name": "Гость", "phone": "000"}, "datetime": "2026-12-04 12:00:00", "booking": {"woTable": True, "visitors": 2}}
        await server.invoke("create_booking", booking, self.api)
        self.assertEqual((await server.invoke("create_booking", booking, self.api))["status"], "created")
        os.environ["SABY_APP_CLIENT_ID"] = "second-account"
        await server.invoke("create_booking", booking, self.api)
        self.assertEqual(sum(r.method == "POST" and r.url.host == "api.sbis.ru" for r in self.calls), 2)


if __name__ == "__main__":
    unittest.main()
