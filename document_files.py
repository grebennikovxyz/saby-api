"""Retrieve Saby's original document ZIP and return a selected file to the requesting MCP session."""

import base64
import shutil
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import PurePosixPath
from tempfile import SpooledTemporaryFile
from urllib.parse import quote, urlsplit
from zipfile import ZipFile, is_zipfile

from mcp import types

from client import SabyError, rpc

MAX_DOWNLOAD = 256 * 1024 * 1024
MAX_MESSAGE = 8 * 1024 * 1024


@asynccontextmanager
async def download(client, url, *, require_zip=True):
    limit = MAX_DOWNLOAD if require_zip else MAX_MESSAGE
    target = urlsplit(url)
    trusted = {"online.sbis.ru", "online.saby.ru", "disk.sbis.ru", "disk.saby.ru"}
    if (
        target.scheme != "https"
        or target.hostname not in trusted
        or target.username is not None
        or target.password is not None
        or target.port not in (None, 443)
    ):
        raise SabyError("Неподдерживаемый адрес файла Saby.")
    headers = (
        {"X-SBISAccessToken": await client.get_token()}
        if target.hostname in {"online.sbis.ru", "online.saby.ru"}
        else {}
    )
    with SpooledTemporaryFile(max_size=4 * 1024 * 1024 if require_zip else limit) as f:
        async with client.http.stream(
            "GET", url, headers=headers, follow_redirects=False
        ) as response:
            if response.status_code != 200:
                raise SabyError("Saby не выдал запрошенный файл.")
            async for block in response.aiter_bytes():
                if f.tell() + len(block) > limit:
                    raise SabyError(f"Размер файла превышает {limit // (1024 * 1024)} МиБ.")
                f.write(block)
        if require_zip and not is_zipfile(f):
            raise SabyError("Saby вернул файл другого формата.")
        f.seek(0)
        yield f


def file_result(uri, name, mime, data):
    return types.CallToolResult(content=[
        types.TextContent(type="text", text=f"Файл {name} из Saby."),
        types.EmbeddedResource(type="resource", resource=types.BlobResourceContents(
            uri=uri, mime_type=mime, blob=base64.b64encode(data).decode("ascii")
        )),
    ])


async def attachment_archive(client, url, archive, name):
    async with download(client, url) as src:
        with archive.open(name, "w", force_zip64=True) as out:
            shutil.copyfileobj(src, out)


async def read(client, args, *, listing):
    uid = args["document_id"]
    result = await rpc(
        client, "СБИС.ПрочитатьДокумент", {"Документ": {"Идентификатор": uid}}
    )
    doc = result.get("Документ", result)
    if (
        not isinstance(doc, dict)
        or str(doc.get("Идентификатор")).lower() != uid.lower()
        or not doc.get("СсылкаНаАрхив")
    ):
        raise SabyError(
            "Saby не вернул архив последней редакции запрошенного документа."
        )
    async with download(client, doc["СсылкаНаАрхив"]) as src:
        h = sha256()
        while chunk := src.read(1024 * 1024):
            h.update(chunk)
        revision = h.hexdigest()
        if args.get("archive_sha256") and args["archive_sha256"] != revision:
            raise SabyError(
                "Архив документа изменился. Повторно запросите список файлов."
            )
        src.seek(0)
        with ZipFile(src) as z:
            entries = [m for m in z.infolist() if not m.is_dir()]
            if listing:
                if (
                    sum(m.file_size for m in entries if m.file_size <= MAX_MESSAGE)
                    > MAX_DOWNLOAD
                ):
                    raise SabyError(
                        "Суммарный размер файлов для проверки превышает 256 МиБ."
                    )
                files = []
                for i, member in enumerate(entries):
                    item = {
                        "index": i,
                        "name": member.filename,
                        "size": member.file_size,
                    }
                    if member.file_size <= MAX_MESSAGE:
                        item["file_sha256"] = sha256(z.read(member)).hexdigest()
                    files.append(item)
                return {
                    "document_id": uid,
                    "archive_sha256": revision,
                    "edition": "Последняя редакция, доступная для выгрузки",
                    "files": files,
                }
            if "index" in args:
                i = args["index"]
                if not 0 <= i < len(entries):
                    raise SabyError(
                        "Нет файла с таким номером в выбранной версии архива."
                    )
                member = entries[i]
                if member.file_size > MAX_MESSAGE:
                    raise SabyError("Файл превышает 8 МиБ для передачи через MCP.")
                with z.open(member) as stream:
                    data = stream.read(MAX_MESSAGE + 1)
                if sha256(data).hexdigest() != args["file_sha256"]:
                    raise SabyError(
                        "Выбранный файл изменился. Запросите список файлов ещё раз."
                    )
                name = PurePosixPath(member.filename.replace(chr(92), "/")).name
                mime = {
                    ".pdf": "application/pdf",
                    ".xml": "application/xml",
                    ".sig": "application/octet-stream",
                    ".p7s": "application/pkcs7-signature",
                }.get(PurePosixPath(name).suffix.lower(), "application/octet-stream")
            else:
                src.seek(0)
                data = src.read(MAX_MESSAGE + 1)
                name = f"document-{uid}.zip"
                mime = "application/zip"
        if len(data) > MAX_MESSAGE:
            raise SabyError(
                "Архив превышает 8 МиБ. Запросите список и выберите отдельный файл."
            )
        uri = f"saby://documents/{uid}/{revision}/{quote(name, safe='')}"
        return file_result(uri, name, mime, data)
