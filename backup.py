"""Opt-in monthly Saby exports for one local MCP user."""

import argparse
import asyncio
import json
import os
import secrets
import socket
import sqlite3
import sys
from contextlib import closing, contextmanager, suppress
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from account_views import MOSCOW, profile_root
from backup_sources import SERVICES, collect
from business_reports import TABLES, path_for
from client import SabyClient, SabyError


def scope():
    app = os.getenv("SABY_APP_CLIENT_ID", "")
    if not app:
        raise SabyError(
            "Для настройки копий укажите приложение Saby в окружении профиля."
        )
    identity = [app, str(profile_root().resolve()), socket.gethostname()]
    return sha256(json.dumps(identity).encode()).hexdigest()[:24]


def db_path():
    return profile_root().resolve() / f"backup-{scope()}.sqlite3"


@contextmanager
def state():
    path = db_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        db.execute("""CREATE TABLE IF NOT EXISTS runs (
            generation TEXT, due TEXT, checked TEXT, status TEXT, path TEXT, detail TEXT,
            PRIMARY KEY(generation,due))""")
        yield db


def load(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def save(db, key, value):
    db.execute(
        "INSERT OR REPLACE INTO settings VALUES(?,?)",
        (key, json.dumps(value, ensure_ascii=False)),
    )


def now():
    return datetime.now(MOSCOW)


def next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def first_due(today):
    return today if today.day == 1 else next_month(today)


def source_root():
    raw = os.getenv("SABY_BACKUP_EXPORT_DIR")
    if not raw or not Path(raw).is_absolute() or not Path(raw).is_dir():
        raise SabyError(
            "Для готовых выгрузок укажите существующую папку SABY_BACKUP_EXPORT_DIR на хосте."
        )
    return Path(raw).resolve()


def destination(raw):
    if raw is None:
        return (Path.home() / "Saby-Backups" / scope()).resolve()
    if "://" in raw or not Path(raw).is_absolute():
        raise SabyError("Укажите абсолютный путь к папке, доступной процессу агента.")
    base = Path(raw).resolve()
    if not base.is_dir():
        raise SabyError("Подключите хранилище к хосту и укажите существующую папку.")
    return base / ("Saby-Backups-" + scope())


def status():
    configured = bool(os.getenv("SABY_APP_CLIENT_ID"))
    result = {
        "enabled": False,
        "default_folder": str(destination(None)) if configured else None,
        "services": SERVICES,
        "schedule": "Первое число, 03:00 Москва; пропущенный запуск при следующей работе агента.",
        "scope": "Все организации приложения. Для банков и календаря — данные видимого браузерного профиля.",
    }
    if configured and db_path().is_file():
        with state() as db:
            config = load(db, "active")
            if config:
                result.update(
                    enabled=True,
                    plan=config["plan"],
                    next_period_due=config["due"],
                    next_scheduled=max(config["not_before"], config["due"]),
                    host_worker="Архивирование работает при активном MCP или настроенном запуске backup.py на хосте.",
                )
                result["worker_last_seen"] = {
                    name: load(db, "seen_" + name) for name in ("host", "agent")
                }
                last = db.execute(
                    "SELECT due,checked,status,path,detail FROM runs WHERE generation=? ORDER BY checked DESC LIMIT 1",
                    (config["generation"],),
                ).fetchone()
                if last:
                    result["last"] = {
                        **dict(last),
                        "detail": json.loads(last["detail"]),
                    }
    return result


def prepare(args):
    services = sorted(set(args["services"]))
    if not services or any(s not in SERVICES for s in services):
        raise SabyError("Выберите используемые разделы Saby из списка.")
    lead_ids = sorted(set(args.get("lead_ids", [])))
    if (lead_ids and "crm" not in services) or (
        "crm" in services and not lead_ids and not os.getenv("SABY_CRM_EXPORT")
    ):
        raise SabyError(
            "Для CRM задайте UUID сделок или подключите файл SABY_CRM_EXPORT. UUID допустимы только при выборе CRM."
        )
    folder = destination(args.get("storage_folder"))
    plan = {
        "folder": str(folder),
        "storage": "provided" if args.get("storage_folder") else "host",
        "services": services,
        "lead_ids": lead_ids,
    }
    report_files = {}
    for kind, table in (("warehouses", "stock"), ("hr", "leave"), ("crm", "crm")):
        if kind in services and os.getenv(TABLES[table][0]):
            report_files[kind] = str(path_for(table).resolve())
    plan["report_files"] = report_files
    if "banks" in services and os.getenv("SABY_STATEMENTS_DIR"):
        statements = Path(os.environ["SABY_STATEMENTS_DIR"])
        if not statements.is_absolute() or not statements.is_dir():
            raise SabyError("Проверьте папку банковских выписок в SABY_STATEMENTS_DIR.")
        plan["statements_folder"] = str(statements.resolve())
    if "exports" in services:
        root = source_root()
        if folder.is_relative_to(root) or root.is_relative_to(folder):
            raise SabyError(
                "Каталог исходных выгрузок и место хранения должны быть раздельными."
            )
        plan["export_root"] = str(root)
    if args.get("history_from"):
        history = date.fromisoformat(args["history_from"])
        if history >= first_due(now().date()):
            raise SabyError("Начало истории должно предшествовать первому запуску.")
        plan["history_from"] = history.isoformat()
    token = secrets.token_urlsafe(24)
    instant = now()
    due = first_due(instant.date()).isoformat()
    with state() as db, db:
        save(
            db,
            "pending",
            {
                "token": token,
                "expires": instant.timestamp() + 1800,
                "plan": plan,
                "first_due": due,
            },
        )
    return {
        "requires_confirmation": True,
        "confirmation_id": token,
        "plan": plan,
        "coverage": {s: SERVICES[s] for s in services},
        "first_due": due,
        "schedule": "1-го числа в 03:00 по Москве. Архив предыдущего месяца и снимки справочников на момент чтения.",
        "scope": "Все доступные организации приложения и видимые данные выбранных разделов. ZIP без пароля.",
        "prompt": "Покажите пользователю путь, разделы и расписание. Включите копирование только после его согласия.",
    }


MARKER = ".saby-backup-target"


def authorize_folder(plan):
    folder = Path(plan["folder"])
    if folder.resolve() != folder:
        raise SabyError("Путь назначения изменился после выбора папки.")
    if plan["storage"] == "host":
        folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = folder / MARKER
    if folder.is_dir():
        if marker.is_symlink() or not marker.is_file():
            raise SabyError(
                "Папка уже существует без метки этого профиля. Выберите другую родительскую папку."
            )
        saved = json.loads(marker.read_text(encoding="utf-8"))
        if saved.get("scope") != scope() or not saved.get("id"):
            raise SabyError("Папка принадлежит другому профилю.")
        return saved["id"]
    folder.mkdir(mode=0o700)
    ident = uuid4().hex
    with marker.open("x", encoding="utf-8") as f:
        json.dump({"scope": scope(), "id": ident}, f)
    return ident


def confirm(token):
    with state() as db, db:
        db.execute("BEGIN IMMEDIATE")
        pending = load(db, "pending")
        if (
            not pending
            or not secrets.compare_digest(pending["token"], token)
            or pending["expires"] < now().timestamp()
        ):
            raise SabyError(
                "Запрос подтверждения истёк или заменён. Снова покажите пользователю параметры."
            )
        plan = pending["plan"]
        marker = authorize_folder(plan)
        old = load(db, "active")
        if not old or old["plan"] != plan or old["marker"] != marker:
            first = date.fromisoformat(pending["first_due"])
            due = (
                min(first, next_month(date.fromisoformat(plan["history_from"])))
                if plan.get("history_from")
                else first
            )
            save(
                db,
                "active",
                {
                    "generation": uuid4().hex,
                    "plan": plan,
                    "marker": marker,
                    "not_before": pending["first_due"],
                    "due": due.isoformat(),
                },
            )
        db.execute("DELETE FROM settings WHERE key='pending'")
    return status()


def disable():
    if db_path().is_file():
        with state() as db, db:
            db.execute("DELETE FROM settings WHERE key IN ('active','pending')")
    return {
        "enabled": False,
        "message": "Расписание выключено. Ранее созданные архивы доступны в выбранной папке.",
    }


def check_target(cfg):
    folder = Path(cfg["plan"]["folder"])
    marker = folder / MARKER
    if folder.resolve() != folder or marker.is_symlink() or not marker.is_file():
        raise SabyError("Подтверждённое хранилище недоступно.")
    expected = {"scope": scope(), "id": cfg["marker"]}
    if json.loads(marker.read_text(encoding="utf-8")) != expected:
        raise SabyError("Метка хранилища изменилась. Проверьте подключение.")


def select_due(db, cfg, instant):
    if instant < datetime.combine(
        date.fromisoformat(cfg["not_before"]), time(3), MOSCOW
    ):
        return None
    due = date.fromisoformat(cfg["due"])
    if datetime.combine(due, time(3), MOSCOW) <= instant:
        return due
    retry = db.execute(
        """SELECT due FROM runs WHERE generation=? AND status!='complete' AND checked<?
                          ORDER BY checked LIMIT 1""",
        (cfg["generation"], (instant - timedelta(days=1)).isoformat()),
    ).fetchone()
    return date.fromisoformat(retry[0]) if retry else None


def record(db, cfg, due, instant, outcome, path, detail):
    db.execute(
        "INSERT OR REPLACE INTO runs VALUES(?,?,?,?,?,?)",
        (
            cfg["generation"],
            due.isoformat(),
            instant.isoformat(),
            outcome,
            str(path) if path else None,
            json.dumps(detail, ensure_ascii=False),
        ),
    )
    if cfg["due"] == due.isoformat():
        cfg["due"] = next_month(due).isoformat()
        save(db, "active", cfg)


async def execute(cfg, due, instant):
    folder = Path(cfg["plan"]["folder"])
    end = due - timedelta(days=1)
    start = end.replace(day=1)
    if cfg["plan"].get("history_from"):
        start = max(start, date.fromisoformat(cfg["plan"]["history_from"]))
    detail = {}
    tmp = None
    final = None
    try:
        check_target(cfg)
        completed = folder / f"saby-{start:%Y-%m}-{cfg['generation']}-complete.zip"
        # Recover a completed publication if the process stopped before the local journal committed.
        if completed.is_file():
            with ZipFile(completed) as previous:
                manifest = json.loads(previous.read("manifest.json"))
                if (
                    manifest.get("generation") != cfg["generation"]
                    or manifest.get("period_end") != end.isoformat()
                    or manifest.get("status") != "complete"
                    or previous.testzip() is not None
                ):
                    raise SabyError(
                        "Существующий архив не прошёл проверку. Он сохранён для разбора."
                    )
            with state() as db, db:
                db.execute("BEGIN IMMEDIATE")
                current = load(db, "active")
                if not current or current["generation"] != cfg["generation"]:
                    return {"status": "cancelled"}
                record(
                    db,
                    current,
                    due,
                    instant,
                    "complete",
                    completed,
                    manifest["sections"],
                )
            return {"status": "complete", "path": str(completed)}
        with NamedTemporaryFile(
            dir=folder, prefix=".building-", suffix=".tmp", delete=False
        ) as f:
            tmp = Path(f.name)
        client = SabyClient()
        try:
            with ZipFile(tmp, "w", ZIP_DEFLATED, allowZip64=True) as archive:
                for section in cfg["plan"]["services"]:
                    with state() as db:
                        if (load(db, "active") or {}).get("generation") != cfg[
                            "generation"
                        ]:
                            return {"status": "cancelled"}
                    first_member = len(archive.infolist())
                    try:
                        await collect(
                            section, cfg["plan"], client, start, end, instant, archive
                        )
                        detail[section] = {"status": "ok"}
                    except Exception as exc:  # noqa: BLE001 - isolate each service and record a partial archive
                        # Provider bodies and signed URLs must never enter logs or the manifest.
                        detail[section] = {
                            "status": "incomplete",
                            "reason": str(exc)
                            if isinstance(exc, SabyError)
                            else "Ошибка чтения или формата данных.",
                        }
                    members = archive.infolist()[first_member:]
                    detail[section]["files"] = len(members)
                    detail[section]["bytes"] = sum(m.file_size for m in members)
                outcome = (
                    "complete"
                    if all(v["status"] == "ok" for v in detail.values())
                    else "partial"
                )
                archive.writestr(
                    "manifest.json",
                    json.dumps(
                        {
                            "format": 1,
                            "generation": cfg["generation"],
                            "period_start": start.isoformat(),
                            "period_end": end.isoformat(),
                            "observed_at": instant.isoformat(),
                            "status": outcome,
                            "sections": detail,
                            "coverage": {s: SERVICES[s] for s in detail},
                        },
                        ensure_ascii=False,
                        indent=2,
                    ).encode(),
                )
        finally:
            await client.close()
        with ZipFile(tmp) as z:
            if z.testzip() is not None:
                raise SabyError("Проверка целостности ZIP не прошла.")
        check_target(cfg)
        final = (
            completed
            if outcome == "complete"
            else folder / f"saby-{start:%Y-%m}-partial-{uuid4().hex}.zip"
        )
    except (OSError, ValueError, SabyError, sqlite3.Error, BadZipFile) as exc:
        outcome = "failed"
        detail["storage"] = {
            "status": "failed",
            "reason": str(exc)
            if isinstance(exc, SabyError)
            else "Ошибка хранилища или проверки ZIP.",
        }
    finally:
        if final is None and tmp:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
    try:
        with state() as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = load(db, "active")
            if not current or current["generation"] != cfg["generation"]:
                return {"status": "cancelled"}
            if final:
                try:
                    tmp.replace(final)
                except OSError:
                    outcome, final = "failed", None
                    detail["storage"] = {
                        "status": "failed",
                        "reason": "Публикация ZIP в выбранной папке не удалась.",
                    }
            record(db, current, due, instant, outcome, final, detail)
        return {
            "status": outcome,
            "path": str(final) if final else None,
            "sections": detail,
        }
    finally:
        if tmp:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)


async def run_due():
    if not os.getenv("SABY_APP_CLIENT_ID") or not db_path().is_file():
        return {"status": "disabled"}
    with state() as db:
        active = load(db, "active")
        if not active or select_due(db, active, now()) is None:
            return {"status": "idle" if active else "disabled"}
    # Automatic OS release after process death. Status and consent use a different SQLite file.
    with closing(
        sqlite3.connect(db_path().with_suffix(".lock.sqlite3"), timeout=0)
    ) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return {"status": "busy"}
        with state() as db:
            cfg = load(db, "active")
            instant = now()
            due = select_due(db, cfg, instant) if cfg else None
        return await execute(cfg, due, instant) if due else {"status": "idle"}


async def run_worker(watch, source="host"):
    while True:
        try:
            if os.getenv("SABY_APP_CLIENT_ID") and db_path().is_file():
                with state() as db, db:
                    if load(db, "active"):
                        save(db, "seen_" + source, now().isoformat(timespec="seconds"))
            result = await run_due()
        except (OSError, ValueError, sqlite3.Error, SabyError):
            result = {"status": "failed"}
        if not watch:
            print(json.dumps(result, ensure_ascii=False))
            return 1 if result["status"] in ("partial", "failed") else 0
        await asyncio.sleep(60)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Проверить срок ежемесячного копирования Saby."
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Оставаться на хосте и проверять срок раз в минуту",
    )
    sys.exit(asyncio.run(run_worker(parser.parse_args().watch)))
