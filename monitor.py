"""Local single-user notification feed and optional Telegram delivery worker."""
import argparse
import asyncio
from contextlib import closing
from datetime import date, datetime, timedelta
from hashlib import sha256
import ipaddress
import json
import os
import re
import sqlite3
import sys
import time
from urllib.parse import urlsplit

import httpx

from account_views import MOSCOW, profile_root, report_calendar
from client import SabyClient, SabyError
from documents import list_incoming, reporting_events


def profile():
    inn = os.getenv("SABY_NOTIFY_INN", "")
    org = os.getenv("SABY_NOTIFY_ORGANIZATION", "").strip()
    app = os.getenv("SABY_APP_CLIENT_ID", "")
    if not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn) or not org or not app:
        raise SabyError("Для уведомлений задайте SABY_NOTIFY_INN, точное SABY_NOTIFY_ORGANIZATION и SABY_APP_CLIENT_ID.")
    scope = sha256(json.dumps([inn, org, app]).encode()).hexdigest()
    return inn, org, scope


def database(scope):
    root = profile_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(root / f"notifications-{scope}.sqlite3", timeout=8)
    db.execute("""CREATE TABLE IF NOT EXISTS feed (
        id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
        text TEXT NOT NULL, created TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
        sent INTEGER NOT NULL DEFAULT 0, lease_until INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return db


def setting(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def add_event(db, key, kind, text, now):
    db.execute("""INSERT INTO feed(event_key,kind,text,created) VALUES(?,?,?,?)
        ON CONFLICT(event_key) DO UPDATE SET active=1,text=excluded.text""",
               (key, kind, text, now.isoformat(timespec="seconds")))


async def collect_incoming(db, client, inn, org, now):
    today = now.date()
    previous = setting(db, "inbox_date")
    start = date.fromisoformat(previous) - timedelta(days=1) if previous else today - timedelta(days=6)
    while start <= today:
        end = min(today, start + timedelta(days=6))
        page = 0
        seen_pages = set()
        while True:
            data = await list_incoming(client, {"inn": inn, "date_from": start.isoformat(), "date_to": end.isoformat(),
                                               "page": page, "page_size": 100})
            signature = tuple(item["document_id"] for item in data["items"])
            if signature in seen_pages:
                raise SabyError("Страница реестра повторилась. Чтение продолжится со следующей проверкой.")
            seen_pages.add(signature)
            with db:
                for item in data["items"]:
                    if item["organization"].get("ИНН") != inn:
                        raise SabyError("Реестр вернул документ вне выбранной организации или без ИНН.")
                    title = item["title"] or item["type"] or "Документ"
                    text = f"{org} · Входящий документ ЭДО\n{title}\nПолучен: {item['received_at'] or 'время не указано'}"
                    add_event(db, "doc:" + item["document_id"], "incoming", text, now)
            if not data["has_more"]:
                break
            page += 1
        with db:
            db.execute("""INSERT INTO settings VALUES('inbox_date',?)
                ON CONFLICT(key) DO UPDATE SET value=max(value,excluded.value)""", (end.isoformat(),))
        start = end + timedelta(days=1)


async def collect_regulators(db, client, inn, org, now):
    today = now.date()
    last = setting(db, "regulator_date_v2")
    start = date.fromisoformat(last) - timedelta(days=1) if last else today - timedelta(days=6)
    if not last and (previous := setting(db, "regulator_date")):
        start = min(start, date.fromisoformat(previous) - timedelta(days=1))
    while start <= today:
        end = min(start + timedelta(days=6), today)
        args = {"inn": inn, "date_from": start.isoformat(), "date_to": end.isoformat(), "page_size": 50}
        seen = set()
        while True:
            page = await reporting_events(client, args, notices_only=True)
            with db:
                for item in page["items"]:
                    if item["organization"].get("ИНН") != inn:
                        raise SabyError("Не подтверждена организация документа госоргана.")
                    kind = "Требование ФНС" if item["notice_kind"] == "fns_demand" else "Письмо госоргана"
                    sender = item["sender"].get("Название") or item["sender"].get("НазваниеПолное") or "не указан"
                    due = item["response_due"] or "уточните в документе"
                    text = (f"{org} · {kind}\n{item['title'] or kind}\nОтправитель: {sender}\n"
                            f"Событие: {item['event_at']} · {item['status'] or 'статус не указан'}\nСрок ответа: {due}\nДокумент: {item['document_id']}")
                    add_event(db, "regulator:" + item["document_id"], "regulator", text, now)
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
            signature = json.dumps(cursor, sort_keys=True)
            if not cursor or signature in seen:
                raise SabyError("Saby повторил страницу документов госорганов.")
            seen.add(signature)
            args["cursor"] = cursor
        with db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('regulator_date_v2',?)", (end.isoformat(),))
        start = end + timedelta(days=1)


async def collect_reports(db, org, now):
    calendar = await report_calendar(org, now.date())
    with db:
        db.execute("UPDATE feed SET active=0 WHERE kind='report'")
        for row in calendar["reports"]:
            phase = row["phase"]
            if phase in ("open", "overdue"):
                label = "Можно сдавать" if phase == "open" else "Срок прошел, проверьте статус"
                extra = (f"Начало сдачи: {row['opens_on']}. {row['opening_basis']}"
                         if row["opens_on"] else "Дата начала сдачи не подтверждена")
                category = "filing"
            elif phase == "opening_unknown" and date.fromisoformat(row["due"]) <= now.date() + timedelta(days=31):
                label, extra = "Предстоит сдача", "Уточните дату начала сдачи для этой формы"
                category = "unknown"
            else:
                continue
            key = json.dumps([org, row["title"], row["due"], row.get("column_id"), category], ensure_ascii=False)
            add_event(db, key, "report", f"{org} · {label}\n{row['title']}\n{extra}\nСрок: {row['due']}", now)


def notification_feed(after=0, limit=50):
    _, _, scope = profile()
    with closing(database(scope)) as db:
        rows = db.execute("""SELECT id,kind,text,created FROM feed
            WHERE id>? AND active=1 ORDER BY id LIMIT ?""", (after, limit + 1)).fetchall()
        items = [dict(zip(("id", "kind", "text", "detected_at"), row)) for row in rows[:limit]]
        return {"items": items, "next_cursor": items[-1]["id"] if items else after, "has_more": len(rows) > limit,
                "last_checks": dict(db.execute("SELECT key,value FROM settings WHERE key LIKE 'check_%'"))}


def telegram_config():
    base = os.getenv("SABY_TG_API_BASE", "").rstrip("/")
    url = urlsplit(base)
    local = url.hostname == "localhost"
    try:
        local |= ipaddress.ip_address(url.hostname or "").is_private
    except ValueError:
        pass
    token = os.getenv("SABY_TG_BOT_TOKEN", "")
    chat = os.getenv("SABY_TG_CHAT_ID", "")
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or not (url.scheme == "https" or url.scheme == "http" and local)
            or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"[1-9][0-9]*", chat)):
        raise SabyError("Задайте адрес вашего Bot API, токен бота и числовой ID личного чата в SABY_TG_API_BASE, SABY_TG_BOT_TOKEN, SABY_TG_CHAT_ID.")
    return base, token, int(chat)


async def deliver(db, http, include_reports):
    base, token, chat = telegram_config()
    # Refuse to replay an existing user's queue to a newly configured recipient.
    target = sha256(f"{base}|{token.partition(':')[0]}|{chat}".encode()).hexdigest()
    with db:
        db.execute("INSERT OR IGNORE INTO settings VALUES('recipient',?)", (target,))
        if setting(db, "recipient") != target:
            raise SabyError("Получатель изменился. Для другого пользователя нужен отдельный SABY_STATE_DIR.")
    while True:
        with db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            row = db.execute("""SELECT id,text FROM feed WHERE active=1 AND sent=0 AND lease_until<=?
                AND (kind IN ('incoming','regulator') OR ?) ORDER BY id LIMIT 1""", (now, include_reports)).fetchone()
            if not row:
                return
            db.execute("UPDATE feed SET lease_until=? WHERE id=?", (now + 180, row[0]))
        try:
            response = await http.post(f"{base}/bot{token}/sendMessage",
                                       json={"chat_id": chat, "text": row[1][:4000], "link_preview_options":{"is_disabled": True}})
            result = response.json()
            receipt = result["result"]
            if (response.status_code != 200 or result.get("ok") is not True or receipt["chat"]["id"] != chat
                    or receipt["chat"]["type"] != "private" or not receipt["message_id"]):
                raise ValueError
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise SabyError("Шлюз Telegram не подтвердил доставку. Повтор после паузы, при потере ответа возможен дубль.") from None
        with db:
            db.execute("UPDATE feed SET sent=1 WHERE id=?", (row[0],))


async def tick(telegram=False):
    inn, org, scope = profile()
    now = datetime.now(MOSCOW)
    client = SabyClient()
    success = True
    try:
        with closing(database(scope)) as db:
            reports_ok = False
            for kind in ("incoming", "regulators", "reports"):
                try:
                    if kind == "incoming":
                        await collect_incoming(db, client, inn, org, now)
                    elif kind == "regulators":
                        await collect_regulators(db, client, inn, org, now)
                    else:
                        await collect_reports(db, org, now)
                        reports_ok = True
                    status = "ok"
                except (SabyError, OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                    status = str(exc) if isinstance(exc, SabyError) else "Ошибка источника или состояния"
                    success = False
                with db:
                    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",
                               ("check_" + kind, f"{now.isoformat(timespec='seconds')} {status}"))
                print(kind, status, file=sys.stderr)
            if telegram:
                async with httpx.AsyncClient(timeout=25, follow_redirects=False, trust_env=False) as http:
                    await deliver(db, http, reports_ok)
    finally:
        await client.close()
    return success


async def main():
    parser = argparse.ArgumentParser(description="Собрать уведомления Saby для MCP и личного Telegram.")
    parser.add_argument("--watch", action="store_true", help="Повторять каждые 15 минут")
    parser.add_argument("--telegram", action="store_true", help="Включить доставку в заданный личный чат через шлюз")
    args = parser.parse_args()
    profile()
    if args.telegram:
        telegram_config()
    while True:
        try:
            ok = await tick(args.telegram)
        except (SabyError, OSError, sqlite3.Error) as exc:
            print(str(exc) if isinstance(exc, SabyError) else "Ошибка локального состояния.", file=sys.stderr)
            ok = False
        if not args.watch:
            return 0 if ok else 1
        await asyncio.sleep(900)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except SabyError as exc:
        sys.exit(str(exc))
