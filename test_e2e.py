import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

import app as app_module


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "e2e_test.db"
    monkeypatch.setattr(app_module, "DB_PATH", str(db_file))
    with TestClient(app_module.app) as c:
        yield c


def test_1_serve_cup_and_exact_payment_paid(client):
    o = client.post("/orders", json={"cup": 1, "amount_paise": 1000}).json()
    assert o["state"] == "WAITING"
    cup_view = client.get("/cup/1").json()
    assert cup_view["id"] == o["id"]
    assert cup_view["vertical"]["id"] == "chai"

    res = client.post("/feed", json={"utr": "SIM100001", "order_ref": o["ref"], "amount_paise": 1000})
    assert res.status_code == 200
    assert res.json()["status"] == "PAID"

    state = client.get("/state").json()
    updated = next(x for x in state["orders"] if x["id"] == o["id"])
    assert updated["state"] == "PAID"
    assert updated["paid_utr"] == "SIM100001"
    assert client.get("/cup/1").json() is None


def test_2_fake_screenshot_check_flagged_and_scams_blocked(client):
    o = client.post("/orders", json={"cup": 2, "amount_paise": 1500}).json()
    chk = client.post("/check", json={"order_id": o["id"], "utr": "FAKE999111"}).json()
    assert chk["result"] == "NOT_FOUND"
    assert chk["order"]["flagged"] is True
    assert chk["order"]["state"] == "WAITING"
    assert chk["shield"]["scams_blocked"] == 1
    assert chk["shield"]["money_protected_paise"] == 1500


def test_3_short_payment_stays_waiting_and_tracks_shortfall(client):
    o = client.post("/orders", json={"cup": 3, "amount_paise": 2000}).json()
    res = client.post("/feed", json={"utr": "SIM300001", "order_ref": o["ref"], "amount_paise": 500})
    assert res.status_code == 200
    assert res.json()["status"] == "WRONG_AMOUNT"

    state = client.get("/state").json()
    updated = next(x for x in state["orders"] if x["id"] == o["id"])
    assert updated["state"] == "WAITING"
    assert updated["reason"] is not None
    assert state["shield"]["scams_blocked"] == 1
    assert state["shield"]["money_protected_paise"] == 1500


def test_4_reused_utr_blocked_on_feed_and_check(client):
    o1 = client.post("/orders", json={"cup": 1, "amount_paise": 1000}).json()
    assert client.post("/feed", json={"utr": "SIM400001", "order_ref": o1["ref"], "amount_paise": 1000}).json()["status"] == "PAID"

    o2 = client.post("/orders", json={"cup": 2, "amount_paise": 1000}).json()
    dup_feed = client.post("/feed", json={"utr": "SIM400001", "order_ref": o2["ref"], "amount_paise": 1000}).json()
    assert dup_feed["status"] == "DUPLICATE_IGNORED"

    dup_check = client.post("/check", json={"order_id": o2["id"], "utr": "SIM400001"}).json()
    assert dup_check["result"] == "ALREADY_USED"
    assert dup_check["shield"]["scams_blocked"] == 2


def test_5_stall_qr_unmatched_until_check(client):
    o = client.post("/orders", json={"cup": 4, "amount_paise": 1200}).json()
    feed_res = client.post("/feed", json={"utr": "SIM500001", "order_ref": None, "amount_paise": 1200}).json()
    assert feed_res["status"] == "UNMATCHED"

    state = client.get("/state").json()
    assert len(state["unmatched"]) == 1
    assert state["unmatched"][0]["utr"] == "SIM500001"

    chk = client.post("/check", json={"order_id": o["id"], "utr": "SIM500001"}).json()
    assert chk["result"] == "PAID"
    assert chk["order"]["state"] == "PAID"
    assert client.get("/state").json()["unmatched"] == []


def test_6_late_payment_after_expiry_never_auto_paid(client, monkeypatch):
    t = 1_700_000_000
    monkeypatch.setattr(app_module, "now_ts", lambda: t)
    o = client.post("/orders", json={"cup": 5, "amount_paise": 1000}).json()

    t += 305  # Past default 300s window
    state_after_exp = client.get("/state").json()
    expired_order = next(x for x in state_after_exp["orders"] if x["id"] == o["id"])
    assert expired_order["state"] == "NOT_RECEIVED"
    assert expired_order["flagged"] is True

    late_feed = client.post("/feed", json={"utr": "SIM600001", "order_ref": o["ref"], "amount_paise": 1000}).json()
    assert late_feed["status"] == "UNMATCHED"

    state_after_late = client.get("/state").json()
    still_not_rec = next(x for x in state_after_late["orders"] if x["id"] == o["id"])
    assert still_not_rec["state"] == "NOT_RECEIVED"
    assert state_after_late["unmatched"][0]["utr"] == "SIM600001"
    assert state_after_late["unmatched"][0]["late"] is True


def test_7_feed_down_pauses_expiry_and_recovers_on_up(client, monkeypatch):
    t = 1_700_000_000
    monkeypatch.setattr(app_module, "now_ts", lambda: t)
    o = client.post("/orders", json={"cup": 6, "amount_paise": 1500}).json()

    t += 50
    assert client.post("/feed-status", json={"up": False}).json()["feed_up"] is False

    # Advance 400s while feed is down: expiry must remain paused
    t += 400
    queued = client.post("/feed", json={"utr": "SIM700001", "order_ref": o["ref"], "amount_paise": 1500}).json()
    assert queued["status"] == "FEED_DOWN"

    # Bring feed back up: recovery matches queued credit before expiring
    assert client.post("/feed-status", json={"up": True}).json()["feed_up"] is True
    state = client.get("/state").json()
    recovered = next(x for x in state["orders"] if x["id"] == o["id"])
    assert recovered["state"] == "PAID"
    assert recovered["paid_utr"] == "SIM700001"


def test_8_two_equal_orders_paid_in_reverse_order(client):
    o1 = client.post("/orders", json={"cup": 1, "amount_paise": 1000}).json()
    o2 = client.post("/orders", json={"cup": 2, "amount_paise": 1000}).json()

    assert client.post("/feed", json={"utr": "SIM800002", "order_ref": o2["ref"], "amount_paise": 1000}).json()["matched_order_id"] == o2["id"]
    assert client.post("/feed", json={"utr": "SIM800001", "order_ref": o1["ref"], "amount_paise": 1000}).json()["matched_order_id"] == o1["id"]

    orders = {o["id"]: o for o in client.get("/state").json()["orders"]}
    assert orders[o1["id"]]["paid_utr"] == "SIM800001"
    assert orders[o2["id"]]["paid_utr"] == "SIM800002"


def test_9_tampered_hmac_returns_403_and_sets_tamper_blocked(client):
    body = json.dumps({"utr": "SIM900001", "order_ref": "G1001", "amount_paise": 1000}).encode()
    res = client.post(
        "/feed",
        content=body,
        headers={"Content-Type": "application/json", "X-Feed-Signature": "deadbeef_bad_sig"},
    )
    assert res.status_code == 403

    state = client.get("/state").json()
    assert state["shield"]["hmac_integrity"] == "TAMPER_BLOCKED"
    assert state["shield"]["scams_blocked"] == 1

    # Valid signature recovers integrity status
    valid_sig = hmac.new(app_module.FEED_SECRET.encode(), body, hashlib.sha256).hexdigest()
    ok = client.post(
        "/feed",
        content=body,
        headers={"Content-Type": "application/json", "X-Feed-Signature": valid_sig},
    )
    assert ok.status_code == 200
    assert client.get("/state").json()["shield"]["hmac_integrity"] == "VERIFIED"


def test_10_network_info_audit_csv_vertical_and_reset(client):
    net = client.get("/network-info")
    assert net.status_code == 200
    net_json = net.json()
    assert "ip" in net_json and "port" in net_json and "lan_origin" in net_json

    v_res = client.post("/vertical", json={"vertical": "pharmacy"})
    assert v_res.status_code == 200
    assert v_res.json()["token_label"] == "Slip"

    o = client.post("/orders", json={"cup": 1, "amount_paise": 5000}).json()
    client.post("/check", json={"order_id": o["id"], "utr": "FAKE000111"})

    audit = client.get("/audit")
    assert audit.status_code == 200
    audit_json = audit.json()
    assert len(audit_json["checks"]) == 1
    assert len(audit_json["fraud"]) == 1
    assert len(audit_json["events"]) >= 2

    csv_res = client.get("/export.csv")
    assert csv_res.status_code == 200
    assert "text/csv" in csv_res.headers["content-type"]
    assert o["ref"] in csv_res.text

    reset_res = client.post("/reset")
    assert reset_res.status_code == 200
    assert reset_res.json()["status"] == "RESET"

    after_reset = client.get("/state").json()
    assert after_reset["orders"] == []
    assert after_reset["unmatched"] == []
    assert after_reset["shield"]["scams_blocked"] == 0
