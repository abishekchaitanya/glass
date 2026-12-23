import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

import app as app_module
from matching import (
    Credit,
    Order,
    check_reference,
    close_order,
    expire_orders,
    match_credit_auto,
    match_incoming_credit,
    recover_from_outage,
    validate_new_order,
)


def test_rule_2_auto_match_exact_window():
    order = Order(id=1, ref="G1001", cup=1, amount_paise=1000, created_at=100, expires_at=400)
    credit = Credit(utr="SIM100001", order_ref="G1001", amount_paise=1000, received_at=400)
    matched, status = match_credit_auto(credit, [order])
    assert status == "PAID"
    assert matched is order
    assert order.state == "PAID"
    assert order.paid_utr == "SIM100001"
    assert credit.order_id == 1


def test_rule_3_typed_check_stall_qr_and_minus_60s_grace():
    order = Order(id=1, ref="G1001", cup=2, amount_paise=1500, created_at=200, expires_at=500)
    early_stall_credit = Credit(utr="SIM200001", order_ref=None, amount_paise=1500, received_at=140)
    assert check_reference(order, early_stall_credit, "SIM200001") == "PAID"
    assert order.state == "PAID"
    assert early_stall_credit.order_id == 1


def test_rule_4_and_5_check_rejections():
    order = Order(id=1, ref="G1001", cup=1, amount_paise=1000, created_at=200, expires_at=500)

    assert check_reference(order, None, "SIM999999") == "NOT_FOUND"
    assert order.claimed_utr == "SIM999999"

    used = Credit(utr="SIM111111", order_ref="G1001", amount_paise=1000, received_at=250, order_id=99)
    assert check_reference(order, used, "SIM111111") == "ALREADY_USED"

    other = Credit(utr="SIM222222", order_ref="G1002", amount_paise=1000, received_at=250)
    assert check_reference(order, other, "SIM222222") == "OTHER_ORDER"

    short = Credit(utr="SIM333333", order_ref=None, amount_paise=500, received_at=250)
    assert check_reference(order, short, "SIM333333") == "WRONG_AMOUNT"
    assert "₹5 received, ₹10 due" in (order.reason or "")

    too_old = Credit(utr="SIM444444", order_ref=None, amount_paise=1000, received_at=139)
    assert check_reference(order, too_old, "SIM444444") == "TOO_OLD"


def test_rule_6_deferred_claimed_utr_arrives_later():
    order = Order(id=1, ref="G1001", cup=3, amount_paise=1000, created_at=100, expires_at=400)
    assert check_reference(order, None, "SIM777777") == "NOT_FOUND"
    assert order.claimed_utr == "SIM777777"

    later_credit = Credit(utr="SIM777777", order_ref=None, amount_paise=1000, received_at=250)
    matched, status = match_incoming_credit(later_credit, [order], feed_up=True)
    assert status == "PAID"
    assert matched is order
    assert order.state == "PAID"


def test_rule_7_short_auto_payment_leaves_waiting():
    order = Order(id=1, ref="G1001", cup=1, amount_paise=1000, created_at=100, expires_at=400)
    short_credit = Credit(utr="SIM500001", order_ref="G1001", amount_paise=500, received_at=150)
    matched, status = match_credit_auto(short_credit, [order])
    assert status == "WRONG_AMOUNT"
    assert order.state == "WAITING"
    assert order.reason == "₹5 received, ₹10 due"
    assert short_credit.order_id is None


def test_rule_8_exact_expiry_boundary_and_one_second_after():
    order = Order(id=1, ref="G1001", cup=1, amount_paise=1000, created_at=100, expires_at=400)

    assert expire_orders([order], now=400, feed_up=True) == []
    assert order.state == "WAITING"

    expired = expire_orders([order], now=401, feed_up=True)
    assert expired == [order]
    assert order.state == "NOT_RECEIVED"


def test_rule_9_close_only_waiting():
    order = Order(id=1, ref="G1001", cup=1, amount_paise=1000, created_at=100, expires_at=400)
    close_order(order)
    assert order.state == "CLOSED"
    with pytest.raises(ValueError):
        close_order(order)


def test_rule_10_one_waiting_per_cup():
    existing = [Order(id=1, ref="G1001", cup=1, amount_paise=1000, created_at=100, expires_at=400)]
    with pytest.raises(ValueError):
        validate_new_order(1, 1000, existing)
    validate_new_order(2, 1000, existing)


def test_rule_11_feed_down_pauses_expiry_and_matches_before_expire():
    o1 = Order(id=1, ref="G1001", cup=1, amount_paise=1000, created_at=100, expires_at=400)
    o2 = Order(id=2, ref="G1002", cup=2, amount_paise=1000, created_at=100, expires_at=200)

    assert expire_orders([o1, o2], now=500, feed_up=False) == []

    queued_credit = Credit(utr="SIM888888", order_ref="G1002", amount_paise=1000, received_at=190)
    _, status = match_incoming_credit(queued_credit, [o1, o2], feed_up=False)
    assert status == "FEED_DOWN"

    paid, expired = recover_from_outage([o1, o2], [queued_credit], now=500, feed_down_since=180)
    assert o2 in paid
    assert o2.state == "PAID"
    assert o1.state == "WAITING"
    assert expired == []


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DB_PATH", str(tmp_path / "test_glass.db"))
    with TestClient(app_module.app) as c:
        yield c


def test_api_reverse_equal_orders_and_duplicate_utr(client):
    o1 = client.post("/orders", json={"cup": 1, "amount_paise": 1000}).json()
    o2 = client.post("/orders", json={"cup": 2, "amount_paise": 1000}).json()

    r2 = client.post("/feed", json={"utr": "SIM000002", "order_ref": o2["ref"], "amount_paise": 1000})
    assert r2.json()["status"] == "PAID"

    dup = client.post("/feed", json={"utr": "SIM000002", "order_ref": o1["ref"], "amount_paise": 1000})
    assert dup.json()["status"] == "DUPLICATE_IGNORED"

    chk = client.post("/check", json={"order_id": o1["id"], "utr": "SIMFAKE01"}).json()
    assert chk["result"] == "NOT_FOUND"
    assert chk["order"]["flagged"] is True


def test_api_hmac_signature_verification(client):
    o = client.post("/orders", json={"cup": 1, "amount_paise": 1000}).json()
    payload = json.dumps({"utr": "SIMHMAC01", "order_ref": o["ref"], "amount_paise": 1000}).encode()

    bad = client.post(
        "/feed",
        content=payload,
        headers={"Content-Type": "application/json", "X-Feed-Signature": "deadbeef"},
    )
    assert bad.status_code == 403

    valid_sig = hmac.new(app_module.FEED_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    good = client.post(
        "/feed",
        content=payload,
        headers={"Content-Type": "application/json", "X-Feed-Signature": valid_sig},
    )
    assert good.status_code == 200
    assert good.json()["status"] == "PAID"


def test_api_fraud_shield_telemetry_and_reset(client):
    o1 = client.post("/orders", json={"cup": 1, "amount_paise": 2000}).json()
    # 1. Short-pay ₹5 on ₹20 -> ₹15 protected
    client.post("/feed", json={"utr": "SIMSHORT1", "order_ref": o1["ref"], "amount_paise": 500})
    # 2. Fake screenshot check -> ₹20 protected
    client.post("/check", json={"order_id": o1["id"], "utr": "SIMFAKE99"})
    # 3. Tampered webhook -> ₹10 protected
    client.post(
        "/feed",
        content=json.dumps({"utr": "SIMBAD01", "order_ref": o1["ref"], "amount_paise": 1000}).encode(),
        headers={"Content-Type": "application/json", "X-Feed-Signature": "bad"},
    )

    state = client.get("/state").json()
    assert state["shield"]["scams_blocked"] == 3
    assert state["shield"]["money_protected_paise"] == 4500
    assert state["shield"]["hmac_integrity"] == "TAMPER_BLOCKED"

    # Reset clears telemetry cleanly
    client.post("/reset")
    cleared = client.get("/state").json()
    assert cleared["shield"]["scams_blocked"] == 0
    assert cleared["shield"]["money_protected_paise"] == 0


def test_api_vertical_switcher(client):
    res = client.post("/vertical", json={"vertical": "canteen"})
    assert res.status_code == 200
    assert res.json()["token_label"] == "Tray"

    client.post("/orders", json={"cup": 1, "amount_paise": 1000})
    cup_data = client.get("/cup/1").json()
    assert cup_data["vertical"]["name"] == "College Canteen"