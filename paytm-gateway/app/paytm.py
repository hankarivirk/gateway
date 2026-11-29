"""Paytm merchant transaction status check using your MID.

The QR / UPI link puts our order_id in the `tr` field. When the customer pays to your
Paytm merchant UPI ID, Paytm records that `tr` as the ORDERID, so we can look it up
with your MID.

Paytm can change or restrict this endpoint at any time. Every result is reported to the
dashboard's "Paytm API" health box so you notice immediately if it stops working.
"""
from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from . import config

USER_AGENT = ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36")


@dataclass
class CheckResult:
    state: str                      # "paid" | "pending" | "failed" | "error"
    amount: Optional[float] = None
    utr: Optional[str] = None       # bank reference (BANKTXNID)
    txn_id: Optional[str] = None
    message: str = ""
    http_status: Optional[int] = None
    raw: dict = field(default_factory=dict)


# last result, shown on the dashboard
health = {"ok": None, "message": "Not checked yet", "at": None, "http_status": None}


def _record_health(res: CheckResult) -> None:
    health["at"] = datetime.now(timezone.utc)
    health["http_status"] = res.http_status
    if res.state == "error":
        health["ok"] = False
        health["message"] = res.message
    else:
        health["ok"] = True
        health["message"] = "Working"


def _parse(data: dict, http_status: int) -> CheckResult:
    status = str(data.get("STATUS", "")).upper()
    code = str(data.get("RESPCODE", ""))
    msg = str(data.get("RESPMSG", ""))
    amount = None
    try:
        if data.get("TXNAMOUNT") not in (None, ""):
            amount = round(float(data["TXNAMOUNT"]), 2)
    except (TypeError, ValueError):
        pass
    common = dict(amount=amount, utr=data.get("BANKTXNID") or None, txn_id=data.get("TXNID") or None,
                  message=msg, http_status=http_status, raw=data)
    if status == "TXN_SUCCESS":
        return CheckResult("paid", **common)
    if status in ("PENDING", "") or code in ("334", "400", "402", "810"):
        # 334 = order not found yet (customer hasn't paid) -> keep waiting
        return CheckResult("pending", **common)
    if status == "TXN_FAILURE":
        # A failed attempt doesn't end the order; the customer can retry with the same QR.
        return CheckResult("failed", **common)
    return CheckResult("pending", **common)


def _check_sync(mid: str, order_id: str) -> CheckResult:
    payload = json.dumps({"MID": mid, "ORDERID": order_id}, separators=(",", ":"))
    first = _request(payload, "POST")
    # some setups only answer the GET form; try it if POST didn't give a usable answer
    if first.state == "error" and first.http_status not in (401, 403):
        second = _request(payload, "GET")
        if second.state != "error":
            return second
    return first


def _request(payload: str, method: str) -> CheckResult:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    url = config.PAYTM_STATUS_URL
    body = None
    if method == "POST":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode({"JsonData": payload}).encode()
    else:
        url = url + "?" + urllib.parse.urlencode({"JsonData": payload})
    try:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=15) as resp:
            code = resp.status
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        hint = " (Paytm blocked the request: MID-only check may be disabled for this account/IP)" \
            if e.code in (401, 403) else ""
        return CheckResult("error", message=f"HTTP {e.code}{hint}", http_status=e.code)
    except Exception as e:  # network errors, timeouts
        return CheckResult("error", message=f"Network error: {e.__class__.__name__}: {e}")
    try:
        data = json.loads(text)
    except ValueError:
        return CheckResult("error", message="Paytm returned a non-JSON response", http_status=code,
                           raw={"body": text[:500]})
    if not isinstance(data, dict):
        return CheckResult("error", message="Unexpected Paytm response", http_status=code)
    return _parse(data, code)


# ---- mock for local testing: orders whose note contains "mockpaid" get paid
_mock_paid: dict[str, float] = {}


def mock_mark_paid(order_id: str, amount: float) -> None:
    _mock_paid[order_id] = amount


async def check_order(mid: str, order_id: str) -> CheckResult:
    if config.PAYTM_MOCK:
        if order_id in _mock_paid:
            res = CheckResult("paid", amount=_mock_paid[order_id], utr="MOCK" + order_id[-8:],
                              txn_id="T" + order_id[-10:], message="Txn Success", http_status=200)
        else:
            res = CheckResult("pending", message="Invalid Order Id.", http_status=200)
    elif not mid:
        res = CheckResult("error", message="Paytm MID is not set (Settings page)")
    else:
        res = await asyncio.to_thread(_check_sync, mid, order_id)
    _record_health(res)
    return res
