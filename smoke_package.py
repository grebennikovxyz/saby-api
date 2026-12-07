"""Run the extracted release using the exact command in its MCP manifest."""
import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def main():
    root = Path(sys.argv[1]).resolve()
    config = json.loads((root / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["saby-presto"]
    args = [arg.replace("${PLUGIN_ROOT}", str(root)) for arg in config["args"]]
    params = StdioServerParameters(command=config["command"], args=args, cwd=root, env=dict(os.environ))
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        listing = await session.list_tools()
        assert {"list_ofd_cash_registers", "get_cash_shifts", "list_accounting_documents", "read_accounting_document",
                "list_organizations", "list_reporting_events", "list_warehouses", "get_warehouse", "get_crm_lead_status",
                "list_employees", "list_departments", "list_catalog", "list_service_staff", "get_service_availability",
                "prepare_monthly_backup", "confirm_monthly_backup", "get_backup_status", "disable_monthly_backup",
                    "get_regulator_notice", "get_regulator_file", "list_regulator_notices", "get_bank_statement", "reconcile_bank_payments", "get_edo_file", "list_stock_documents",
                    "get_stock_balances", "get_staff_leave", "find_crm_leads", "list_sent_documents", "list_counterparty_responses", "list_incoming_documents", "get_bank_balances", "get_report_calendar", "get_notifications"}.issubset({tool.name for tool in listing.tools})
        result = await session.call_tool("get_item", {"externalId": "invalid"})
        assert result.is_error
        result = await session.call_tool("get_cash_shifts", {"inn": "1234567890", "dateFrom": "2026-12-03T00:00:00", "dateTo": "2026-12-04T00:00:00", "startId": 5})
        assert result.is_error
        print("Архив: команда манифеста запущена, MCP обмен работает, ошибочный ввод отклонён.")


if __name__ == "__main__":
    asyncio.run(main())
