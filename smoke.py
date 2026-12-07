"""Check MCP stdio. Optional live checks use only the caller's environment."""
import argparse
import asyncio
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent


async def main(live):
    env = {**os.environ, "SABY_ENABLE_WRITES": "0"}
    params = StdioServerParameters(command=sys.executable, args=["-B", str(ROOT / "server.py")], cwd=ROOT, env=env)
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        listing = await session.list_tools()
        names = {tool.name for tool in listing.tools}
        expected = {"list_points", "list_menu", "create_booking", "list_organizations", "list_incoming_documents",
                    "list_reporting_events", "list_warehouses", "get_warehouse", "get_crm_lead_status",
                    "list_employees", "list_departments", "list_catalog", "list_service_staff", "get_service_availability",
                    "prepare_monthly_backup", "confirm_monthly_backup", "get_backup_status", "disable_monthly_backup",
                    "get_regulator_notice", "get_regulator_file", "list_regulator_notices", "get_bank_statement", "reconcile_bank_payments", "get_edo_file", "list_stock_documents",
                    "get_stock_balances", "get_staff_leave", "find_crm_leads", "list_sent_documents", "list_counterparty_responses", "get_report_calendar", "get_bank_balances", "get_notifications"}
        if not expected.issubset(names):
            raise SystemExit("В списке MCP отсутствуют ожидаемые инструменты.")
        print(f"MCP stdio: {len(names)} инструментов")
        if not live:
            return

        async def read(name, args):
            result = await session.call_tool(name, args)
            if result.is_error:
                raise SystemExit(f"{name}: {result.content[0].text}")
            data = json.loads(result.content[0].text)
            print(f"{name}: OK")
            return data

        await read("setup_saby", {})
        await read("list_organizations", {"page_size": 1})
        today = date.today()
        period = {"date_from": (today - timedelta(days=6)).isoformat(), "date_to": today.isoformat(), "page_size": 1}
        for name in ("list_incoming_documents", "list_sent_documents", "list_counterparty_responses"):
            await read(name, period)
        if env.get("SABY_POINT_ID") and env.get("SABY_PRICE_LIST_ID"):
            point, price = int(env["SABY_POINT_ID"]), int(env["SABY_PRICE_LIST_ID"])
            await read("setup_saby", {"section": "retail"})
            await read("list_points", {"pointId": point, "pageSize": 1})
            await read("list_price_lists", {"pointId": point, "actualDate": today.strftime("%d.%m.%Y 12:00:00"), "pageSize": 1})
            await read("list_menu", {"pointId": point, "priceListId": price, "pageSize": 1})
            await read("list_stop_list", {"pointId": point, "pageSize": 1})
            await read("list_sales", {"pointId": point, "fromDateTime": f"{today} 00:00:00", "toDateTime": f"{today} 23:59:59", "pageSize": 1})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Read from Saby with the service credentials in the environment.")
    asyncio.run(main(parser.parse_args().live))
