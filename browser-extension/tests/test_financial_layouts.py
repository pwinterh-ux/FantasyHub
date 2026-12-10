from pathlib import Path
import json

root = Path(__file__).resolve().parents[1]


def compact(i, d, m, c, a):
    def tr(k, v):
        return f'<tr class="mds-activity-table__row mds-activity-table__row--compact" data-index="{i}" data-values="NOT CAPTURED"><td>{k}</td><td>{v}</td></tr>'

    cat = (
        f'<button name="transactionCategory"><span>{c}</span></button><div style="display:none" role="listbox">WRONG CATEGORY</div>'
        if c != "—"
        else '<span aria-hidden="true">—</span>'
    )
    return (
        "<table><tbody>"
        + tr("Date", d)
        + tr(
            "Description",
            f'<div class="mds-activity-table__row-value--text"><span class="accessible-text" style="position:absolute;clip:rect(0,0,0,0)">WRONG</span><div class="mds-pl-3"><div aria-hidden="true">{m}</div></div></div>',
        )
        + tr("Category", cat)
        + tr("Amount", a)
        + "</tbody></table>"
    )


header = '<mds-navigation-bar id="summary-navigation-bar"></mds-navigation-bar>'
from conftest import module_url as module


def test_financial_layouts_and_statement_coverage(rendered_page):
    page = rendered_page
    page.route("http://127.0.0.1:8765/**", lambda route: route.fulfill(body=""))
    page.goto("http://127.0.0.1:8765/financial-test")
    reader_url = module(root / "capture/financial.js")

    def setup(body, n=2, total=2):
        page.set_content(
            header
            + f'<mds-tile id="ACTIVITY_Id"><div slot="tile-content">{body}<p data-testid="transactionCountMessage">{n} of {total} transactions</p></div></mds-tile>'
        )
        page.evaluate(
            """()=>{document.querySelector('mds-navigation-bar').attachShadow({mode:'open'}).innerHTML='<span id="mds-navigation-bar-exp-heading" class="navigation-bar__page-name">Sapphire Preferred (...1234)</span>';document.querySelector('mds-tile').attachShadow({mode:'open'}).innerHTML='<slot name="tile-content"></slot>';}"""
        )

    def run():
        return page.evaluate(
            """async u=>{const {readFinancialActivity}=await import(u);return readFinancialActivity(location.href)}""",
            reader_url,
        )

    rows = compact(
        119, "May 20, 2026", "Dunkin'", "Food &amp; drink", "$5.21"
    ) + compact(11, "Nov 22, 2026", "AUTOMATIC PAYMENT - THANK", "—", "−$512.43")
    setup(rows)
    r = run()
    assert r and not r.get("issue"), r
    f = r["financial"]
    assert f["last_four"] == "1234"
    assert (
        f["records"][0]["description"] == "Dunkin'"
        and f["records"][0]["issuer_category"] == "Food & drink"
        and f["records"][0]["original_amount"] == "-5.21"
    )
    assert (
        f["records"][1]["kind"] == "payment"
        and f["records"][1]["original_amount"] == "512.43"
        and f["records"][1]["issuer_category"] is None
    )
    assert f["completeness"] == "complete_displayed_selection"
    assert "WRONG" not in json.dumps(r)
    print(
        "PASS compact actual structure, shadow header, slotted activity, signs, displayed category"
    )
    setup(rows, 2, 176)
    assert run()["financial"]["completeness"] == "more_records_available"
    setup(rows, 3, 176)
    assert run()["issue"]
    print("PASS partial and count mismatch protection")
    wide = '<table><thead><tr><th>Date</th><th>Description</th><th>Category</th><th>Amount</th><th>Action</th></tr></thead><tbody><tr class="mds-activity-table__row"><td>Nov 22, 2026</td><td>McDonald\'s</td><td><button name="transactionCategory">Food &amp; drink</button></td><td>$12.11</td><td>›</td></tr><tr class="mds-activity-table__row"><td></td><td>Wendy\'s</td><td><button name="transactionCategory">Food &amp; drink</button></td><td>$15.28</td><td>›</td></tr></tbody></table>'
    setup(wide)
    r = run()
    assert r and not r.get("issue"), r
    assert r["financial"]["records"][1]["transaction_date"] == "2026-11-22"
    print("PASS synthetic wide table and same-day date carryforward")

    # Real desktop structure: header is not in the transaction table, grouped
    # dates have a clipped duplicate, and category is in a selected button.
    def actual(i, d, m, c, a):
        category = (
            f'<button name="transactionCategory">{c}</button>'
            if c
            else '<span aria-hidden="true">—</span>'
        )
        return f'<tr id="ACTIVITY-dataTableId-row-{i}" class="mds-activity-table__row mds-activity-table__row--relaxed" data-index="{i}"><th class="mds-activity-table__row-header"><div class="mds-activity-table__row-value--text">{d}</div></th><td lang="en"><div class="mds-activity-table__row-value--text"><span class="accessible-text">WRONG</span><div class="mds-pl-3"><div aria-hidden="true">{m}</div></div></div></td><td class="mds-activity-table__row-value--select">{category}</td><td class="mds-activity-table__row-value--right"><div class="mds-activity-table__row-value--text">{a}</div></td><td>›</td></tr>'

    wide = (
        "<table><tbody>"
        + actual(1, "Nov 22, 2026", "Sample Dining", "Food &amp; drink", "$12.11")
        + actual(
            2,
            '<span class="accessible-text">11/22/2026</span>',
            "Sample Store",
            "Shopping",
            "$15.28",
        )
        + actual(
            3,
            '<span class="accessible-text">11/22/2026</span>',
            "AUTOMATIC PAYMENT - THANK",
            None,
            "−$512.43",
        )
        + "</tbody></table>"
    )
    setup(wide, 3, 176)
    r = run()
    assert not r.get("issue"), r
    assert r["financial"]["records"][1]["transaction_date"] == "2026-11-22"
    assert r["financial"]["records"][2]["kind"] == "payment"
    assert r["financial"]["records"][2]["issuer_category"] is None
    assert r["diagnostics"]["rows_parsed"] == 3
    print("PASS actual desktop structure, no local thead, grouped date, payment")

    # The actual final-page footer replaces the numeric count entirely.
    def end_footer(body, extra=""):
        setup(body)
        page.evaluate(
            "extra=>{const p=document.querySelector('[data-testid=transactionCountMessage]');p.removeAttribute('data-testid');p.id='activity_messages_id';p.textContent=\"You've reached the end of your account activity.\";p.insertAdjacentHTML('beforeend',extra);}",
            extra,
        )

    end_footer(rows)
    r = run()
    assert r and not r.get("issue"), r
    assert (
        r["financial"]["record_count"] == 2
        and r["financial"]["loaded_count"] is None
        and r["financial"]["available_count"] is None
        and r["financial"]["completeness"] == "complete_displayed_selection"
    )
    print("PASS countless terminal compact footer")
    end_footer(wide)
    r = run()
    assert not r.get("issue"), r
    assert r["financial"]["record_count"] == 3
    print("PASS countless terminal desktop footer")
    end_footer(rows)
    page.evaluate(
        "()=>document.querySelector('#activity_messages_id').innerHTML=\"You've reached the end of your account activity.<button>Load more</button>\""
    )
    assert run().get("issue")
    print("PASS conflicting footer rejected")
    end_footer(rows)
    page.evaluate(
        "()=>{let p=document.querySelector('#activity_messages_id');p.textContent='Account activity';}"
    )
    assert run().get("issue")
    print("PASS missing coverage rejected")
    end_footer(rows.replace("$5.21", "not a valid amount"))
    assert run().get("issue")
    print("PASS terminal malformed row rejected")
    end_footer("")
    assert run().get("issue")
    print("PASS terminal empty list rejected")
    end_footer(
        "<table><tbody>"
        + "".join(
            actual(i, "Nov 22, 2026", "United Airlines", "Travel", "$5.60")
            for i in range(1, 18)
        )
        + "</tbody></table>"
    )
    r = run()
    assert not r.get("issue"), r
    assert len(r["financial"]["records"]) == 17
    print("PASS terminal repeated purchases preserved")
    end_footer(
        "<table><tbody>"
        + "".join(
            actual(i, "Nov 22, 2026", "Sample Store", "Shopping", "$5.21")
            for i in range(1, 177)
        )
        + "</tbody></table>"
    )
    r = run()
    assert not r.get("issue"), r
    assert len(r["financial"]["records"]) == 176
    print("PASS terminal 176-record desktop list")
    end_footer(rows)
    page.evaluate(
        "()=>document.querySelector('#activity_messages_id').setAttribute('data-testid','transactionCountMessage')"
    )
    assert not run().get("issue")
    print("PASS terminal message reuses count element")
    # Business layout: actual slotted breadcrumb and extra Card column.
    business = wide.replace(
        '<td class="mds-activity-table__row-value--select">',
        '<td><span>(...1234)</span></td><td class="mds-activity-table__row-value--select">',
    )

    def breadcrumb(name="Ink Preferred", ending="1234"):
        page.evaluate(
            """([name,ending])=>{document.querySelector('mds-navigation-bar').remove();document.body.insertAdjacentHTML('afterbegin',`<div class="breadcrumb"><div class="outer-container" data-testid="breadcrumb-outer-container"><div class="breadcrumb-outer-container__inner-container mds-px-4 mds-pt-4"><mds-breadcrumb id="breadcrumb" class="mds-breadcrumb--bcb"><span class="breadcrumb-label" slot="select-slot">Account: ${name} (...${ending}) </span></mds-breadcrumb></div></div></div>`);document.querySelector('mds-breadcrumb').attachShadow({mode:'open'}).innerHTML='<slot name="select-slot"></slot>';}""",
            [name, ending],
        )

    end_footer(business)
    breadcrumb()
    r = run()
    assert not r.get("issue"), r
    assert (
        r["financial"]["header"] == "Ink Business Preferred"
        and r["financial"]["last_four"] == "1234"
        and r["financial"]["record_count"] == 3
    )
    assert (
        r["financial"]["records"][0]["issuer_category"] == "Food & drink"
        and r["financial"]["records"][2]["kind"] == "payment"
    )
    print("PASS business breadcrumb and extra card column, full coverage")
    end_footer(rows)
    breadcrumb("Ink Unlimited")
    r = run()
    assert r["financial"]["header"] == "Ink Business Unlimited"
    print("PASS Ink Unlimited compact breadcrumb")
    end_footer(business)
    page.evaluate("document.querySelector('mds-navigation-bar').remove()")
    r = run()
    assert not r.get("issue"), r
    assert r["financial"]["last_four"] is None and r["financial"]["record_count"] == 3
    print("PASS validated rows remain available for manual assignment without header")
    end_footer(rows)
    page.evaluate(
        "document.body.insertAdjacentHTML('afterbegin','<div class=breadcrumb><mds-breadcrumb id=breadcrumb><span class=breadcrumb-label slot=select-slot>Account: Ink Preferred (...4321)</span></mds-breadcrumb></div>')"
    )
    assert "Conflicting" in run()["issue"]
    print("PASS conflicting account headers rejected")
    end_footer(rows.replace("$5.21", "invalid"))
    page.evaluate("document.querySelector('mds-navigation-bar').remove()")
    assert run().get("issue")
    print("PASS absent header cannot bypass malformed row protection")
