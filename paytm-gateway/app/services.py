"""Order logic: create, verify with Paytm, mark paid, webhooks, background worker."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import config, paytm, security, session_check, upi
from .store import BaseStore, utcnow

log = logging.getLogger("gateway")

WEBHOOK_BACKOFF = [5, 15, 60, 300, 900, 1800, 3600, 3600]   # seconds between retries


class OrderError(Exception):
    pass


def ist(dt: Optional[datetime]) -> Optional[datetime]:
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone(timedelta(minutes=config.TIMEZONE_OFFSET_MIN)))


def public_order(o: dict, base_url: str) -> dict:
    """Shape returned by the API."""
    return {
        "order_id": o["order_id"],
        "status": o["status"],
        "amount": o["amount"],
        "base_amount": o.get("base_amount", o["amount"]),
        "customer_ref": o.get("customer_ref"),
        "note": o.get("note"),
        "meta": o.get("meta") or {},
        "utr": o.get("utr"),
        "txn_id": o.get("txn_id"),
        "paid_via": o.get("paid_via"),
        "upi_link": o["upi_link"],
        "payment_page": f"{base_url}/pay/{o['order_id']}",
        "qr_image": f"{base_url}/qr/{o['order_id']}.png",
        "created_at": o["created_at"].isoformat(),
        "expires_at": o["expires_at"].isoformat(),
        "paid_at": o["paid_at"].isoformat() if o.get("paid_at") else None,
    }


async def _unique_amount(store: BaseStore, base: float, now: datetime) -> float:
    """Add 0.01–0.99 so two open orders never share the same amount."""
    for _ in range(30):
        amt = round(base + random.randint(1, 99) / 100, 2)
        if not await store.pending_with_amount(amt, now):
            return amt
    raise OrderError("Too many open orders for this amount, try again shortly")


async def create_order(store: BaseStore, *, amount, customer_ref=None, note=None, meta=None,
                       webhook_url=None, redirect_url=None, key_id=None) -> dict:
    settings = await store.get_settings()
    if not settings.get("gateway_enabled", True):
        raise OrderError("Gateway is turned off")
    if not settings.get("upi_id"):
        raise OrderError("Paytm UPI ID is not set in Settings")
    try:
        base = round(float(amount), 2)
    except (TypeError, ValueError):
        raise OrderError("amount must be a number")
    if not (config.MIN_AMOUNT <= base <= config.MAX_AMOUNT):
        raise OrderError(f"amount must be between {config.MIN_AMOUNT} and {config.MAX_AMOUNT}")
    for url, name in ((webhook_url, "webhook_url"), (redirect_url, "redirect_url")):
        if url and not re.match(r"^https?://", str(url)):
            raise OrderError(f"{name} must start with http:// or https://")
    if meta is not None and not isinstance(meta, dict):
        raise OrderError("meta must be an object")
    if meta and len(json.dumps(meta)) > 2000:
        raise OrderError("meta is too large (max 2000 chars)")

    now = utcnow()
    final_amount = await _unique_amount(store, base, now) if settings.get("unique_amount") else base
    expiry = int(settings.get("order_expiry_minutes") or config.ORDER_EXPIRY_MINUTES)
    for _ in range(5):
        order_id = upi.new_order_id()
        if not await store.get_order(order_id):
            break
    expires_at = now + timedelta(minutes=expiry)
    order = {
        "order_id": order_id,
        "status": "pending",
        "amount": final_amount,
        "base_amount": base,
        "customer_ref": (str(customer_ref)[:100] if customer_ref is not None else None),
        "note": (str(note)[:200] if note else None),
        "meta": meta or {},
        "webhook_url": webhook_url or None,
        "redirect_url": redirect_url or None,
        "key_id": key_id,
        "upi_id": settings["upi_id"],
        "upi_link": upi.upi_link(settings["upi_id"], settings.get("payee_name") or "Store", final_amount, order_id),
        "created_at": now,
        "expires_at": expires_at,
        "late_check_until": expires_at + timedelta(minutes=config.LATE_CHECK_MINUTES),
        "checks": 0,
        "last_check_msg": None,
        "webhook_state": "none",
        "webhook_attempts": 0,
        "log": [{"at": now, "msg": f"Order created for ₹{final_amount:.2f}"}],
    }
    await store.insert_order(order)
    return order


async def mark_paid(store: BaseStore, order: dict, *, utr=None, txn_id=None, paid_amount=None,
                    via: str, by: str = "system") -> bool:
    """Atomically move an order to paid. Returns False if it was already handled."""
    now = utcnow()
    if paid_amount is not None and abs(float(paid_amount) - float(order["amount"])) > 0.001:
        ok = await store.update_order(order["order_id"], {
            "status": "review", "utr": utr, "txn_id": txn_id, "paid_amount": paid_amount,
            "paid_via": via, "review_reason": f"Amount mismatch: paid ₹{paid_amount}, expected ₹{order['amount']}",
        }, only_if_status=["pending", "expired"])
        if ok:
            await store.push_order_log(order["order_id"], {
                "at": now, "msg": f"Amount mismatch (paid ₹{paid_amount}) — needs manual review"})
        return False
    values = {
        "status": "paid", "paid_at": now, "utr": utr, "txn_id": txn_id,
        "paid_amount": paid_amount if paid_amount is not None else order["amount"],
        "paid_via": via,
        "webhook_state": "pending" if order.get("webhook_url") else "none",
        "webhook_next_at": now, "webhook_attempts": 0,
    }
    ok = await store.update_order(order["order_id"], values, only_if_status=["pending", "expired", "review"])
    if ok:
        await store.push_order_log(order["order_id"], {
            "at": now, "msg": f"PAID via {via} by {by}" + (f" · UTR {utr}" if utr else "")})
        log.info("Order %s paid via %s", order["order_id"], via)
    return ok


def _uses_mid(settings) -> bool:
    return settings.get("check_mode", "mid") in ("mid", "both") and bool(settings.get("mid") or config.PAYTM_MOCK)


def _uses_session(settings) -> bool:
    return settings.get("check_mode", "mid") in ("session", "both") and bool(settings.get("session_curl"))


async def check_via_session(store: BaseStore, orders: list, settings: dict) -> None:
    """One Paytm Business app request, matched against all open orders."""
    data, msg = await session_check.fetch_throttled(settings["session_curl"])
    if data is None:
        return
    for o in orders:
        if o["status"] not in ("pending", "expired"):
            continue
        info = session_check.find_order(data, o["order_id"])
        if info and session_check._is_success(info["status"]):
            await mark_paid(store, o, utr=info["utr"], txn_id=info["txn_id"], paid_amount=info["amount"],
                            via="paytm-app")


async def _expire(store: BaseStore, order: dict) -> None:
    now = utcnow()
    if order["status"] == "pending" and now > order["expires_at"]:
        if await store.update_order(order["order_id"], {"status": "expired"}, only_if_status=["pending"]):
            await store.push_order_log(order["order_id"], {"at": now, "msg": "Expired (no payment found)"})


async def verify_order(store: BaseStore, order: dict, skip_session: bool = False) -> dict:
    """Ask Paytm about one order and update it. Returns the fresh order."""
    if order["status"] not in ("pending", "expired"):
        return order
    settings = await store.get_settings()
    msgs = []
    if _uses_session(settings) and not skip_session:
        await check_via_session(store, [order], settings)
        fresh = await store.get_order(order["order_id"])
        msgs.append("app: " + session_check.health["message"])
        if fresh["status"] not in ("pending", "expired"):
            return fresh
    if _uses_mid(settings):
        res = await paytm.check_order(settings.get("mid", ""), order["order_id"])
        msgs.append(f"mid: {res.state} {res.message}")
        if res.state == "paid":
            await mark_paid(store, order, utr=res.utr, txn_id=res.txn_id, paid_amount=res.amount, via="paytm")
    elif skip_session:
        msgs.append("app: " + session_check.health["message"])
    await store.update_order(order["order_id"], {
        "checks": order.get("checks", 0) + 1, "last_check_at": utcnow(),
        "last_check_msg": (" | ".join(msgs) or "no check method set up")[:200]})
    fresh = await store.get_order(order["order_id"])
    await _expire(store, fresh)
    return await store.get_order(order["order_id"])


# ------------------------------------------------------------ notification fallback
AMOUNT_RX = re.compile(r"(?:₹|rs\.?|inr)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.I)
UTR_RX = re.compile(r"\b(\d{12})\b")


async def handle_notification(store: BaseStore, text: str, amount=None, utr=None) -> dict:
    """Match a 'payment received' notification forwarded from your phone to an open order."""
    text = (text or "").strip()
    if amount is None:
        m = AMOUNT_RX.search(text)
        if not m:
            return {"matched": False, "reason": "no amount found in text"}
        amount = m.group(1).replace(",", "")
    try:
        amount = round(float(amount), 2)
    except ValueError:
        return {"matched": False, "reason": "bad amount"}
    if not utr:
        m = UTR_RX.search(text)
        utr = m.group(1) if m else None
    event_hash = hashlib.sha256(f"{utr or ''}|{amount}|{text}".encode()).hexdigest()
    if not await store.mark_event_seen(event_hash):
        return {"matched": False, "reason": "duplicate notification"}
    candidates = await store.pending_with_amount(amount, utcnow())
    if len(candidates) == 0:
        return {"matched": False, "reason": f"no open order for ₹{amount:.2f}"}
    if len(candidates) > 1:
        for c in candidates:
            await store.push_order_log(c["order_id"], {
                "at": utcnow(), "msg": f"Notification for ₹{amount:.2f} matched {len(candidates)} orders — not auto-approved"})
        return {"matched": False, "reason": "more than one open order has this amount (turn on Unique amount)"}
    order = candidates[0]
    ok = await mark_paid(store, order, utr=utr, paid_amount=amount, via="notification")
    return {"matched": ok, "order_id": order["order_id"]}


# ------------------------------------------------------------ webhooks
def _post_sync(url: str, body: bytes, headers: dict) -> int:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def webhook_payload(order: dict) -> dict:
    return {
        "event": "order.paid",
        "order_id": order["order_id"],
        "status": order["status"],
        "amount": order["amount"],
        "base_amount": order.get("base_amount", order["amount"]),
        "utr": order.get("utr"),
        "txn_id": order.get("txn_id"),
        "paid_via": order.get("paid_via"),
        "customer_ref": order.get("customer_ref"),
        "meta": order.get("meta") or {},
        "paid_at": order["paid_at"].isoformat() if order.get("paid_at") else None,
    }


async def send_webhook(store: BaseStore, order: dict) -> bool:
    key = await store.get_key(order["key_id"]) if order.get("key_id") else None
    secret = key["webhook_secret"] if key else ""
    body = json.dumps(webhook_payload(order), separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "PaytmGateway/1.0",
               "X-Event": "order.paid", "X-Signature": security.sign(secret, body) if secret else ""}
    code = await asyncio.to_thread(_post_sync, order["webhook_url"], body, headers)
    attempts = order.get("webhook_attempts", 0) + 1
    now = utcnow()
    if 200 <= code < 300:
        await store.update_order(order["order_id"], {"webhook_state": "delivered", "webhook_attempts": attempts,
                                                      "webhook_last_code": code})
        await store.push_order_log(order["order_id"], {"at": now, "msg": f"Webhook delivered (HTTP {code})"})
        return True
    if attempts >= len(WEBHOOK_BACKOFF):
        await store.update_order(order["order_id"], {"webhook_state": "failed", "webhook_attempts": attempts,
                                                      "webhook_last_code": code})
        await store.push_order_log(order["order_id"], {"at": now, "msg": f"Webhook gave up after {attempts} tries"})
    else:
        await store.update_order(order["order_id"], {
            "webhook_attempts": attempts, "webhook_last_code": code,
            "webhook_next_at": now + timedelta(seconds=WEBHOOK_BACKOFF[attempts - 1])})
        await store.push_order_log(order["order_id"], {"at": now, "msg": f"Webhook failed (HTTP {code or 'no response'}), will retry"})
    return False


# ------------------------------------------------------------ worker
async def worker(store: BaseStore, stop: asyncio.Event) -> None:
    sem = asyncio.Semaphore(5)

    async def one(o):
        async with sem:
            try:
                await verify_order(store, o, skip_session=True)
            except Exception:
                log.exception("verify failed for %s", o.get("order_id"))

    while not stop.is_set():
        try:
            settings = await store.get_settings()
            now = utcnow()
            orders = await store.orders_to_check(now)
            if orders and _uses_session(settings):
                await check_via_session(store, orders, settings)
                orders = [o for o in [await store.get_order(x["order_id"]) for x in orders]
                          if o and o["status"] in ("pending", "expired")]
            if orders:
                await asyncio.gather(*(one(o) for o in orders))
            for o in await store.webhooks_due(utcnow()):
                try:
                    await send_webhook(store, o)
                except Exception:
                    log.exception("webhook failed for %s", o.get("order_id"))
        except Exception:
            log.exception("worker loop error")
        try:
            await asyncio.wait_for(stop.wait(), timeout=config.POLL_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass


# ------------------------------------------------------------ stats
async def stats(store: BaseStore) -> dict:
    tz = timezone(timedelta(minutes=config.TIMEZONE_OFFSET_MIN))
    now_local = datetime.now(tz)
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    week_start = today_start - timedelta(days=6)
    rows = await store.orders_since(week_start)
    out = {"today_amount": 0.0, "today_paid": 0, "today_orders": 0, "week_amount": 0.0, "week_paid": 0,
           "pending": await store.count_orders("pending"), "review": await store.count_orders("review"),
           "days": []}
    by_day: dict[str, float] = {}
    for i in range(7):
        d = (today_start + timedelta(days=i - 6)).astimezone(tz).strftime("%d %b")
        by_day[d] = 0.0
    for r in rows:
        created = r["created_at"] if r["created_at"].tzinfo else r["created_at"].replace(tzinfo=timezone.utc)
        if created >= today_start:
            out["today_orders"] += 1
        if r["status"] == "paid":
            paid_at = r.get("paid_at") or created
            if paid_at.tzinfo is None:
                paid_at = paid_at.replace(tzinfo=timezone.utc)
            out["week_amount"] += r["amount"]
            out["week_paid"] += 1
            key = paid_at.astimezone(tz).strftime("%d %b")
            if key in by_day:
                by_day[key] += r["amount"]
            if paid_at >= today_start:
                out["today_amount"] += r["amount"]
                out["today_paid"] += 1
    out["today_rate"] = round(100 * out["today_paid"] / out["today_orders"]) if out["today_orders"] else 0
    mx = max(by_day.values()) or 1
    out["days"] = [{"label": k, "amount": v, "pct": round(100 * v / mx)} for k, v in by_day.items()]
    return out
