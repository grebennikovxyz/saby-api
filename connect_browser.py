import asyncio
import os

from browser_pairing import Pairing
from client import SabyClient, SabyError
from plugin_catalog import catalog


def apply(db, context, fields):
    if any(os.environ.get(name) for name in ("SABY_APP_CLIENT_ID","SABY_APP_SECRET","SABY_SECRET_KEY")):
        raise SabyError("Сервисный доступ задан в окружении процесса. Измените его в настройках установки.")
    if set(fields) != {"app_client_id","app_secret","secret_key"} or not all(fields.values()):
        raise SabyError("Нужны три реквизита сервисного приложения.")
    async def verify():
        client = SabyClient(service_credentials=fields)
        try:
            await client.get_token()
        finally:
            await client.close()
    asyncio.run(verify())
    session.save(db, fields)


session = Pairing(catalog, apply)


def begin_plugin_connection():
    if any(os.environ.get(name) for name in ("SABY_APP_CLIENT_ID","SABY_APP_SECRET","SABY_SECRET_KEY")):
        return {"status":"environment_managed","message":"Реквизиты настроены в окружении процесса. Измените их в настройках установки."}
    return session.begin()
