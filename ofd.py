"""Read Saby OFD registers and fiscal shifts using the documented session API."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import os
import re
from typing import Any

import httpx
from client import SabyError

AUTH_URL = "https://api.saby.ru/oauth/service/"
BASE_URL = "https://api.saby.ru/ofd/v1/orgs/"
_limit = asyncio.Semaphore(2)


class OfdClient:
    def __init__(self, http: httpx.AsyncClient | None = None):
        self.http = http or httpx.AsyncClient(timeout=30, follow_redirects=False)
        self.own_http = http is None
        self.sid: str | None = None

    async def authenticate(self) -> None:
        login = os.getenv("SABY_OFD_LOGIN")
        password = os.getenv("SABY_OFD_PASSWORD")
        if not login or not password:
            raise SabyError("Для API ОФД нужны SABY_OFD_LOGIN и SABY_OFD_PASSWORD в защищённом окружении MCP; сервисных ключей Presto недостаточно для документированного входа ОФД.")
        try:
            async with _limit:
                response = await self.http.post(AUTH_URL, json={"app_client_id": "1025293145607151", "login": login, "password": password})
        except httpx.HTTPError:
            raise SabyError("Не удалось подключиться к серверу авторизации ОФД.") from None
        if response.status_code != 200:
            raise SabyError(f"Авторизация ОФД не выполнена (HTTP {response.status_code}).")
        try:
            sid = response.json().get("sid")
        except (ValueError, AttributeError):
            sid = None
        if not isinstance(sid, str) or not sid or any(c in sid for c in "\r\n;"):
            raise SabyError("Saby ОФД не вернул корректную сессию.")
        self.sid = sid

    async def get(self, inn: str, path: str, params: dict | None = None) -> Any:
        if not re.fullmatch(r"(?:\d{10}|\d{12})", inn):
            raise SabyError("ИНН должен содержать 10 или 12 цифр.")
        if not re.fullmatch(r"kkts(?:/\d{1,32}/shifts)?", path):
            raise SabyError("Недопустимый адрес API ОФД.")
        if self.sid is None:
            await self.authenticate()
        try:
            async with _limit:
                response = await self.http.get(BASE_URL + inn + "/" + path, params=params, headers={"Cookie": "sid=" + self.sid})
        except httpx.HTTPError:
            raise SabyError("Ошибка связи с Saby ОФД.") from None
        if not 200 <= response.status_code < 300:
            raise SabyError(f"Saby ОФД вернул HTTP {response.status_code}. Проверьте права пользователя, ИНН, кассу и лицензию ОФД.")
        try:
            return response.json()
        except ValueError:
            raise SabyError("Saby ОФД вернул ответ не в формате JSON.") from None

    async def close(self):
        if self.own_http:
            await self.http.aclose()


def validate_range(date_from: str, date_to: str) -> None:
    try:
        start = datetime.strptime(date_from, "%Y-%m-%dT%H:%M:%S")
        end = datetime.strptime(date_to, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise SabyError("Дата и местное время должны иметь формат ГГГГ-ММ-ДДTЧЧ:ММ:СС.") from None
    if end <= start or end - start > timedelta(days=7):
        raise SabyError("Конец периода должен быть позже начала; максимум API ОФД — 7 дней.")


def registers(data: Any) -> list[dict]:
    if isinstance(data, list) and all(isinstance(item, dict) for item in data):
        return data
    if isinstance(data, dict) and isinstance(data.get("kkts"), list) and all(isinstance(item, dict) for item in data["kkts"]):
        return data["kkts"]
    if isinstance(data, dict) and "regId" in data:
        return [data]
    raise SabyError("Не удалось распознать список касс в ответе ОФД.")


async def shifts(client: OfdClient, args: dict) -> dict:
    validate_range(args["dateFrom"], args["dateTo"])
    params = {"dateFrom": args["dateFrom"], "dateTo": args["dateTo"], "accounting": args.get("accounting", "byOpen"), "limit": args.get("limit", 100)}
    if "startId" in args:
        if "regId" not in args:
            raise SabyError("Для продолжения списка startId укажите конкретную кассу regId.")
        params["startId"] = args["startId"]
    if "regId" in args:
        selected = [{"regId": args["regId"]}]
    else:
        selected = registers(await client.get(args["inn"], "kkts", {"status": 2}))
    result = []
    errors = []
    for register in selected:
        reg_id = register.get("regId")
        if not isinstance(reg_id, str) or not re.fullmatch(r"\d{1,32}", reg_id):
            errors.append({"reason": "Касса без регистрационного номера строкой; ведущие нули нельзя восстановить."})
            continue
        try:
            data = await client.get(args["inn"], f"kkts/{reg_id}/shifts", params)
        except SabyError as exc:
            errors.append({"regId": reg_id, "reason": str(exc)})
            continue
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            errors.append({"regId": reg_id, "reason": "Не распознан список смен в ответе ОФД."})
            continue
        result.append({"regId": reg_id, "shifts": data, "possibly_more": len(data) >= params["limit"]})
    return {"source": "Saby ОФД, фискальные смены ККТ", "period": {"from": args["dateFrom"], "to": args["dateTo"], "accounting": params["accounting"]}, "registers": result, "errors": errors, "complete": not errors and all(not r["possibly_more"] for r in result), "note": "По каждой кассе возвращается одна страница. Для продолжения укажите regId и startId по документации Saby. Фискальные итоги могут отличаться от карточки Presto, которая также содержит нефискальные и пользовательские способы оплаты."}
