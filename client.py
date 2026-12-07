"""Saby service authentication and fixed-origin API client."""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx

AUTH_URL = "https://online.sbis.ru/oauth/service/"
API_URL = "https://api.sbis.ru/retail"


class SabyError(Exception):
    pass


class SabyClient:
    def __init__(self, http: httpx.AsyncClient | None = None):
        self.http = http or httpx.AsyncClient(timeout=30, follow_redirects=False)
        self.own_http = http is None
        self.token: str | None = None
        self.token_until = 0.0
        self.lock = asyncio.Lock()

    @staticmethod
    def credentials() -> dict[str, str]:
        names = ("SABY_APP_CLIENT_ID", "SABY_APP_SECRET", "SABY_SECRET_KEY")
        missing = [key for key in names if not os.environ.get(key)]
        if missing:
            raise SabyError("Не настроены переменные: " + ", ".join(missing))
        return {"app_client_id": os.environ[names[0]], "app_secret": os.environ[names[1]], "secret_key": os.environ[names[2]]}

    async def get_token(self) -> str:
        async with self.lock:
            if self.token and time.monotonic() < self.token_until:
                return self.token
            try:
                response = await self.http.post(AUTH_URL, json=self.credentials())
            except httpx.HTTPError:
                raise SabyError("Не удалось подключиться к серверу авторизации Saby.") from None
            if response.status_code != 200:
                raise SabyError(f"Авторизация Saby не выполнена (HTTP {response.status_code}).")
            try:
                token = response.json().get("token")
            except (ValueError, AttributeError):
                token = None
            if not isinstance(token, str) or not token:
                raise SabyError("Saby не вернул токен доступа.")
            self.token, self.token_until = token, time.monotonic() + 3600
            return token

    async def request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> Any:
        # Paths come only from the server's operation registry, never from the caller.
        if not path.startswith("/") or ".." in path or "?" in path or "#" in path:
            raise SabyError("Недопустимый путь API.")
        token = await self.get_token()
        try:
            response = await self.http.request(method, API_URL + path, params=params, json=body,
                                               headers={"X-SBISAccessToken": token})
            if response.status_code == 401 and method == "GET":
                async with self.lock:
                    if self.token == token:
                        self.token = None
                token = await self.get_token()
                response = await self.http.request(method, API_URL + path, params=params,
                                                   headers={"X-SBISAccessToken": token})
        except httpx.HTTPError:
            raise SabyError("Ошибка связи с Saby; результат записи может быть неизвестен." if method != "GET" else "Ошибка связи с Saby.") from None
        if not 200 <= response.status_code < 300:
            raise SabyError(f"Saby вернул HTTP {response.status_code}. Проверьте права, параметры и доступность API.")
        try:
            return response.json()
        except ValueError:
            raise SabyError("Saby вернул ответ не в формате JSON.") from None

    async def close(self) -> None:
        if self.own_http:
            await self.http.aclose()
