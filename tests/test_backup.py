import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

import backup
import backup_sources
from client import SabyError


class BackupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / "external"
        self.root.mkdir()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "SABY_STATE_DIR": str(self.tmp / "state"),
                    "SABY_APP_CLIENT_ID": "example",
                    "SABY_LEAVE_EXPORT": "",
                    "SABY_STOCK_EXPORT": "",
                    "SABY_CRM_EXPORT": "",
                    "SABY_STATEMENTS_DIR": "",
                },
            )
        )
        self.clock = self.enterContext(patch("backup.now"))
        self.clock.return_value = datetime(2027, 12, 20, 12, tzinfo=backup.MOSCOW)
        self.collect = self.enterContext(
            patch("backup.collect", new_callable=AsyncMock)
        )

        async def capture(kind, plan, c, start, end, instant, z):
            z.writestr(
                kind + "/data.json", json.dumps([start.isoformat(), end.isoformat()])
            )

        self.collect.side_effect = capture

    def offer(self, **extra):
        return backup.prepare(
            {"services": ["hr"], "storage_folder": str(self.root), **extra}
        )

    async def test_consent_and_expiry(self):
        self.assertEqual(await backup.run_due(), {"status": "disabled"})
        offer = self.offer()
        self.assertFalse(Path(offer["plan"]["folder"]).exists())
        self.assertFalse(backup.status()["enabled"])
        with self.assertRaises(SabyError):
            backup.confirm("wrong")
        self.clock.return_value += timedelta(minutes=31)
        with self.assertRaises(SabyError):
            backup.confirm(offer["confirmation_id"])
        self.collect.assert_not_called()
        first = self.offer()
        second = self.offer(services=["organizations"])
        with self.assertRaises(SabyError):
            backup.confirm(first["confirmation_id"])
        ok = backup.confirm(second["confirmation_id"])
        self.assertTrue(Path(ok["plan"]["folder"]).is_dir())
        self.assertEqual(ok["next_scheduled"], "2028-01-01")
        self.collect.assert_not_called()

    async def test_first_of_month_single_verified_snapshot(self):
        offer = self.offer()
        backup.confirm(offer["confirmation_id"])
        self.clock.return_value = datetime(2028, 1, 1, 2, 59, tzinfo=backup.MOSCOW)
        self.assertEqual((await backup.run_due())["status"], "idle")
        self.clock.return_value += timedelta(minutes=1)
        result = await backup.run_due()
        self.assertEqual(result["status"], "complete")
        with ZipFile(result["path"]) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(
                json.loads(z.read("hr/data.json")), ["2027-12-01", "2027-12-31"]
            )
        self.assertEqual((await backup.run_due())["status"], "idle")
        self.collect.assert_awaited_once()
        backup.disable()
        self.assertTrue(Path(result["path"]).is_file())
        self.assertEqual((await backup.run_due())["status"], "disabled")

    async def test_catchup_and_backfill_after_restart(self):
        backup.confirm(self.offer(history_from="2027-11-14")["confirmation_id"])
        self.assertEqual((await backup.run_due())["status"], "idle")
        self.clock.return_value = datetime(2028, 3, 3, 10, tzinfo=backup.MOSCOW)
        dates = []
        for _ in range(4):
            result = await backup.run_due()
            with ZipFile(result["path"]) as z:
                dates.append(json.loads(z.read("hr/data.json")))
        self.assertEqual(dates[0], ["2027-11-14", "2027-11-30"])
        self.assertEqual(dates[-1], ["2028-02-01", "2028-02-29"])
        self.assertEqual((await backup.run_due())["status"], "idle")

    async def test_offline_storage_and_partial_retry(self):
        offer = self.offer(services=["banks", "hr"])
        dest = Path(backup.confirm(offer["confirmation_id"])["plan"]["folder"])
        mark = dest / backup.MARKER
        before = mark.read_bytes()
        mark.unlink()
        self.clock.return_value = datetime(2028, 1, 3, tzinfo=backup.MOSCOW)
        self.assertEqual((await backup.run_due())["status"], "failed")
        self.collect.assert_not_called()
        self.assertFalse(mark.exists())
        mark.write_bytes(before)
        self.clock.return_value += timedelta(days=2)
        self.collect.side_effect = [SabyError("Нет прав"), None]
        partial = await backup.run_due()
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["sections"]["hr"]["status"], "ok")
        self.assertEqual((await backup.run_due())["status"], "idle")
        self.clock.return_value += timedelta(days=2)
        self.collect.side_effect = None
        self.assertEqual((await backup.run_due())["status"], "complete")
        self.assertTrue(Path(partial["path"]).exists())

    async def test_concurrent_workers_and_revocation(self):
        backup.confirm(self.offer()["confirmation_id"])
        self.clock.return_value = datetime(2028, 1, 2, tzinfo=backup.MOSCOW)
        entered, leave = asyncio.Event(), asyncio.Event()

        async def slow(*args):
            entered.set()
            await leave.wait()

        self.collect.side_effect = slow
        job = asyncio.create_task(backup.run_due())
        await asyncio.wait_for(entered.wait(), 3)
        self.assertEqual((await backup.run_due())["status"], "busy")
        backup.disable()
        leave.set()
        self.assertEqual((await job)["status"], "cancelled")
        self.assertFalse(list(self.root.rglob("*.zip")))

    async def test_actual_copy_of_monthly_export(self):
        folder = self.tmp / "exports"
        month = folder / "2027-12" / "Space"
        month.mkdir(parents=True)
        (month / "document.pdf").write_bytes(b"%PDF-synthetic")
        self.enterContext(
            patch.dict(os.environ, {"SABY_BACKUP_EXPORT_DIR": str(folder)})
        )
        backup.confirm(self.offer(services=["exports"])["confirmation_id"])
        self.collect.side_effect = backup_sources.collect
        self.clock.return_value = datetime(2028, 1, 2, tzinfo=backup.MOSCOW)
        res = await backup.run_due()
        with ZipFile(res["path"]) as z:
            self.assertEqual(
                z.read("exports/files/Space/document.pdf"), b"%PDF-synthetic"
            )
            self.assertEqual(json.loads(z.read("manifest.json"))["status"], "complete")

    async def test_profile_isolation(self):
        ok = backup.confirm(self.offer()["confirmation_id"])
        with patch.dict(os.environ, {"SABY_STATE_DIR": str(self.tmp / "other")}):
            self.assertFalse(backup.status()["enabled"])
            new = self.offer()
            self.assertNotEqual(new["plan"]["folder"], ok["plan"]["folder"])
