import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ofd
from client import SabyError


class OfdTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {"SABY_OFD_LOGIN": "example", "SABY_OFD_PASSWORD": "not-a-real-password"})
        self.env.start()
        self.calls = []
        self.fail_register = False

        def handler(request):
            self.calls.append(request)
            if request.url.path == "/oauth/service/":
                return httpx.Response(200, json={"sid": "test-session"})
            if request.url.path.endswith("/kkts"):
                return httpx.Response(200, json=[{"regId": "00001234"}, {"regId": "00005678"}])
            if self.fail_register and "00005678" in request.url.path:
                return httpx.Response(403)
            return httpx.Response(200, json=[{"shiftNumber": 2, "incomeSum": 100, "returnCashSum": 15, "cashSum": 30, "eCashSum": 70}])

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.api = ofd.OfdClient(self.http)
        self.args = {"inn": "1234567890", "dateFrom": "2026-12-03T00:00:00", "dateTo": "2026-12-04T00:00:00"}

    async def asyncTearDown(self):
        await self.http.aclose()
        self.env.stop()

    async def test_all_registers_and_official_results(self):
        result = await ofd.shifts(self.api, self.args)
        self.assertTrue(result["complete"])
        self.assertEqual([x["regId"] for x in result["registers"]], ["00001234", "00005678"])
        self.assertEqual(result["registers"][0]["shifts"][0]["returnCashSum"], 15)
        self.assertEqual(self.calls[0].url.host, "api.saby.ru")
        self.assertEqual(self.calls[1].headers["cookie"], "sid=test-session")
        self.assertEqual(self.calls[2].url.params["accounting"], "byOpen")
        self.assertEqual(len([c for c in self.calls if c.url.path == "/oauth/service/"]), 1)

    async def test_partial_failure_is_never_reported_complete(self):
        self.fail_register = True
        result = await ofd.shifts(self.api, self.args)
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["registers"]), 1)
        self.assertEqual(result["errors"][0]["regId"], "00005678")
        self.assertNotIn("test-session", str(result))

    async def test_ambiguity_pagination_and_bad_ranges(self):
        with self.assertRaises(SabyError):
            await ofd.shifts(self.api, {**self.args, "startId": 10})
        with self.assertRaises(SabyError):
            await ofd.shifts(self.api, {**self.args, "dateTo": "2026-12-12T00:00:00"})
        with self.assertRaises(SabyError):
            await self.api.get(self.args["inn"], "../leak")
        self.assertEqual(self.calls, [])
        result = await ofd.shifts(self.api, {**self.args, "regId": "00001234", "limit": 1, "startId": 5})
        self.assertFalse(result["complete"])
        self.assertTrue(result["registers"][0]["possibly_more"])
        self.assertEqual(self.calls[-1].url.params["startId"], "5")

    async def test_missing_credentials_does_not_send_request(self):
        del os.environ["SABY_OFD_PASSWORD"]
        with self.assertRaisesRegex(SabyError, "SABY_OFD_PASSWORD"):
            await self.api.get(self.args["inn"], "kkts")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
