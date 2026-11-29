"""Data layer. MongoStore for production, MemoryStore for local testing.

Both expose the same async methods so the rest of the app doesn't care which is used.
"""
from __future__ import annotations

import copy
import re
from datetime import datetime, timezone
from typing import Any, Optional

from . import config

ORDER_STATUSES = ("pending", "paid", "expired", "cancelled", "review")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BaseStore:
    async def init(self) -> None: ...

    # settings
    async def get_settings(self) -> dict: ...
    async def update_settings(self, values: dict) -> None: ...

    # orders
    async def insert_order(self, order: dict) -> None: ...
    async def get_order(self, order_id: str) -> Optional[dict]: ...
    async def update_order(self, order_id: str, values: dict, only_if_status: Optional[list] = None) -> bool: ...
    async def push_order_log(self, order_id: str, entry: dict) -> None: ...
    async def list_orders(self, status: Optional[str] = None, q: Optional[str] = None,
                          limit: int = 50, skip: int = 0) -> list[dict]: ...
    async def count_orders(self, status: Optional[str] = None, q: Optional[str] = None) -> int: ...
    async def orders_to_check(self, now: datetime) -> list[dict]: ...
    async def pending_with_amount(self, amount: float, now: datetime) -> list[dict]: ...
    async def orders_since(self, since: datetime) -> list[dict]: ...
    async def webhooks_due(self, now: datetime) -> list[dict]: ...

    # api keys
    async def insert_key(self, key: dict) -> None: ...
    async def find_key(self, key_hash: str) -> Optional[dict]: ...
    async def get_key(self, key_id: str) -> Optional[dict]: ...
    async def list_keys(self) -> list[dict]: ...
    async def update_key(self, key_id: str, values: dict) -> None: ...

    # dedupe for notification fallback
    async def mark_event_seen(self, event_hash: str) -> bool:
        """Return True if new, False if already seen."""


def _default_settings() -> dict:
    return {
        "_id": "main",
        "mid": config.PAYTM_MID,
        "upi_id": config.PAYTM_UPI_ID,
        "payee_name": config.PAYEE_NAME,
        "order_expiry_minutes": config.ORDER_EXPIRY_MINUTES,
        "unique_amount": config.UNIQUE_AMOUNT,
        "notify_secret": "",
        "gateway_enabled": True,
        "check_mode": "mid",        # "mid" | "session" | "both"
        "session_curl": "",
    }


# ---------------------------------------------------------------- Mongo
class MongoStore(BaseStore):
    def __init__(self, url: str, db_name: str):
        from motor.motor_asyncio import AsyncIOMotorClient

        self.client = AsyncIOMotorClient(url, tz_aware=True)
        self.db = self.client[db_name]

    async def init(self) -> None:
        o = self.db.orders
        await o.create_index("order_id", unique=True)
        await o.create_index([("status", 1), ("expires_at", 1)])
        await o.create_index([("created_at", -1)])
        await o.create_index("utr", sparse=True)
        await self.db.api_keys.create_index("key_hash", unique=True)
        await self.db.events.create_index("hash", unique=True)
        await self.db.events.create_index("created_at", expireAfterSeconds=60 * 60 * 24 * 30)
        if not await self.db.settings.find_one({"_id": "main"}):
            await self.db.settings.insert_one(_default_settings())

    async def get_settings(self) -> dict:
        s = await self.db.settings.find_one({"_id": "main"})
        base = _default_settings()
        base.update(s or {})
        return base

    async def update_settings(self, values: dict) -> None:
        await self.db.settings.update_one({"_id": "main"}, {"$set": values}, upsert=True)

    async def insert_order(self, order: dict) -> None:
        await self.db.orders.insert_one(dict(order))

    async def get_order(self, order_id: str) -> Optional[dict]:
        return await self.db.orders.find_one({"order_id": order_id}, {"_id": 0})

    async def update_order(self, order_id, values, only_if_status=None) -> bool:
        flt: dict[str, Any] = {"order_id": order_id}
        if only_if_status:
            flt["status"] = {"$in": list(only_if_status)}
        res = await self.db.orders.update_one(flt, {"$set": values})
        return res.modified_count == 1 or (res.matched_count == 1 and not only_if_status)

    async def push_order_log(self, order_id, entry) -> None:
        await self.db.orders.update_one(
            {"order_id": order_id}, {"$push": {"log": {"$each": [entry], "$slice": -50}}}
        )

    def _filter(self, status, q):
        flt: dict[str, Any] = {}
        if status:
            flt["status"] = status
        if q:
            rx = {"$regex": re.escape(q), "$options": "i"}
            flt["$or"] = [{"order_id": rx}, {"utr": rx}, {"customer_ref": rx}, {"note": rx}]
        return flt

    async def list_orders(self, status=None, q=None, limit=50, skip=0):
        cur = (self.db.orders.find(self._filter(status, q), {"_id": 0, "log": 0})
               .sort("created_at", -1).skip(skip).limit(limit))
        return await cur.to_list(length=limit)

    async def count_orders(self, status=None, q=None):
        return await self.db.orders.count_documents(self._filter(status, q))

    async def orders_to_check(self, now):
        # pending orders, plus expired ones still inside the late-check window
        cur = self.db.orders.find(
            {"$or": [{"status": "pending"},
                     {"status": "expired", "late_check_until": {"$gt": now}}]},
            {"_id": 0, "log": 0},
        ).sort("created_at", 1).limit(200)
        return await cur.to_list(length=200)

    async def pending_with_amount(self, amount, now):
        cur = self.db.orders.find(
            {"status": {"$in": ["pending", "expired"]}, "amount": amount,
             "late_check_until": {"$gt": now}},
            {"_id": 0, "log": 0},
        )
        return await cur.to_list(length=20)

    async def orders_since(self, since):
        cur = self.db.orders.find({"created_at": {"$gte": since}},
                                  {"_id": 0, "status": 1, "amount": 1, "paid_at": 1, "created_at": 1})
        return await cur.to_list(length=100000)

    async def webhooks_due(self, now):
        cur = self.db.orders.find(
            {"status": "paid", "webhook_state": "pending", "webhook_next_at": {"$lte": now}},
            {"_id": 0, "log": 0},
        ).limit(50)
        return await cur.to_list(length=50)

    async def insert_key(self, key):
        await self.db.api_keys.insert_one(dict(key))

    async def find_key(self, key_hash):
        return await self.db.api_keys.find_one({"key_hash": key_hash, "active": True}, {"_id": 0})

    async def get_key(self, key_id):
        return await self.db.api_keys.find_one({"key_id": key_id}, {"_id": 0})

    async def list_keys(self):
        return await self.db.api_keys.find({}, {"_id": 0}).sort("created_at", -1).to_list(length=200)

    async def update_key(self, key_id, values):
        await self.db.api_keys.update_one({"key_id": key_id}, {"$set": values})

    async def mark_event_seen(self, event_hash):
        from pymongo.errors import DuplicateKeyError

        try:
            await self.db.events.insert_one({"hash": event_hash, "created_at": utcnow()})
            return True
        except DuplicateKeyError:
            return False


# ---------------------------------------------------------------- Memory
class MemoryStore(BaseStore):
    """Non-persistent store for local testing. Data is lost on restart."""

    def __init__(self):
        self.settings = _default_settings()
        self.orders: dict[str, dict] = {}
        self.keys: dict[str, dict] = {}
        self.events: set[str] = set()

    async def init(self):
        pass

    async def get_settings(self):
        return copy.deepcopy(self.settings)

    async def update_settings(self, values):
        self.settings.update(values)

    async def insert_order(self, order):
        if order["order_id"] in self.orders:
            raise ValueError("duplicate order_id")
        self.orders[order["order_id"]] = copy.deepcopy(order)

    async def get_order(self, order_id):
        o = self.orders.get(order_id)
        return copy.deepcopy(o) if o else None

    async def update_order(self, order_id, values, only_if_status=None):
        o = self.orders.get(order_id)
        if not o:
            return False
        if only_if_status and o["status"] not in only_if_status:
            return False
        o.update(copy.deepcopy(values))
        return True

    async def push_order_log(self, order_id, entry):
        o = self.orders.get(order_id)
        if o:
            o.setdefault("log", []).append(entry)
            o["log"] = o["log"][-50:]

    def _match(self, o, status, q):
        if status and o["status"] != status:
            return False
        if q:
            ql = q.lower()
            hay = " ".join(str(o.get(k) or "") for k in ("order_id", "utr", "customer_ref", "note")).lower()
            return ql in hay
        return True

    async def list_orders(self, status=None, q=None, limit=50, skip=0):
        rows = [o for o in self.orders.values() if self._match(o, status, q)]
        rows.sort(key=lambda o: o["created_at"], reverse=True)
        out = []
        for o in rows[skip: skip + limit]:
            c = copy.deepcopy(o)
            c.pop("log", None)
            out.append(c)
        return out

    async def count_orders(self, status=None, q=None):
        return sum(1 for o in self.orders.values() if self._match(o, status, q))

    async def orders_to_check(self, now):
        rows = [copy.deepcopy(o) for o in self.orders.values()
                if o["status"] == "pending"
                or (o["status"] == "expired" and o.get("late_check_until") and o["late_check_until"] > now)]
        rows.sort(key=lambda o: o["created_at"])
        return rows[:200]

    async def pending_with_amount(self, amount, now):
        return [copy.deepcopy(o) for o in self.orders.values()
                if o["status"] in ("pending", "expired") and o["amount"] == amount
                and o.get("late_check_until") and o["late_check_until"] > now]

    async def orders_since(self, since):
        return [copy.deepcopy(o) for o in self.orders.values() if o["created_at"] >= since]

    async def webhooks_due(self, now):
        return [copy.deepcopy(o) for o in self.orders.values()
                if o["status"] == "paid" and o.get("webhook_state") == "pending"
                and o.get("webhook_next_at") and o["webhook_next_at"] <= now][:50]

    async def insert_key(self, key):
        self.keys[key["key_id"]] = copy.deepcopy(key)

    async def find_key(self, key_hash):
        for k in self.keys.values():
            if k["key_hash"] == key_hash and k["active"]:
                return copy.deepcopy(k)
        return None

    async def get_key(self, key_id):
        k = self.keys.get(key_id)
        return copy.deepcopy(k) if k else None

    async def list_keys(self):
        return sorted((copy.deepcopy(k) for k in self.keys.values()),
                      key=lambda k: k["created_at"], reverse=True)

    async def update_key(self, key_id, values):
        if key_id in self.keys:
            self.keys[key_id].update(values)

    async def mark_event_seen(self, event_hash):
        if event_hash in self.events:
            return False
        self.events.add(event_hash)
        return True


def make_store() -> BaseStore:
    if config.MONGO_URL:
        return MongoStore(config.MONGO_URL, config.DB_NAME)
    return MemoryStore()
