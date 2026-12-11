"""Acceptance checks run inside an unpacked Manifest V3 extension."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from perkfolio.importers.chase_rewards import parse_rewards_text
from perkfolio.importers.connect import parse_capture


@pytest.mark.parametrize("name,count,spending,unit,earned,net", [
    ("ink-activity", 8, "1684.54", "points", "7102.70", "-2601.30"),
    ("united-activity", 15, "1677.84", "miles", "1946.64", "1946.64"),
])
def test_lists_and_actual_perkfolio_parser(api, name, count, spending, unit, earned, net):
    session, text = api("""async name => {
      const s = save(newSession(), await sample(name));
      return [report(s), rewardsText(s.cards[0])];
    }""", name)
    normalized = parse_capture(json.dumps(session).encode())
    assert len(normalized["cards"][0]["sets"][0]["records"]) == count
    card = session["cards"][0]
    rows = card["activity_capture"]["records"]
    assert len({r["record_id"] for r in rows}) == len(rows) == count
    assert card["activity_capture"]["completeness"] == "complete_available_history"
    v = card["validation"]
    assert v["errors"] == []
    assert v["purchase_amount_usd"] == spending
    assert v["totals"][unit]["purchase_rewards"] == earned
    assert v["totals"][unit]["net_movement"] == net
    imported = parse_rewards_text(text)
    assert len(imported) == count
    assert {r["unit"] for r in imported} == {unit}
    if unit == "miles":
        assert len({r["description"] for r in rows if r["description"].startswith("UNITED")}) == 12
    else:
        assert imported[0]["kind"] == "transfer"


def test_summary_preview_and_balances(api):
    card = api("""async () => {
      let s = save(newSession(), await sample('household-balances'));
      s = save(s, await sample('ink-summary'), [s.cards[0].card_id]);
      return report(s).cards;
    }""")
    ink, sapphire, united = card
    assert ink["account_snapshot"]["pending_rewards"] == "0"
    assert united["account_snapshot"]["pending_rewards"] == "1946"
    assert united["card_identity"]["reward_program"] == "united_mileageplus"
    e = ink["earnings_summary"]
    assert e["period_label"] == "Since Jan 2026 statement cycle" and e["period_start_date"] is None
    assert e["total_rewards"] == "232256" and len(e["categories"]) == 6
    assert [v["rewards"] for v in e["categories"]].count("0") == 2
    assert e["categories"][-1]["label"] == "Other bonus and rewards activity"
    assert ink["redemption_summary"]["total_rewards"] == "0"
    assert ink["activity_capture"]["completeness"] == "preview_only"
    assert not any("differs" in w for w in ink["validation"]["warnings"])
    assert sapphire["activity_capture"] is None


@pytest.mark.parametrize("activity,detail,components", [
    ("ink-activity", "ink-detail", 2), ("sapphire-activity", "sapphire-detail", 1),
    ("united-activity", "united-detail", 1), ("ink-activity", "internal-transfer", 0),
    ("sapphire-activity", "partner-transfer", 0),
])
def test_enrich(api, activity, detail, components):
    before, card = api("""async ([list,detail]) => {
      let s = save(newSession(), await sample(list));
      const before = s.cards[0].activity_capture.record_count, id = s.cards[0].card_id;
      const p = await sample(detail);
      s = save(save(s,p,[id]),p,[id]);
      s = save(s,await sample(list),[id]);
      return [before, report(s).cards[0]];
    }""", [activity, detail])
    rows = card["activity_capture"]["records"]
    assert before == len(rows) and card["validation"]["enriched_count"] == 1
    enriched = next(r["detail"] for r in rows if r["detail"])
    assert len(enriched["components"]) == components
    assert enriched["issuer_description"]
    if detail == "internal-transfer":
        assert enriched["issuer_status"] == "Complete"
        assert enriched["destination_last_four"] == "2345" and enriched["transfer_direction"] == "outgoing"
    if detail == "partner-transfer":
        assert enriched["partner_program"] == "united_mileageplus" and enriched["order_reference"] == "SAMPLE-PARTNER"
    if detail == "united-detail":
        assert enriched["transaction_type"] is None and enriched["total_rewards"] == "373.12"


def test_partial_recapture_and_ambiguity(api):
    result = api("""async () => {
      const html = await read('united-activity');
      const partial = html.replace(/<li[^>]*><a[^>]*><div><span>UNITED • SAMPLE L[\\s\\S]*?<\\/li>/, '')
        .replace("You've reached the end of your transaction details","See more transactions");
      const dup = html.replace('SAMPLE CAR RENTAL','SAMPLE PHOTO SHOP').replace('Dec 6','Dec 7').replaceAll('1103.12','373.12');
      let s = save(newSession(), parse(partial)); const id=s.cards[0].card_id;
      const stages = [s.cards[0].activity_capture];
      for (const content of [html,html,partial]) {
        s=save(s,parse(content),[id]); stages.push(s.cards[0].activity_capture);
      }
      s=save(s,parse(dup),[id]);
      s=save(s,await sample('united-detail'),[id]);
      return [stages.map(a=>[a.completeness,a.record_count]),s.cards[0],
        parse(html.replace("All activity","Purchases")).inputs[0].datasets.activity_capture.completeness,
        parse(html.replace("All activity","")).inputs[0].datasets.activity_capture.completeness];
    }""")
    stages, card, filtered, unknown = result
    assert stages == [["more_records_available", 14], ["complete_available_history", 15],
                      ["complete_available_history", 15], ["complete_available_history", 15]]
    assert filtered == "filtered_history" and unknown == "completeness_unknown"
    assert [a["record_count"] for a in card["previous_activity_captures"]] == [14, 15]
    assert len(card["unresolved_enrichments"]) == 1
    assert not any(r["detail"] for r in card["activity_capture"]["records"])


def test_unknown_malformed_and_private_content(api):
    result = api("""() => {
      const p=parse('<h1>All transactions</h1><ul><li class="generated-v99"><span>Odd movement</span><span>-3.125 miles</span><span hidden>secret</span><dl><dt>Membership number</dt><dd>private123</dd></dl></li></ul><script>secret</script>');
      const s=save(newSession(),p);
      return [report(s).cards[0], parse('<div>unfinished'),diagnostic(s)];
    }""")
    card, unsupported, diagnostic = result
    row = card["activity_capture"]["records"][0]
    assert row["activity_type"] == "unknown" and row["total_rewards"] == "-3.125"
    assert row["transaction_date"] is None and row["earn_rate"] is None
    assert "secret" not in json.dumps(card) and "private123" not in json.dumps(card)
    assert card["card_identity"]["last_four"] is None
    assert any("missing transaction date" in w for w in card["validation"]["warnings"])
    assert unsupported["page_type"] == "unsupported"
    assert "Odd movement" not in json.dumps(diagnostic) and "3.125" not in json.dumps(diagnostic)


def test_context_isolation_and_order(api):
    result = api("""async () => {
      let s = newSession();
      for (const key of ['united-activity','sapphire-activity','ink-activity']) s=save(s,await sample(key));
      const ids=s.cards.map(c=>c.card_id);
      s=save(s,await sample('household-balances'),ids.toReversed ? ids.toReversed() : [...ids].reverse());
      const ink=await sample('ink-activity');
      let blocked=false; try {save(s,ink,[ids[0]])} catch {blocked=true}
      s=save(s,ink);
      return [blocked,report(s),report(s,ids[0]),compatible(s.cards[2].card_identity,s.cards[3].card_identity)];
    }""")
    blocked, all_cards, one, compatible = result
    assert blocked and compatible and len(all_cards["cards"]) == 4
    assert len(one["cards"]) == 1
    assert one["cards"][0]["account_snapshot"]["pending_rewards"] == "1946"
    assert [c["activity_capture"]["record_count"] for c in all_cards["cards"]] == [15, 3, 8, 8]


def test_paste_and_missing_fields(api):
    card = api("""() => report(save(newSession(),parse('Transaction details\\nAll activity\\nPosted activity\\nMerchant\\nNov 1, 2026\\n0.25 miles\\n$1.00'))).cards[0]""")
    assert card["activity_capture"]["record_count"] == 1
    assert card["card_identity"]["product_name"] is None
    assert any("earn rate unavailable" in w for w in card["validation"]["warnings"])


def test_popup_reopen_download_and_clear(popup, tmp_path):
    page = popup
    page.get_by_text("Developer / manual inputs", exact=True).click()
    page.select_option("#sample", "household-balances")
    page.locator("#save").click()
    expect(page.locator("#count")).to_have_text("3")
    url = page.url
    fresh = page.context.new_page()
    page.close()
    try:
        fresh.goto(url)
        fresh.locator("#reviewTab").click()
        expect(fresh.locator("#count")).to_have_text("3")
        with fresh.expect_download() as result:
            fresh.locator("#downloadJson").click()
        file = tmp_path / "session.json"
        result.value.save_as(file)
        assert len(json.loads(file.read_text())["cards"]) == 3
        fresh.once("dialog", lambda dialog: dialog.accept())
        fresh.locator("#clear").click()
        fresh.get_by_text("Session cleared.", exact=True).wait_for()
        assert fresh.locator("#count").inner_text() == "0"
    finally:
        fresh.close()


def test_rich_export_schema_and_text_scope(api):
    from jsonschema import Draft202012Validator, FormatChecker

    whole, single, text = api("""async () => {
      let s=save(newSession(),await sample('household-balances'));
      const ids=s.cards.map(c=>c.card_id);
      for (const [key,index] of [['ink-summary',0],['ink-activity',0],['ink-detail',0],
        ['internal-transfer',0],['sapphire-activity',1],['partner-transfer',1],['united-activity',2],['united-detail',2]]) {
        s=save(s,await sample(key),[ids[index]]);
      }
      return [report(s),report(s,ids[2]),rewardsText(s.cards[1])];
    }""")
    schema = json.loads((Path(__file__).resolve().parents[1] / "export/session.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    validator.validate(whole)
    validator.validate(single)
    assert len(single["cards"]) == 1
    rows = parse_rewards_text(text)
    assert [r["kind"] for r in rows] == ["transfer", "purchase", "partner_transfer"]
    assert rows[0]["posting_status"] == "pending"


def test_validation_mismatches_and_zero_earnings(api):
    validation, zero = api("""async () => {
      let s=save(newSession(),await sample('ink-activity'));
      const id=s.cards[0].card_id;
      const detail=(await read('ink-detail')).replace('440 points','420 points').replace('<dt>Post date</dt><dd>Nov 24, 2026</dd>','');
      s=save(s,parse(detail),[id]);
      const ink=s.cards[0];
      ink.activity_capture.records[1].earn_rate='2.9';
      const zero=await sample('household-balances');
      let household=save(newSession(),zero);
      const input=parse('<h1>Rewards Activity</h1><p>United Explorer</p><h2>Your earnings</h2><dl><dt>Total earnings</dt><dd>0 miles</dd><dt>Base miles</dt><dd>0 miles</dd></dl>');
      household=save(household,input,[household.cards[2].card_id]);
      return [validate(ink),report(household).cards[2]];
    }""")
    warnings = " ".join(validation["warnings"])
    assert "component sum differs" in warnings and "earn rate differs" in warnings
    assert "post date unavailable" in warnings
    assert zero["account_snapshot"]["pending_rewards"] == "1946"
    assert zero["earnings_summary"]["total_rewards"] == "0"
    assert not any("differs" in w for w in zero["validation"]["warnings"])


def test_expanded_clipboard_and_unknown_currency(api):
    card, missing = api("""() => {
      const inline='Posted activity\\nPAPERCRAFT, INC., Dec 7, 20261.5x earn, 15.00 pts, $10.00';
      const incomplete='<h1>All transactions</h1><ul><li>Unlabeled movement</li></ul>';
      return [report(save(newSession(),parse(inline))).cards[0],report(save(newSession(),parse(incomplete))).cards[0]];
    }""")
    row, = card["activity_capture"]["records"]
    assert (row["description"], row["earn_rate"], row["amount"]) == ("PAPERCRAFT, INC.", "1.5", "10.00")
    assert card["activity_capture"]["completeness"] == "completeness_unknown"
    assert missing["validation"]["errors"] and missing["activity_capture"]["records"][0]["total_rewards"] is None


def test_supplied_content_remains_inert(api, popup):
    requests = []
    popup.on("request", lambda r: requests.append(r.url))
    card = api("""() => {
      const html='<h1>All transactions</h1><ul><li><img src="https://invalid.example/asset"><span>Merchant</span><span>Nov 2, 2026</span><span>1 mile</span><span>$1</span><span>Membership number</span><b>PRIVATE-ID</b><dl><dt><span>Account number</span></dt><dd>PRIVATE2</dd></dl><script>window.fixtureExecuted=true</script></li></ul>';
      return report(save(newSession(),parse(html))).cards[0];
    }""")
    assert not any("invalid.example" in u for u in requests)
    assert not popup.evaluate("Boolean(window.fixtureExecuted)")
    assert "PRIVATE" not in json.dumps(card)
    manifest = json.loads((Path(__file__).resolve().parents[1] / "manifest.json").read_text())
    assert set(manifest["permissions"]) == {"storage", "activeTab", "scripting"}
    assert manifest["host_permissions"] == ["https://pwindynasty.pythonanywhere.com/*"]
    assert all(url.startswith("https://pwindynasty.pythonanywhere.com/perkfolio/")
               for script in manifest["content_scripts"] for url in script["matches"])
    assert "externally_connectable" not in manifest


def test_unattributed_detail_requires_confirmation(popup):
    page = popup
    page.get_by_text("Developer / manual inputs", exact=True).click()
    page.select_option("#sample", "ink-activity")
    page.locator("#save").click()
    page.locator("#captureTab").click()
    page.locator("#custom summary").click()
    page.locator("#raw").fill("<div role='dialog'><h1>Transaction details</h1><p>Merchant</p><p>SAMPLE INTERNET PROVIDER</p><p>Transaction date</p><p>Nov 23, 2026</p><p>Total rewards</p><p>660 points</p></div>")
    page.locator("#preview").click()
    assert page.locator("#target0").input_value() == ""
    page.locator("#save").click()
    page.get_by_text("Choose a session card for every dataset.", exact=True).wait_for()
    page.select_option("#target0", index=1)
    page.locator("#save").click()
    expect(page.locator("#cardReview")).to_contain_text("8 / 1")


def test_all_movement_types_and_public_source_allowlist(api):
    types, net, rejected = api("""async () => {
      const entries=[
        ['Bonus Books',['$2','2 pts']],['Sample refund',['Refund','-$2','-2 pts']],
        ['Combine points',['5 pts']],['Transfer points to partners',['-4 pts']],['Welcome bonus',['2 pts']],
        ['Points adjustment',['-1 pts']],['Redemption',['-1 pts']],['Unfamiliar movement',['-0.25 pts']]
      ];
      const html='<h1>All transactions</h1><ul>'+entries.map(([name,values])=>
        '<li><span>'+name+'</span><span>Nov 1, 2026</span>'+values.map(v=>'<span>'+v+'</span>').join('')+'</li>').join('')+'</ul>';
      const card=report(save(newSession(),parse(html))).cards[0];
      const {acquire}=await import('../capture/adapters.js');
      let rejected=false; try {await acquire('live_page','')} catch {rejected=true}
      return [card.activity_capture.records.map(r=>r.activity_type),card.validation.totals.points.net_movement,rejected];
    }""")
    assert types == ["purchase", "refund", "internal_transfer", "partner_transfer", "bonus", "adjustment", "redemption", "unknown"]
    assert net == "0.75" and rejected


def test_narrower_capture_cannot_resolve_two_candidates(api):
    card = api("""async () => {
      const list=await read('united-activity');
      const twice=list.replace('SAMPLE CAR RENTAL','SAMPLE PHOTO SHOP').replace('Dec 6','Dec 7').replaceAll('1103.12','373.12');
      let s=save(newSession(),parse(twice));
      const id=s.cards[0].card_id, modal=await sample('united-detail');
      s=save(s,modal,[id]);
      s=save(s,parse(list),[id]);
      return report(save(s,modal,[id])).cards[0];
    }""")
    assert card["validation"]["enriched_count"] == 0
    assert len(card["unresolved_enrichments"]) == 1


def test_financial_partial_cannot_replace_complete_capture(api):
    original, current, message = api("""async () => {
      const session = save(newSession(), await sample('household-balances'));
      const identity = session.cards[0].card_identity;
      const record = { transaction_date: '2026-07-01', post_date: null, description: 'Sample Airline',
        issuer_category: 'Travel', displayed_amount: '8.00', original_amount: '-8.00', kind: 'purchase',
        classification_source: 'displayed_fields_inference' };
      const captureWith = (records, completeness) => ({ source: 'live_dom', page_type: 'financial_transactions',
        parser_version: '0.1.11', inputs: [{identity, datasets: {financial_capture: {records, completeness,
          record_count: records.length, oldest_date: record.transaction_date, newest_date: record.transaction_date,
          loaded_count: records.length, available_count: 12 }}}] });
      const full = save(session, captureWith(Array(12).fill(record), 'complete_displayed_selection'),
        [session.cards[0].card_id]);
      let error = '';
      try {
        save(full, captureWith([record], 'more_records_available'), [session.cards[0].card_id]);
      } catch (e) {
        error = e.message;
      }
      const records = full.cards[0].financial_capture.records;
      const repeated = save(full, captureWith(Array(12).fill(record), 'complete_displayed_selection'),
        [session.cards[0].card_id]).cards[0].financial_capture.records;
      return [records.map(r => r.record_id), repeated.map(r => r.record_id), error];
    }""")
    assert "partial financial capture cannot replace" in message
    assert len(set(original)) == 12
    assert original == current


def test_matching_leaves_same_day_repeated_purchases_for_review(api):
    proposed = api("""async () => {
      const { proposeMatches } = await import('../capture/matching.js');
      const makeFinancial = (record_id, description, transaction_date) => ({
        record_id, description, transaction_date, original_amount: '-8.00', kind: 'purchase'
      });
      const makeReward = (record_id, description, transaction_date) => ({
        record_id, description, transaction_date, amount: '8.00', activity_type: 'purchase'
      });
      const date = '2026-07-01';
      return proposeMatches({
        financial_capture: { records: [
          makeFinancial('f1', 'XFINITY', '2026-07-02'),
          makeFinancial('f2', 'UNITED AIRLINES', date),
          makeFinancial('f3', 'UNITED AIRLINES', date),
          makeFinancial('f4', 'SAMPLE STORE', null)
        ] },
        activity_capture: { records: [
          makeReward('r1', 'COMCAST', '2026-07-02'),
          makeReward('r2', 'UNITED AIRLINES', date),
          makeReward('r3', 'UNITED AIRLINES', date),
          makeReward('r4', 'SAMPLE STORE', null)
        ] }
      });
    }""")
    assert [row["reward_record_id"] for row in proposed["matched"]] == ["r1"]
    assert [row["reward_record_id"] for row in proposed["potential"]] == ["r2", "r3"]
    assert all(len(row["candidate_financial_record_ids"]) == 2 for row in proposed["potential"])
    assert proposed["unmatched_reward_record_ids"] == ["r4"]


def test_merchant_normalization_contract(api):
    from perkfolio.validation import canonical_merchant
    cases = {
        "SHUTTERFLY, INC.": "SHUTTERFLY",
        "OPENAI *CHATGPT SUBSCR": "CHATGPT",
        "CHIPOTLE MEX GR ONLINE": "CHIPOTLE",
        "Murmann Dental Health Cent": "MURMANN DENTAL HEALTH",
        "SQ *Garden Cafe LLC": "GARDEN CAFE",
        "Comcast / Xfinity": "COMCAST",
        "Studio 54": "STUDIO 54",
        "United Airlines Ticket ••••1001": "UNITED TICKET 1001",
        "UNITED TICKET XXXXXXXXX1002": "UNITED TICKET 1002",
    }
    javascript = api("""async names => {
      const {merchant} = await import('../capture/matching.js');
      return names.map(merchant);
    }""", list(cases))
    assert javascript == [canonical_merchant(name) for name in cases] == list(cases.values())
