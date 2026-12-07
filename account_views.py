"""Read the same account and calendar grids that a signed-in Saby user sees."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sqlite3

from playwright.async_api import async_playwright, Error as BrowserError
from client import SabyError

BANK_URL = "https://bu.saby.ru/page/money-bank-accounts"
CALENDAR_URL = "https://bu.saby.ru/page/ereport-summary"
MOSCOW = timezone(timedelta(hours=3))
SCRIPT = Path(__file__).with_name("account_view.js").read_text(encoding="utf-8")


def profile_root() -> Path:
    return Path(os.environ.get("SABY_STATE_DIR", Path.home() / ".saby-mcp"))


async def browser_context(playwright, visible=False):
    folder = profile_root() / "saby-browser"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return await playwright.chromium.launch_persistent_context(
        folder, channel="msedge" if os.name == "nt" else "chromium", headless=not visible,
        accept_downloads=False, chromium_sandbox=True, viewport={"width": 1920, "height": 1080},
    )


@asynccontextmanager
async def profile_lock():
    # Edge/Chromium accepts only one process per persistent profile. The watcher
    # and MCP are distinct processes, so an asyncio.Lock alone is insufficient.
    def acquire():
        root = profile_root()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = sqlite3.connect(root / "browser-lock.sqlite3", timeout=50, check_same_thread=False)
        try:
            db.execute("BEGIN IMMEDIATE")
        except Exception:
            db.close()
            raise
        return db
    try:
        db = await asyncio.to_thread(acquire)
    except sqlite3.OperationalError:
        raise SabyError("Профиль Бухгалтерии занят или недоступен. Повторите запрос после завершения просмотра.") from None
    try:
        yield
    finally:
        db.close()


async def loaded_rows(page, kind, ready):
    # Saby virtualizes long tables. Read each rendered viewport before moving on.
    locator = page.locator(ready).first
    scroll = """(node, move) => {
        for (let el = node; el; el = el.parentElement) {
            const style = getComputedStyle(el);
            if (!/auto|scroll/.test(style.overflowY) || el.scrollHeight <= el.clientHeight + 2) continue;
            const before = el.scrollTop;
            if (move) el.scrollTop += Math.max(1, Math.floor(el.clientHeight * .8));
            return [before, el.scrollTop, el.scrollHeight, el.clientHeight];
        }
        return null;
    }"""
    items = {}
    for _ in range(250):
        for row in await page.evaluate(SCRIPT, kind):
            identity = row["row_id"] if kind == "banks" else (row["organization"], row["column_id"])
            items[identity] = row
        position = await locator.evaluate(scroll, True)
        if not position or position[0] == position[1]:
            return list(items.values())
        await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    raise SabyError("Список слишком велик для одного просмотра. Сузьте фильтр в профиле Бухгалтерии.")


async def snapshot(kind):
    url, ready = ((BANK_URL, '[data-qa="money-bank-purseTree-name"]') if kind == "banks"
                  else (CALENDAR_URL, '.EventsTable__GridBase__Head__TextBlock[title]'))
    if not (profile_root() / "saby-browser").is_dir():
        raise SabyError("Для просмотра Бухгалтерии войдите один раз через account_views.py --login в профиле этого пользователя.")
    try:
        async with profile_lock(), async_playwright() as pw:
            context = await browser_context(pw)
            try:
                page = await context.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await page.locator(ready).first.wait_for(state="attached", timeout=30000)
                if page.url.split("?")[0].rstrip("/") != url:
                    raise SabyError("Проверьте вход в Бухгалтерию и доступ к выбранному разделу.")
                await page.locator('[data-qa="row"]').first.wait_for(state="attached")
                if kind == "calendar":
                    await page.locator('[data-qa="row"] [column-key]').first.wait_for(state="attached")
                rows = await loaded_rows(page, kind, ready)
                if not rows:
                    raise SabyError("Таблица Saby не распознана или пуста. Проверьте раздел и фильтр организации.")
                return rows
            finally:
                await context.close()
    except BrowserError:
        raise SabyError("Не удалось прочитать таблицу Saby. Проверьте вход, доступ, наличие браузера и свободен ли отдельный профиль.") from None


async def bank_balances():
    accounts = await snapshot("banks")
    for account in accounts:
        account.pop("row_id", None)
        account["balance_display"] = account["balance"]
        value = "".join((account["balance"] or "").split()).replace(",", ".").replace("−", "-")
        match = re.fullmatch(r"(-?[0-9]+(?:\.[0-9]{1,2})?)(₽|RUB|USD|EUR|CNY|BYN|KZT)?", value)
        account["balance"] = str(Decimal(match[1])) if match else None
        account["currency"] = ("RUB" if match[2] == "₽" else match[2]) if match else None
    return {"source": BANK_URL, "observed_at": datetime.now(MOSCOW).isoformat(timespec="seconds"),
            "accounts": accounts, "coverage": "Строки загруженной таблицы с текущими фильтрами профиля. Валюта и дата выписки могут быть не указаны. Обмен — подпись Saby."}


MONTHS = "янв фев мар апр май июн июл авг сен окт ноя дек".split()


def standard_opening(title):
    """First day after a regular, completed reporting period for specified forms."""
    form, separator, period = title.casefold().partition(" за ")
    if not separator:
        return None
    if form == "персонифицированные сведения":
        match = re.fullmatch(r"([а-яё]+)\.?['’](\d{2})", period)
        if not match or match[1][:3] not in MONTHS:
            return None
        month, year = MONTHS.index(match[1][:3]) + 1, 2000 + int(match[2])
    elif form in ("расчет по страховым взносам", "расчёт по страховым взносам", "нд по ндс",
                  "6-ндфл", "налоговая декларация по усн"):
        quarter = re.fullmatch(r"(i|ii|iii|iv) кв\.?['’](\d{2})", period)
        if quarter and form != "налоговая декларация по усн":
            month, year = ("i", "ii", "iii", "iv").index(quarter[1]) * 3 + 3, 2000 + int(quarter[2])
        elif re.fullmatch(r"20\d{2}", period):
            month, year = 12, int(period)
        else:
            return None
    else:
        return None
    return date(year + (month == 12), month % 12 + 1, 1)


def report_windows():
    path = os.getenv("SABY_REPORT_WINDOWS")
    if not path:
        return {}
    try:
        rules = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        result = {}
        for rule in rules:
            key = (rule["organization"], rule["title"], date.fromisoformat(rule["due"]))
            start = date.fromisoformat(rule["opens_on"])
            if start > key[2] or key in result or not rule["source"].strip():
                raise ValueError
            result[key] = (start, rule["source"])
        return result
    except (OSError, TypeError, KeyError, ValueError, AttributeError):
        raise SabyError("Проверьте файл SABY_REPORT_WINDOWS: организацию, форму, даты, источник и дубли.") from None


async def report_calendar(organization=None, today=None):
    today = today or datetime.now(MOSCOW).date()
    rows = await snapshot("calendar")
    rules = report_windows()
    reports = []
    for item in rows:
        if organization and item["organization"] != organization:
            continue
        try:
            due = datetime.strptime(item["due"], "%d.%m.%y").date()
        except ValueError:
            raise SabyError("Формат срока сдачи в календаре Saby изменился.") from None
        start, basis = rules.get((item["organization"], item["title"], due), (None, None))
        if not basis:
            start = standard_opening(item["title"])
            basis = "После окончания обычного отчетного периода. Расчет по названию формы и периоду." if start else None
        status = item["status"]
        if not item["has_event"]:
            phase = "assignment_unconfirmed"
        elif status and status.casefold() in ("отчет сдан", "отчёт сдан", "принято", "принят"):
            phase = "filed"
        elif status not in ("Не создано", "Не создан", "Черновик", "Подготовлен"):
            phase = "check_status"
        elif due < today:
            phase = "overdue"
        elif start is None:
            phase = "opening_unknown"
        elif start <= today:
            phase = "open"
        else:
            phase = "upcoming"
        reports.append({**item, "due": due.isoformat(), "opens_on": start.isoformat() if start else None,
                        "opening_basis": basis, "phase": phase})
    if organization and not reports:
        raise SabyError("Организация не найдена среди загруженных строк календаря. Проверьте название и фильтры.")
    return {"source": CALENDAR_URL, "as_of": today.isoformat(), "reports": reports,
            "coverage": "Загруженные строки и периоды таблицы Сдано | не сдано. Пустая ячейка не подтверждает обязанность."}


async def login():
    async with profile_lock(), async_playwright() as pw:
        context = await browser_context(pw, visible=True)
        try:
            page = await context.new_page()
            await page.goto(CALENDAR_URL, wait_until="domcontentloaded")
            await asyncio.to_thread(input, "Войдите в Saby, выберите организацию и после открытия календаря нажмите Enter здесь. ")
            await page.locator(".EventsTable__GridBase__Head__TextBlock[title]").first.wait_for(timeout=10000)
        finally:
            await context.close()


if __name__ == "__main__":
    args = argparse.ArgumentParser(description="Отдельный браузерный профиль Бухгалтерии Saby")
    args.add_argument("--login", action="store_true", required=True)
    args.parse_args()
    try:
        asyncio.run(login())
    except (BrowserError, SabyError):
        args.exit(1, "Вход не подтверждён. Проверьте доступ к календарю в отдельном окне и повторите запуск.\n")
