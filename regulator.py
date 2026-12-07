"""Read a regulator notice and a selected original under the same organization scope."""
import asyncio
from hashlib import sha256
from io import BytesIO
import os
from pathlib import PurePosixPath
import re
import sys
from urllib.parse import quote
from zipfile import is_zipfile

import documents
from client import SabyError, rpc
from document_files import download, file_result


def certificate_id():
    thumb = os.getenv("SABY_DECRYPT_CERT_THUMBPRINT", "").replace(" ", "")
    if sys.platform != "win32" or not re.fullmatch(r"[0-9a-fA-F]{40}", thumb):
        raise SabyError("Для расшифровки настройте отпечаток сертификата получателя на Windows-хосте MCP.")
    return bytes.fromhex(thumb)


def decrypt_cms(data, thumb):
    import pywintypes
    import win32crypt
    import win32cryptcon as flags

    try:
        personal = win32crypt.CertOpenStore(
            flags.CERT_STORE_PROV_SYSTEM, 0, None, flags.CERT_SYSTEM_STORE_CURRENT_USER |
            flags.CERT_STORE_READONLY_FLAG | flags.CERT_STORE_OPEN_EXISTING_FLAG, "MY"
        )
        return decrypt_from_store(personal, data, thumb)
    except pywintypes.error:
        raise SabyError("Не удалось расшифровать файл. Проверьте сертификат получателя, доступ к ключу без запроса PIN и поддержку формата криптопровайдером.") from None


def decrypt_from_store(personal, data, thumb):
    import win32crypt
    import win32cryptcon as flags

    for cert in personal.CertEnumCertificatesInStore():
        if cert.CertGetCertificateContextProperty(flags.CERT_SHA1_HASH_PROP_ID) == thumb:
            selected = win32crypt.CertOpenStore(flags.CERT_STORE_PROV_MEMORY, 0, None, 0, None)
            selected.CertAddCertificateLinkToStore(cert, flags.CERT_STORE_ADD_NEW)
            plain, _ = win32crypt.CryptDecryptMessage(
                {"CertStores": (selected,), "Flags": flags.CRYPT_MESSAGE_SILENT_KEYSET_FLAG}, data
            )
            return plain
    raise SabyError("В личном хранилище пользователя MCP нет выбранного сертификата расшифровки.")


def encryption(attachment):
    flag, method = attachment.get("Зашифрован"), attachment.get("ТипШифрования")
    if flag == "Нет" and method in (None, "", "Отсутствует"):
        return "plain"
    if flag == "Да" and method in (None, "", "Пользовательское", "Локальное"):
        return "encrypted"
    return "unknown"


async def read(client, args, *, with_file):
    uid = args["document_id"].lower()
    result = await rpc(client, "СБИС.ПрочитатьДокумент", {"Документ": {"Идентификатор": uid}})
    doc = result.get("Документ", result)
    if (not isinstance(doc, dict) or str(doc.get("Идентификатор")).lower() != uid
            or not documents.same_organization(doc, args) or not documents.regulator_kind(doc)):
        raise SabyError("В выбранной организации не подтверждён входящий документ госоргана с таким идентификатором.")

    files = []
    selected = None
    for a in doc.get("Вложение", []):
        if a.get("Удален") == "Да":
            continue
        f = a.get("Файл") or {}
        attachment_id = str(a.get("Идентификатор") or "").lower()
        name = PurePosixPath(str(f.get("Имя") or "").replace(chr(92), "/")).name
        meta = {"attachment_id": attachment_id or None, "name": name or None, "type": a.get("Тип"),
                "subtype": a.get("Подтип"), "direction": a.get("Направление"),
                "service": {"Да": True, "Нет": False}.get(a.get("Служебный")),
                "encryption": encryption(a), "has_file": bool(f.get("Ссылка") and name and attachment_id)}
        files.append(meta)
        if with_file and attachment_id == args["attachment_id"].lower():
            if selected is not None:
                raise SabyError("Saby вернул повторяющийся идентификатор вложения.")
            selected = meta, f.get("Ссылка")

    if not with_file:
        events = [{"event": e.get("Название"), "at": e.get("ДатаВремя"),
                   "status": (e.get("Состояние") or {}).get("Название")} for e in doc.get("Событие", [])]
        return {"document_id": uid, "title": doc.get("Название"), "number": doc.get("Номер"),
                "date": doc.get("Дата"), "status": (doc.get("Состояние") or {}).get("Название"),
                **documents.notice_fields(doc), "events": events, "attachments": files}
    if not selected or not selected[0]["has_file"]:
        raise SabyError("Запрошенное вложение недоступно в этой карточке.")
    meta, url = selected
    if meta["encryption"] == "unknown":
        raise SabyError("Saby не подтвердил состояние шифрования файла. Проверьте оригинал в кабинете.")
    encrypted = meta["encryption"] == "encrypted"
    if encrypted != args.get("decrypt", False):
        raise SabyError("Для зашифрованного файла явно укажите decrypt=true. Для открытого файла этот параметр не нужен.")
    thumb = certificate_id() if encrypted else None
    async with download(client, url, require_zip=False) as stream:
        data = stream.read()
    if encrypted:
        data = await asyncio.to_thread(decrypt_cms, data, thumb)
    if not data:
        raise SabyError("Saby вернул пустое вложение.")
    name = meta["name"]
    if data.startswith(b"PK") and is_zipfile(BytesIO(data)) and not name.lower().endswith(".zip"):
        name += ".zip"  # Saby also serves multi-page originals as a ZIP.
    if name.lower().endswith(".pdf") and b"%PDF-" not in data[:1024]:
        raise SabyError("Содержимое полученного вложения не соответствует формату PDF.")
    mime = {".pdf": "application/pdf", ".xml": "application/xml", ".doc": "application/msword",
            ".zip": "application/zip"}.get(PurePosixPath(name).suffix.lower(), "application/octet-stream")
    uri = f"saby://regulator/{uid}/{meta['attachment_id']}/{sha256(data).hexdigest()}/{quote(name, safe='')}"
    return file_result(uri, name, mime, data)
