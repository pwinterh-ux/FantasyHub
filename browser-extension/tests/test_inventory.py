from contextlib import closing

from conftest import UNPACKED


def test_fresh_inventory_and_existing_mapping_survive_browser_restart(
    launch_browser, origin, tmp_path
):
    profile = tmp_path / "profile"
    popup_url = f"{origin}/popup/index.html"
    mapping = {
        "card_id": "d2dedba3-da35-4f11-8987-149eadc81cdc",
        "card_identity": {
            "issuer": "chase",
            "product_name": "Sapphire Preferred",
            "last_four": "2345",
            "reward_program": "ultimate_rewards",
            "reward_unit": "points",
        },
        "nickname": "Sample travel card",
        "history": {
            "activity_capture": {
                "captured_at": "2026-05-01T10:00:00Z",
                "record_count": 4,
                "completeness": "complete_available_history",
                "oldest_date": "2026-04-15",
                "newest_date": "2026-04-28",
            }
        },
    }

    with closing(launch_browser(profile)) as context:
        page = context.new_page()
        page.goto(popup_url)
        page.wait_for_function(
            "document.querySelector('#sessionInfo').textContent.includes('0 of 0 cards complete')",
            timeout=6000,
        )
        assert (
            page.evaluate(
                "async () => (await chrome.storage.local.get('cardRegistry')).cardRegistry ?? []"
            )
            == []
        )
        # Simulate a registry written by the previous version before any initializer flag.
        page.evaluate(
            "card => chrome.storage.local.set({cardRegistry: [card]})", mapping
        )

    with closing(launch_browser(profile)) as context:
        page = context.new_page()
        page.goto(popup_url)
        page.wait_for_function(
            "document.querySelector('#sessionInfo').textContent.includes('0 of 1 cards complete')",
            timeout=6000,
        )
        page.locator("#reviewTab").click()
        assert "Sample travel card" in page.locator("#cardReview").inner_text()
        assert "Previous activity" in page.locator("#cardReview").inner_text()
        assert page.evaluate(
            "async () => (await chrome.storage.local.get('cardRegistry')).cardRegistry"
        ) == [mapping]
        if UNPACKED:
            assert (
                page.evaluate(
                    "async () => (await chrome.storage.session.get('session')).session.cards"
                )
                == []
            )
