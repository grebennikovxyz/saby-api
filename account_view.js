// Read the rendered Saby tables. The backend never receives browser credentials.
(kind) => {
    const rows = Array.from(document.querySelectorAll('[data-qa="row"]'));
    if (kind === "banks") {
        return rows.flatMap(row => {
            const name = row.querySelector('[data-qa="money-bank-purseTree-name"]');
            if (!name) return [];
            return [{
                row_id: row.getAttribute("item-key") || name.title || name.innerText,
                account: (name.title || name.innerText).replace(/\s+/g, " ").replace(/\d{8,}/g, n => "••" + n.slice(-4)),
                balance: row.querySelector(".controls-DecoratorMoney")?.innerText ?? null,
                exchange: row.querySelector('[data-qa="bank-AccountsTree-integrationCol"]')?.innerText.trim() || null
            }];
        });
    }
    const headers = new Map();
    for (const head of document.querySelectorAll(".EventsTable__GridBase__Head__Column")) {
        const key = head.closest("[column-key]")?.getAttribute("column-key");
        const name = head.querySelector(".EventsTable__GridBase__Head__TextBlock[title]")?.title;
        const due = head.querySelector(".EventsTable__GridBase__Head__ColumnBottomBlock[title]")?.title;
        if (key && name && due) headers.set(key, {title: name, due});
    }
    const result = [];
    for (const row of rows) {
        const org = row.firstElementChild?.innerText.trim();
        if (!org) continue;
        for (const cell of row.querySelectorAll("[column-key]")) {
            const header = headers.get(cell.getAttribute("column-key"));
            if (!header) continue;
            const event = cell.querySelector('[data-name="EventsTable__GridBase__EventCell"]');
            const labels = event ? Array.from(event.querySelectorAll("[title]"), el => el.title).filter(Boolean) : [];
            result.push({...header, column_id: cell.getAttribute("column-key"),
                organization: org, status: labels.join(" / ") || null, has_event: Boolean(event)});
        }
    }
    return result;
}
