from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

VALID_STATES = {"WAITING", "PAID", "NOT_RECEIVED", "CLOSED"}


@dataclass
class Order:
    id: int
    ref: str
    cup: int
    amount_paise: int
    created_at: int
    expires_at: int
    state: str = "WAITING"
    claimed_utr: Optional[str] = None
    paid_utr: Optional[str] = None
    reason: Optional[str] = None


@dataclass
class Credit:
    utr: str
    order_ref: Optional[str]
    amount_paise: int
    received_at: int
    order_id: Optional[int] = None


def format_rupees(paise: int) -> str:
    if paise % 100 == 0:
        return f"₹{paise // 100}"
    return f"₹{paise / 100:.2f}"


def format_mismatch_reason(received_paise: int, due_paise: int) -> str:
    return f"{format_rupees(received_paise)} received, {format_rupees(due_paise)} due"


def validate_new_order(cup: int, amount_paise: int, existing_orders: list[Order]) -> None:
    """Rule 10: One WAITING order per cup (cups 1 to 6) and positive integer paise."""
    if not (1 <= cup <= 6):
        raise ValueError("Cup must be between 1 and 6")
    if amount_paise <= 0:
        raise ValueError("Amount must be greater than 0 paise")
    for order in existing_orders:
        if order.cup == cup and order.state == "WAITING":
            raise ValueError(f"Cup {cup} already has a WAITING order ({order.ref})")


def match_credit_auto(credit: Credit, orders: list[Order]) -> tuple[Optional[Order], str]:
    """
    Rules 1, 2, 4, 7:
    Auto-match an unused credit to a WAITING order with the exact ref, exact amount,
    and created_at <= received_at <= expires_at. Short/extra amounts leave WAITING with a reason.
    """
    if credit.order_id is not None:
        return None, "ALREADY_USED"
    if not credit.order_ref:
        return None, "NO_REF"

    target = next(
        (o for o in orders if o.state == "WAITING" and o.ref == credit.order_ref),
        None,
    )
    if target is None:
        return None, "NO_WAITING_ORDER"

    if not (target.created_at <= credit.received_at <= target.expires_at):
        return None, "OUTSIDE_WINDOW"

    if credit.amount_paise != target.amount_paise:
        target.reason = format_mismatch_reason(credit.amount_paise, target.amount_paise)
        return target, "WRONG_AMOUNT"

    target.state = "PAID"
    target.paid_utr = credit.utr
    target.reason = f"Auto-matched via {credit.utr}"
    credit.order_id = target.id
    return target, "PAID"


def check_reference(order: Order, credit: Optional[Credit], utr: str) -> str:
    """
    Rules 1, 3, 4, 5, 6, 7:
    Verify a typed UTR against an order.
    Returns one of: PAID, ALREADY_USED, NOT_FOUND, WRONG_AMOUNT, OTHER_ORDER, TOO_OLD.
    """
    cleaned_utr = utr.strip()

    if credit is None:
        if order.state in ("WAITING", "NOT_RECEIVED"):
            order.claimed_utr = cleaned_utr
            order.reason = f"Claimed {cleaned_utr}, not in feed"
        return "NOT_FOUND"

    if credit.order_id is not None:
        return "ALREADY_USED"

    if credit.order_ref and credit.order_ref != order.ref:
        return "OTHER_ORDER"

    if credit.amount_paise != order.amount_paise:
        if order.state == "WAITING":
            order.reason = format_mismatch_reason(credit.amount_paise, order.amount_paise)
        return "WRONG_AMOUNT"

    if credit.received_at < (order.created_at - 60) or credit.received_at > order.expires_at:
        return "TOO_OLD"

    if order.state not in ("WAITING", "NOT_RECEIVED"):
        return "ALREADY_USED"

    order.state = "PAID"
    order.paid_utr = credit.utr
    order.reason = f"Verified reference {credit.utr}"
    credit.order_id = order.id
    return "PAID"


def match_incoming_credit(
    credit: Credit,
    orders: list[Order],
    feed_up: bool,
) -> tuple[Optional[Order], str]:
    """
    Rules 2, 6, 7, 11:
    Match a newly stored credit if the feed is up.
    Tries auto-match by order_ref first, then deferred claimed_utr match (Rule 6).
    """
    if not feed_up:
        return None, "FEED_DOWN"

    matched_order, status = match_credit_auto(credit, orders)
    if status in ("PAID", "WRONG_AMOUNT"):
        return matched_order, status

    claimed_order = next(
        (o for o in orders if o.state == "WAITING" and o.claimed_utr == credit.utr),
        None,
    )
    if claimed_order is not None:
        result = check_reference(claimed_order, credit, credit.utr)
        return claimed_order, result

    return None, "UNMATCHED"


def expire_orders(orders: list[Order], now: int, feed_up: bool) -> list[Order]:
    """
    Rules 8 & 11:
    Past expires_at (strictly now > expires_at), WAITING becomes NOT_RECEIVED.
    Paused when feed_up is False.
    """
    if not feed_up:
        return []

    expired: list[Order] = []
    for order in orders:
        if order.state == "WAITING" and now > order.expires_at:
            order.state = "NOT_RECEIVED"
            if not order.reason:
                order.reason = "No matching payment in window"
            expired.append(order)
    return expired


def recover_from_outage(
    orders: list[Order],
    credits: list[Credit],
    now: int,
    feed_down_since: Optional[int],
) -> tuple[list[Order], list[Order]]:
    """
    Rule 11:
    When feed recovers, extend WAITING deadlines by outage duration (true pause),
    match queued credits FIRST, then expire.
    """
    if feed_down_since is not None and now > feed_down_since:
        downtime = now - feed_down_since
        for order in orders:
            if order.state == "WAITING":
                order.expires_at += downtime

    paid_orders: list[Order] = []
    unmatched_credits = sorted(
        (c for c in credits if c.order_id is None),
        key=lambda c: c.received_at,
    )
    for credit in unmatched_credits:
        order, status = match_incoming_credit(credit, orders, feed_up=True)
        if status == "PAID" and order is not None:
            paid_orders.append(order)

    expired_orders = expire_orders(orders, now, feed_up=True)
    return paid_orders, expired_orders


def close_order(order: Order) -> Order:
    """Rule 9: Only a WAITING order can be CLOSED (cash or wrong tap)."""
    if order.state != "WAITING":
        raise ValueError(f"Only WAITING orders can be closed (current: {order.state})")
    order.state = "CLOSED"
    order.reason = "Closed (cash or wrong tap)"
    return order


def compute_seconds_left(
    order: Order,
    now: int,
    feed_up: bool,
    feed_down_since: Optional[int],
) -> int:
    if order.state != "WAITING":
        return 0
    effective_now = feed_down_since if (not feed_up and feed_down_since is not None) else now
    return max(0, order.expires_at - effective_now)


def is_credit_late(credit: Credit, orders_by_ref: dict[str, Order]) -> bool:
    if credit.order_id is not None:
        return False
    if credit.order_ref and credit.order_ref in orders_by_ref:
        order = orders_by_ref[credit.order_ref]
        return order.state == "NOT_RECEIVED" or credit.received_at > order.expires_at
    return False