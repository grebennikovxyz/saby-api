import base64
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx

import backup_sources
import documents
import server
from client import SabyClient, SabyError

DOC, ATT, EVENT = (str(UUID(int=i)) for i in (1, 2, 3))
SCOPE = {"document_id": DOC, "inn": "1234567890", "kpp": "123456789"}


class NoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.attachment = {"Идентификатор": ATT, "Служебный": "Нет", "Зашифрован": "Нет",
                           "Файл": {"Имя": "notice.pdf", "Ссылка": "https://disk.sbis.ru/example"}}
        self.doc = {"Идентификатор": DOC, "Направление": "Входящий", "Тип": "RequirementFNS",
                    "НашаОрганизация": {"СвЮЛ": {"ИНН": SCOPE["inn"], "КПП": SCOPE["kpp"]}},
                    "Срок": "23.12.2026", "Состояние": {"Название": "Отправлена квитанция"},
                    "Событие": [{"Идентификатор": EVENT, "Название": "ДокументНО", "ДатаВремя": "04.12.2026 11.12.13"}],
                    "Вложение": [self.attachment]}
        self.rpc = self.enterContext(patch("regulator.rpc", new=AsyncMock(return_value=self.doc)))
        self.gets = []
        self.payload = b"%PDF-test"

        def get(request):
            self.assertEqual(request.method, "GET")
            self.assertNotIn("X-SBISAccessToken", request.headers)
            self.gets.append(request.url.host)
            return httpx.Response(200, content=self.payload)

        http = httpx.AsyncClient(transport=httpx.MockTransport(get))
        self.addAsyncCleanup(http.aclose)
        self.client = SabyClient(http)

    async def tool(self, file=False, **overrides):
        args = {**SCOPE, **({"attachment_id": ATT} if file else {}), **overrides}
        return await server.invoke("get_regulator_file" if file else "get_regulator_notice", args, self.client)

    async def test_scoped_card_and_file(self):
        row = await self.tool()
        self.assertEqual(row["notice_kind"], "fns_demand")
        self.assertIsNone(row["response_due"])
        self.assertEqual(row["reply_status"], "unknown")
        self.assertEqual(row["events"][0]["event"], "ДокументНО")
        self.assertNotIn("https://", str(row))
        self.assertFalse(row["attachments"][0]["service"])
        self.assertEqual(self.gets, [])
        self.doc["Расширение"] = {"СрокОтвета": "20.12.2026"}
        self.assertEqual((await self.tool())["response_due"], "2026-12-20")
        blob = (await self.tool(True)).content[1].resource
        self.assertEqual((blob.mime_type, base64.b64decode(blob.blob)), ("application/pdf", self.payload))
        self.rpc.assert_awaited_with(self.client, "СБИС.ПрочитатьДокумент", {"Документ": {"Идентификатор": DOC}})

    async def test_scope_attachment_and_encryption_before_download(self):
        for args in ({"inn": "9876543210"}, {"kpp": "987654321"}, {"attachment_id": EVENT},
                     {"document_id": EVENT}, {"decrypt": True}):
            with self.subTest(args=args), self.assertRaises(SabyError):
                await self.tool(True, **args)
        self.attachment["ТипШифрования"] = "Локальное"
        with self.assertRaises(SabyError):
            await self.tool(True)
        self.attachment["Зашифрован"] = "Да"
        with self.assertRaises(SabyError):
            await self.tool(True)
        with patch.dict(os.environ, {"SABY_DECRYPT_CERT_THUMBPRINT": ""}), self.assertRaises(SabyError):
            await self.tool(True, decrypt=True)
        self.doc["Тип"] = "СчетВх"
        with self.assertRaises(SabyError):
            await self.tool(True)
        self.assertEqual(self.gets, [])

    async def test_cursor_after_page_from_other_organization(self):
        period = {"inn": SCOPE["inn"], "kpp": "999999999", "date_from": "2026-12-01", "date_to": "2026-12-07"}
        other = {"Документ": [self.doc], "Навигация": {"ЕстьЕще": "Да"}}
        with patch("documents.rpc", new=AsyncMock(return_value=other)):
            result = await documents.reporting_events(None, period, notices_only=True)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["next_cursor"]["event_id"], EVENT)
        fetch = AsyncMock(side_effect=[result, {"items": ["target"], "has_more": False}])
        self.assertEqual([p async for p in backup_sources.pages(fetch, period, cursor=True)], [[], ["target"]])
        self.assertEqual(fetch.await_args.args[0]["cursor"], result["next_cursor"])

    @unittest.skipUnless(sys.platform == "win32", "Windows certificate store")
    async def test_decrypt_cms_in_memory_with_pinned_recipient(self):
        import win32crypt

        # The ephemeral recipient never enters the user's personal certificate store.
        script = """$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Security.Cryptography.Pkcs
$rsa = [System.Security.Cryptography.RSA]::Create(2048)
$req = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new("CN=Saby test", $rsa, "SHA256", [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
$cert = $req.CreateSelfSigned([DateTimeOffset]::UtcNow.AddDays(-1), [DateTimeOffset]::UtcNow.AddDays(1))
$msg = [System.Security.Cryptography.Pkcs.EnvelopedCms]::new([System.Security.Cryptography.Pkcs.ContentInfo]::new([byte[]](1,2,3,4)))
$msg.Encrypt([System.Security.Cryptography.Pkcs.CmsRecipient]::new($cert))
@{pfx=[Convert]::ToBase64String($cert.Export("Pfx"));cms=[Convert]::ToBase64String($msg.Encode());thumb=$cert.Thumbprint} | ConvertTo-Json -Compress"""
        ps = shutil.which("pwsh") or shutil.which("powershell")
        fixture = json.loads(subprocess.check_output([ps, "-NoProfile", "-NonInteractive", "-Command", script]))
        personal = win32crypt.PFXImportCertStore(base64.b64decode(fixture["pfx"]), "", 0x8000)  # PKCS12_NO_PERSIST_KEY
        self.payload = base64.b64decode(fixture["cms"])
        self.attachment["Файл"]["Имя"] = "original.bin"
        self.attachment["Зашифрован"] = "Да"
        original = win32crypt.CertOpenStore
        def open_test_store(provider, encoding, crypt_provider, flags, name):
            return personal if name == "MY" else original(provider, encoding, crypt_provider, flags, name)

        with patch("win32crypt.CertOpenStore", side_effect=open_test_store):
            with patch.dict(os.environ, {"SABY_DECRYPT_CERT_THUMBPRINT": fixture["thumb"]}):
                plain = (await self.tool(True, decrypt=True)).content[1].resource.blob
                self.assertEqual(base64.b64decode(plain), bytes((1, 2, 3, 4)))
            with patch.dict(os.environ, {"SABY_DECRYPT_CERT_THUMBPRINT": "0" * 40}), self.assertRaises(SabyError):
                await self.tool(True, decrypt=True)
