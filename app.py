from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import json
import os
import socket
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from matching import (
    Credit,
    Order,
    check_reference,
    close_order,
    compute_seconds_left,
    expire_orders,
    is_credit_late,
    match_incoming_credit,
    recover_from_outage,
    validate_new_order,
)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = os.getenv("GLASS_DB_PATH", str(BASE_DIR / "glass.db"))
FEED_SECRET = os.getenv("GLASS_FEED_SECRET", "glass-demo-secret")
REQUIRE_HMAC = os.getenv("GLASS_REQUIRE_HMAC", "0") == "1"

VERTICALS: dict[str, dict[str, str]] = {
    "chai": {"id": "chai", "name": "Selvam Tea Stall", "token_label": "Cup"},
    "canteen": {"id": "canteen", "name": "College Canteen", "token_label": "Tray"},
    "bakery": {"id": "bakery", "name": "Fresh Bakes Counter", "token_label": "Token"},
    "pharmacy": {"id": "pharmacy", "name": "CarePlus Pharmacy", "token_label": "Slip"},
}

subscribers: set[asyncio.Queue[str]] = set()


def now_ts() -> int:
    return int(time.time())


def _ip_priority(ip: str) -> tuple[int, str]:
    if ip.startswith("192.168.137."):
        return (0, ip)
    if ip.startswith("192.168."):
        return (1, ip)
    if ip.startswith("10."):
        return (2, ip)
    parts = ip.split(".")
    if len(parts) == 4 and parts[0] == "172":
        try:
            second = int(parts[1])
            if 16 <= second <= 31:
                return (3, ip)
        except ValueError:
            pass
    return (4, ip)


def detect_lan_ips() -> list[str]:
    found: set[str] = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                found.add(ip)
        finally:
            s.close()
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                found.add(ip)
    except OSError:
        pass

    if not found:
        return ["127.0.0.1"]
    return sorted(found, key=_ip_priority)


def detect_lan_ip() -> str:
    return detect_lan_ips()[0]


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10.0, isolation_level="")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_tx():
    conn = get_conn()
    started = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE;")
            started = True
        yield conn
        if started and conn.in_transaction:
            conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db_tx() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ref TEXT UNIQUE NOT NULL,
                cup INTEGER NOT NULL,
                amount_paise INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                state TEXT NOT NULL,
                claimed_utr TEXT,
                paid_utr TEXT,
                reason TEXT
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_one_waiting_per_cup
                ON orders(cup) WHERE state = 'WAITING';

            CREATE TABLE IF NOT EXISTS credits (
                utr TEXT PRIMARY KEY,
                order_ref TEXT,
                amount_paise INTEGER NOT NULL,
                received_at INTEGER NOT NULL,
                order_id INTEGER
            );

            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                utr TEXT NOT NULL,
                result TEXT NOT NULL,
                at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                detail TEXT NOT NULL,
                at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS fraud_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                amount_paise INTEGER NOT NULL,
                detail TEXT NOT NULL,
                at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )
        defaults = {
            "feed_up": "1",
            "window_seconds": "300",
            "feed_down_since": "",
            "next_ref_num": "1001",
            "last_feed_hmac": "ok",
            "vertical": "chai",
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (k, v))


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row and row["value"] is not None else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def log_audit(conn: sqlite3.Connection, event_type: str, detail: str, at: Optional[int] = None) -> None:
    conn.execute(
        "INSERT INTO audit_log(event_type, detail, at) VALUES (?, ?, ?)",
        (event_type, detail, at or now_ts()),
    )


def record_fraud(
    conn: sqlite3.Connection,
    kind: str,
    amount_paise: int,
    detail: str,
    at: Optional[int] = None,
) -> None:
    conn.execute(
        "INSERT INTO fraud_events(kind, amount_paise, detail, at) VALUES (?, ?, ?, ?)",
        (kind, max(0, amount_paise), detail, at or now_ts()),
    )


def load_orders(conn: sqlite3.Connection) -> list[Order]:
    rows = conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
    return [Order(**dict(r)) for r in rows]


def load_credits(conn: sqlite3.Connection) -> list[Credit]:
    rows = conn.execute("SELECT * FROM credits ORDER BY received_at ASC").fetchall()
    return [Credit(**dict(r)) for r in rows]


def save_order(conn: sqlite3.Connection, order: Order) -> None:
    conn.execute(
        """
        UPDATE orders
        SET expires_at = ?, state = ?, claimed_utr = ?, paid_utr = ?, reason = ?
        WHERE id = ?
        """,
        (order.expires_at, order.state, order.claimed_utr, order.paid_utr, order.reason, order.id),
    )


def save_credit(conn: sqlite3.Connection, credit: Credit) -> None:
    conn.execute(
        "UPDATE credits SET order_id = ? WHERE utr = ?",
        (credit.order_id, credit.utr),
    )


def run_expiry_if_needed(conn: sqlite3.Connection, current_ts: int) -> list[Order]:
    feed_up = get_meta(conn, "feed_up", "1") == "1"
    orders = load_orders(conn)
    expired = expire_orders(orders, current_ts, feed_up)
    for o in expired:
        save_order(conn, o)
        log_audit(conn, "ORDER_EXPIRED", f"{o.ref} (Cup {o.cup}) timed out", current_ts)
    return expired


def build_state(conn: sqlite3.Connection, current_ts: Optional[int] = None) -> dict[str, Any]:
    ts = current_ts or now_ts()
    run_expiry_if_needed(conn, ts)

    feed_up = get_meta(conn, "feed_up", "1") == "1"
    window_seconds = int(get_meta(conn, "window_seconds", "300"))
    down_raw = get_meta(conn, "feed_down_since", "")
    feed_down_since = int(down_raw) if down_raw else None
    hmac_status = get_meta(conn, "last_feed_hmac", "ok")
    vertical_id = get_meta(conn, "vertical", "chai")
    vertical_info = VERTICALS.get(vertical_id, VERTICALS["chai"])

    orders = load_orders(conn)
    credits = load_credits(conn)
    orders_by_ref = {o.ref: o for o in orders}

    orders_payload = [
        {
            "id": o.id,
            "ref": o.ref,
            "cup": o.cup,
            "amount_paise": o.amount_paise,
            "state": o.state,
            "seconds_left": compute_seconds_left(o, ts, feed_up, feed_down_since),
            "reason": o.reason,
            "claimed_utr": o.claimed_utr,
            "paid_utr": o.paid_utr,
            "flagged": o.state == "NOT_RECEIVED" or (o.state == "WAITING" and bool(o.claimed_utr)),
            "created_at": o.created_at,
            "expires_at": o.expires_at,
        }
        for o in orders
    ]

    unmatched_payload = []
    unmatched_paise = 0
    late_paise = 0
    for c in credits:
        if c.order_id is None:
            late = is_credit_late(c, orders_by_ref)
            unmatched_paise += c.amount_paise
            if late:
                late_paise += c.amount_paise
            unmatched_payload.append(
                {
                    "utr": c.utr,
                    "order_ref": c.order_ref,
                    "amount_paise": c.amount_paise,
                    "received_at": c.received_at,
                    "late": late,
                }
            )

    fraud_rows = conn.execute("SELECT kind, amount_paise FROM fraud_events").fetchall()
    breakdown = {
        "fake_screenshots": 0,
        "utr_replays": 0,
        "short_pays": 0,
        "tampered_webhooks": 0,
    }
    money_protected_paise = 0
    for r in fraud_rows:
        money_protected_paise += r["amount_paise"]
        kind = r["kind"]
        if kind == "FAKE_SCREENSHOT":
            breakdown["fake_screenshots"] += 1
        elif kind == "UTR_REPLAY":
            breakdown["utr_replays"] += 1
        elif kind == "SHORT_PAY":
            breakdown["short_pays"] += 1
        elif kind == "TAMPERED_WEBHOOK":
            breakdown["tampered_webhooks"] += 1

    scams_blocked = len(fraud_rows)
    if not feed_up:
        hmac_integrity = "OFFLINE"
    elif hmac_status == "tampered":
        hmac_integrity = "TAMPER_BLOCKED"
    else:
        hmac_integrity = "VERIFIED"

    received_paise = sum(o.amount_paise for o in orders if o.state == "PAID")
    not_received_paise = sum(o.amount_paise for o in orders if o.state == "NOT_RECEIVED")
    closed_paise = sum(o.amount_paise for o in orders if o.state == "CLOSED")

    return {
        "feed_up": feed_up,
        "window_seconds": window_seconds,
        "server_time": ts,
        "hmac_status": hmac_status,
        "vertical": vertical_info,
        "shield": {
            "scams_blocked": scams_blocked,
            "money_protected_paise": money_protected_paise,
            "hmac_integrity": hmac_integrity,
            "breakdown": breakdown,
        },
        "orders": orders_payload,
        "unmatched": unmatched_payload,
        "today": {
            "received_paise": received_paise,
            "not_received_paise": not_received_paise,
            "closed_paise": closed_paise,
            "unmatched_paise": unmatched_paise,
            "late_paise": late_paise,
            "scams_blocked": scams_blocked,
            "money_protected_paise": money_protected_paise,
        },
    }


async def broadcast_state(state: dict[str, Any]) -> None:
    if not subscribers:
        return
    payload = json.dumps(state)
    dead: list[asyncio.Queue[str]] = []
    for q in subscribers:
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        subscribers.discard(q)


async def expiry_ticker() -> None:
    while True:
        await asyncio.sleep(1)
        if not subscribers:
            continue
        with db_tx() as conn:
            expired = run_expiry_if_needed(conn, now_ts())
            state = build_state(conn) if expired else None
        if state is not None:
            await broadcast_state(state)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    task = asyncio.create_task(expiry_ticker())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Glass Shield — Payment Attribution Engine", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class CreateOrderReq(BaseModel):
    cup: int = Field(..., ge=1, le=6)
    amount_paise: int = Field(..., gt=0)


class FeedReq(BaseModel):
    utr: str = Field(..., min_length=1)
    order_ref: Optional[str] = None
    amount_paise: int = Field(..., gt=0)


class CheckReq(BaseModel):
    order_id: int
    utr: str = Field(..., min_length=1)


class CloseReq(BaseModel):
    order_id: int


class FeedStatusReq(BaseModel):
    up: bool


class DemoReq(BaseModel):
    window_seconds: int = Field(..., ge=5, le=3600)


class VerticalReq(BaseModel):
    vertical: str


@app.get("/state")
def get_state():
    with db_tx() as conn:
        return build_state(conn)


@app.get("/network-info")
def get_network_info(request: Request):
    ips = detect_lan_ips()
    ip = ips[0]
    port = request.url.port or 8000
    return {
        "ip": ip,
        "all_ips": ips,
        "port": port,
        "lan_origin": f"http://{ip}:{port}",
    }


@app.post("/vertical")
async def set_vertical(req: VerticalReq):
    v = req.vertical.strip().lower()
    if v not in VERTICALS:
        raise HTTPException(status_code=400, detail=f"Unknown vertical. Choose from {list(VERTICALS.keys())}")
    with db_tx() as conn:
        set_meta(conn, "vertical", v)
        log_audit(conn, "VERTICAL_SWITCH", f"Switched vertical to {VERTICALS[v]['name']}")
        state = build_state(conn)
    await broadcast_state(state)
    return state["vertical"]


@app.post("/orders")
async def create_order(req: CreateOrderReq):
    ts = now_ts()
    with db_tx() as conn:
        run_expiry_if_needed(conn, ts)
        orders = load_orders(conn)
        try:
            validate_new_order(req.cup, req.amount_paise, orders)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

        ref_num = int(get_meta(conn, "next_ref_num", "1001"))
        ref = f"G{ref_num}"
        set_meta(conn, "next_ref_num", str(ref_num + 1))

        window_seconds = int(get_meta(conn, "window_seconds", "300"))
        expires_at = ts + window_seconds

        cur = conn.execute(
            """
            INSERT INTO orders(ref, cup, amount_paise, created_at, expires_at, state, claimed_utr, paid_utr, reason)
            VALUES (?, ?, ?, ?, ?, 'WAITING', NULL, NULL, NULL)
            """,
            (ref, req.cup, req.amount_paise, ts, expires_at),
        )
        order_id = cur.lastrowid
        log_audit(conn, "ORDER_CREATED", f"{ref} Token {req.cup} for {req.amount_paise}p", ts)
        state = build_state(conn, ts)

    await broadcast_state(state)
    return next(o for o in state["orders"] if o["id"] == order_id)


@app.get("/cup/{cup}")
def get_cup_order(cup: int):
    if not (1 <= cup <= 6):
        raise HTTPException(status_code=400, detail="Cup must be 1 to 6")
    with db_tx() as conn:
        state = build_state(conn)
        waiting = next(
            (o for o in state["orders"] if o["cup"] == cup and o["state"] == "WAITING"),
            None,
        )
        if waiting is None:
            return None
        return {**waiting, "vertical": state["vertical"]}


@app.post("/feed")
async def receive_feed(request: Request, req: FeedReq):
    raw_body = await request.body()
    sig = request.headers.get("x-feed-signature")
    ts = now_ts()

    if REQUIRE_HMAC and not sig:
        with db_tx() as conn:
            set_meta(conn, "last_feed_hmac", "missing")
            record_fraud(conn, "TAMPERED_WEBHOOK", req.amount_paise, f"Missing HMAC for {req.utr}", ts)
            log_audit(conn, "WEBHOOK_REJECTED", "Missing X-Feed-Signature", ts)
            state = build_state(conn, ts)
        await broadcast_state(state)
        raise HTTPException(status_code=403, detail="Missing webhook signature")

    if sig is not None:
        expected = hmac.new(FEED_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig.strip().lower(), expected.lower()):
            with db_tx() as conn:
                set_meta(conn, "last_feed_hmac", "tampered")
                record_fraud(conn, "TAMPERED_WEBHOOK", req.amount_paise, f"Bad HMAC for {req.utr}", ts)
                log_audit(conn, "WEBHOOK_TAMPERED", f"Rejected invalid HMAC for UTR {req.utr}", ts)
                state = build_state(conn, ts)
            await broadcast_state(state)
            raise HTTPException(status_code=403, detail="Invalid webhook signature")

    cleaned_utr = req.utr.strip()
    cleaned_ref = req.order_ref.strip() if req.order_ref else None

    with db_tx() as conn:
        if sig is not None:
            set_meta(conn, "last_feed_hmac", "verified")
        run_expiry_if_needed(conn, ts)

        existing = conn.execute("SELECT * FROM credits WHERE utr = ?", (cleaned_utr,)).fetchone()
        if existing:
            record_fraud(conn, "UTR_REPLAY", req.amount_paise, f"Duplicate feed UTR {cleaned_utr}", ts)
            log_audit(conn, "FEED_DUPLICATE", f"Ignored duplicate UTR {cleaned_utr}", ts)
            state = build_state(conn, ts)
            duplicate = True
        else:
            duplicate = False
            conn.execute(
                "INSERT INTO credits(utr, order_ref, amount_paise, received_at, order_id) VALUES (?, ?, ?, ?, NULL)",
                (cleaned_utr, cleaned_ref, req.amount_paise, ts),
            )
            credit = Credit(
                utr=cleaned_utr,
                order_ref=cleaned_ref,
                amount_paise=req.amount_paise,
                received_at=ts,
                order_id=None,
            )

            feed_up = get_meta(conn, "feed_up", "1") == "1"
            orders = load_orders(conn)
            matched_order, status = match_incoming_credit(credit, orders, feed_up)

            if matched_order is not None:
                save_order(conn, matched_order)
                if status == "WRONG_AMOUNT" and req.amount_paise < matched_order.amount_paise:
                    shortfall = matched_order.amount_paise - req.amount_paise
                    record_fraud(
                        conn,
                        "SHORT_PAY",
                        shortfall,
                        f"Short-pay on {matched_order.ref}: {req.amount_paise}p vs {matched_order.amount_paise}p",
                        ts,
                    )
            if credit.order_id is not None:
                save_credit(conn, credit)

            log_audit(
                conn,
                "FEED_RECEIVED",
                f"UTR {cleaned_utr} ({req.amount_paise}p, ref={cleaned_ref}) -> {status}",
                ts,
            )
            state = build_state(conn, ts)

    await broadcast_state(state)
    if duplicate:
        return {"status": "DUPLICATE_IGNORED", "utr": cleaned_utr}
    return {
        "status": status,
        "utr": cleaned_utr,
        "matched_order_id": matched_order.id if matched_order and status == "PAID" else None,
    }


@app.post("/check")
async def check_utr(req: CheckReq):
    ts = now_ts()
    cleaned_utr = req.utr.strip()

    with db_tx() as conn:
        run_expiry_if_needed(conn, ts)
        order_row = conn.execute("SELECT * FROM orders WHERE id = ?", (req.order_id,)).fetchone()
        if not order_row:
            raise HTTPException(status_code=404, detail="Order not found")
        order = Order(**dict(order_row))

        credit_row = conn.execute("SELECT * FROM credits WHERE utr = ?", (cleaned_utr,)).fetchone()
        credit = Credit(**dict(credit_row)) if credit_row else None

        result = check_reference(order, credit, cleaned_utr)
        save_order(conn, order)
        if credit is not None and credit.order_id is not None:
            save_credit(conn, credit)

        if result == "NOT_FOUND":
            record_fraud(conn, "FAKE_SCREENSHOT", order.amount_paise, f"Fake/missing UTR {cleaned_utr} on {order.ref}", ts)
        elif result in ("ALREADY_USED", "OTHER_ORDER"):
            record_fraud(conn, "UTR_REPLAY", order.amount_paise, f"Replayed UTR {cleaned_utr} on {order.ref} ({result})", ts)
        elif result == "WRONG_AMOUNT" and credit is not None and credit.amount_paise < order.amount_paise:
            record_fraud(conn, "SHORT_PAY", order.amount_paise - credit.amount_paise, f"Short-pay UTR {cleaned_utr} on {order.ref}", ts)

        conn.execute(
            "INSERT INTO checks(order_id, utr, result, at) VALUES (?, ?, ?, ?)",
            (order.id, cleaned_utr, result, ts),
        )
        log_audit(conn, "CHECK", f"{order.ref} checked UTR {cleaned_utr} -> {result}", ts)
        state = build_state(conn, ts)

    await broadcast_state(state)
    updated_order = next(o for o in state["orders"] if o["id"] == req.order_id)
    return {"result": result, "order": updated_order, "shield": state["shield"]}


@app.post("/close")
async def close_order_endpoint(req: CloseReq):
    ts = now_ts()
    with db_tx() as conn:
        run_expiry_if_needed(conn, ts)
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (req.order_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Order not found")
        order = Order(**dict(row))
        try:
            close_order(order)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        save_order(conn, order)
        log_audit(conn, "ORDER_CLOSED", f"{order.ref} closed manually", ts)
        state = build_state(conn, ts)

    await broadcast_state(state)
    return {"status": "CLOSED", "order_id": req.order_id}


@app.post("/feed-status")
async def set_feed_status(req: FeedStatusReq):
    ts = now_ts()
    with db_tx() as conn:
        currently_up = get_meta(conn, "feed_up", "1") == "1"

        if currently_up and not req.up:
            set_meta(conn, "feed_up", "0")
            set_meta(conn, "feed_down_since", str(ts))
            log_audit(conn, "FEED_DOWN", "Simulated bank feed paused", ts)

        elif not currently_up and req.up:
            down_raw = get_meta(conn, "feed_down_since", "")
            feed_down_since = int(down_raw) if down_raw else None
            orders = load_orders(conn)
            credits = load_credits(conn)

            paid, expired = recover_from_outage(orders, credits, ts, feed_down_since)
            for o in orders:
                save_order(conn, o)
            for c in credits:
                if c.order_id is not None:
                    save_credit(conn, c)

            set_meta(conn, "feed_up", "1")
            set_meta(conn, "feed_down_since", "")
            log_audit(
                conn,
                "FEED_UP",
                f"Recovered: {len(paid)} matched, {len(expired)} expired",
                ts,
            )

        state = build_state(conn, ts)

    await broadcast_state(state)
    return {"feed_up": state["feed_up"]}


@app.post("/demo")
async def set_demo_window(req: DemoReq):
    with db_tx() as conn:
        set_meta(conn, "window_seconds", str(req.window_seconds))
        log_audit(conn, "DEMO_WINDOW", f"Window set to {req.window_seconds}s")
        state = build_state(conn)
    await broadcast_state(state)
    return {"window_seconds": req.window_seconds}


@app.post("/reset")
async def reset_all():
    with db_tx() as conn:
        conn.execute("DELETE FROM checks")
        conn.execute("DELETE FROM credits")
        conn.execute("DELETE FROM orders")
        conn.execute("DELETE FROM audit_log")
        conn.execute("DELETE FROM fraud_events")
        set_meta(conn, "feed_up", "1")
        set_meta(conn, "feed_down_since", "")
        set_meta(conn, "next_ref_num", "1001")
        set_meta(conn, "last_feed_hmac", "ok")
        state = build_state(conn)
    await broadcast_state(state)
    return {"status": "RESET"}


@app.get("/events")
async def sse_events(request: Request):
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=20)
    subscribers.add(queue)

    async def stream():
        try:
            with db_tx() as conn:
                initial = json.dumps(build_state(conn))
            yield f"data: {initial}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            subscribers.discard(queue)

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/audit")
def get_audit():
    with db_tx() as conn:
        checks = [
            dict(r)
            for r in conn.execute("SELECT * FROM checks ORDER BY id DESC LIMIT 100").fetchall()
        ]
        events = [
            dict(r)
            for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 100").fetchall()
        ]
        fraud = [
            dict(r)
            for r in conn.execute("SELECT * FROM fraud_events ORDER BY id DESC LIMIT 100").fetchall()
        ]
    return {"checks": checks, "events": events, "fraud": fraud}


@app.get("/export.csv")
def export_csv():
    with db_tx() as conn:
        state = build_state(conn)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Type", "Ref/UTR", "Token", "Amount (INR)", "State/Late", "Paid UTR", "Reason"])
    for o in state["orders"]:
        writer.writerow(
            [
                "ORDER",
                o["ref"],
                o["cup"],
                f"{o['amount_paise'] / 100:.2f}",
                o["state"],
                o["paid_utr"] or "",
                o["reason"] or "",
            ]
        )
    for c in state["unmatched"]:
        writer.writerow(
            [
                "UNMATCHED_CREDIT",
                c["utr"],
                "",
                f"{c['amount_paise'] / 100:.2f}",
                "LATE" if c["late"] else "UNMATCHED",
                "",
                f"ref={c['order_ref'] or 'STALL_QR'}",
            ]
        )
    return PlainTextResponse(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=glass-shield-tally.csv"},
    )


@app.get("/")
def root_page():
    counter = BASE_DIR / "counter.html"
    if counter.exists():
        return FileResponse(counter)
    return {"message": "Glass Shield backend running. Open /arena.html or drop in counter.html."}


@app.get("/{filename}")
def serve_static_file(filename: str):
    allowed_ext = {".html", ".js", ".css", ".png", ".svg", ".ico"}
    target = (BASE_DIR / filename).resolve()
    if target.parent == BASE_DIR and target.suffix in allowed_ext and target.exists():
        return FileResponse(target)
    raise HTTPException(status_code=404, detail="Not found")