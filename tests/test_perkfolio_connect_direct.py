"""Staging extension transport on the existing disposable SQLite ledger."""

from concurrent.futures import ThreadPoolExecutor

from perkfolio.models import CardTransaction, ImportBatch, ObservedReward
from test_perkfolio import app, ledger, login
from test_perkfolio_connect import capture, Importer


def test_direct_preview_and_receipt(app, ledger):
    client, token, hh, card_id = ledger
    base = f"/perkfolio/api/households/{hh}/connect"
    headers = {"X-CSRF-Token": token, "X-Connect-Generation": "0"}
    get_directory = lambda: client.get(base + "/directory").get_json()
    data = capture()
    info = get_directory()["cards"][0]
    assert info["checkpoints"] == {} and info["id"] == card_id
    data["cards"][0]["card_identity"].update(info["identity"])
    post = lambda: client.post(base + "/preview", json=data, headers=headers)
    assert client.get(base + "/session").json["csrf"] == token
    assert client.post(base + "/preview", json=data).status_code == 403
    assert post().status_code == 200
    path = post().json["preview"]
    assert get_directory()["cards"][0]["checkpoints"] == {}
    with app.app_context():
        assert ImportBatch.query.count() == 1
        assert CardTransaction.query.count() == ObservedReward.query.count() == 0
    importer = Importer(app, ledger)
    _, sig = importer.signature(path)
    assert importer.post(path, sig).status_code == 302
    assert post().json["preview"] == path
    checkpoints = get_directory()["cards"][0]["checkpoints"]
    assert checkpoints["financial"]["through"] == "2026-12-01"
    assert checkpoints["rewards"]["through"] == "2026-11-20"
    data["cards"][0]["card_identity"]["perkfolio_card_id"] += 1
    assert post().status_code == 400
    headers["X-Connect-Generation"] = "1"
    assert post().status_code == 409


def test_connection_authorization(app, ledger):
    _, _, hh, _ = ledger
    base = f"/perkfolio/api/households/{hh}/connect"
    stranger, token = login(app, 2)
    for endpoint in ("directory", "session"):
        assert stranger.get(f"{base}/{endpoint}").status_code == 404
        assert app.test_client().get(f"{base}/{endpoint}").status_code in (302, 401)
    assert stranger.post(base + "/preview", json=capture(), headers={"X-CSRF-Token":token}).status_code == 404


def test_partial_rejection_preserves_dataset_checkpoint(app, ledger):
    importer = Importer(app, ledger)
    data = capture()
    data["cards"][0]["activity_capture"]["records"][0]["total_rewards"] = None
    importer.run(data)
    directory = importer.client.get(f"/perkfolio/api/households/{importer.hh}/connect/directory").json
    assert set(directory["cards"][0]["checkpoints"]) == {"financial"}

def test_simultaneous_retries_and_reset(app, ledger):
    client, token, hh, _ = ledger
    base = f"/perkfolio/api/households/{hh}/connect"
    def send(_):
        browser, csrf = login(app)
        response = browser.post(base + "/preview", json=capture(), headers={
            "X-CSRF-Token": csrf, "X-Connect-Generation": "0"})
        assert response.status_code == 200
        return response.json["preview"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(send, range(2))
    assert first == second
    with app.app_context():
        assert ImportBatch.query.count() == 1
    reset = client.post(f"/perkfolio/households/{hh}", data={
        "action": "reset_activity", "confirmation": "RESET", "csrf_token": token})
    assert reset.status_code == 302
    assert client.get(base + "/directory").json["generation"] == 1
    assert client.post(base + "/preview", json=capture(), headers={
        "X-CSRF-Token": token, "X-Connect-Generation": "0"}).status_code == 409
    assert client.get(first + "?format=checkpoints").status_code != 200
