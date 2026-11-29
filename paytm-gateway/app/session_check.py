"""'App session' checker — uses the same login your Paytm Business Android app uses.

You capture ONE request the Paytm Business app makes when you open the payments /
transactions list (with HTTP Toolkit, HttpCanary, PCAPdroid, etc.), "Copy as cURL",
and paste it in Settings. The app's login token inside it stays valid as long as the
app stays logged in, so the server can replay that request and read your payments.

One request per cycle covers ALL open orders. An order is paid when a transaction
object in the response contains our order ID (UPI `tr`) and the right amount.

Placeholders you can put in the pasted cURL (useful when the request has dates):
  {today}       2026-11-29          {today_dmy}   29-11-2026
  {start_ms}    today 00:00 IST in milliseconds  {now_ms}  current time in milliseconds
  {yesterday}   2026-11-28
"""
from __future__ import annotations

import asyncio
import gzip
import json
import re
import shlex
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from . import config

health = {"ok": None, "message": "Not set up", "at": None, "found": 0}
_lock = asyncio.Lock()
_last_run = 0.0
_last_result: tuple = (None, None)

SUCCESS_WORDS = ("SUCCESS", "TXN_SUCCESS", "COMPLETED", "COMPLETE", "PAID", "CREDIT", "SETTLED", "CAPTURED", "RECEIVED")
FAIL_WORDS = ("FAIL", "FAILED", "FAILURE", "DECLINED", "REFUND", "REVERSED", "PENDING", "CANCEL")
AMOUNT_KEYS = re.compile(r"(amount|amt|txnamount|value)$", re.I)
UTR_KEYS = re.compile(r"(rrn|utr|banktxnid|bankrefno|bankreferenceno|referenceno|refno|upirefno)", re.I)
TXN_KEYS = re.compile(r"(txnid|transactionid|paytmtxnid|walletsystemtxnid)$", re.I)
STATUS_KEYS = re.compile(r"(status|state|txnstatus)$", re.I)


# ---------------------------------------------------------------- cURL parsing
def parse_curl(text: str) -> dict:
    text = (text or "").strip()
    if not text:
        raise ValueError("Empty")
    text = text.replace("\\\r\n", " ").replace("\\\n", " ").replace("^\n", " ")
    try:
        parts = shlex.split(text)
    except ValueError as e:
        raise ValueError(f"Can't read this cURL: {e}")
    if not parts or parts[0] != "curl":
        raise ValueError("It must start with: curl")
    method, url, headers, data = None, None, {}, None
    i = 1
    while i < len(parts):
        p = parts[i]
        nxt = parts[i + 1] if i + 1 < len(parts) else None
        if p in ("-X", "--request"):
            method = (nxt or "GET").upper(); i += 2; continue
        if p in ("-H", "--header"):
            if nxt and ":" in nxt:
                k, v = nxt.split(":", 1)
                headers[k.strip()] = v.strip()
            i += 2; continue
        if p in ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii"):
            data = (data + "&" if data else "") + (nxt or ""); i += 2; continue
        if p in ("-b", "--cookie"):
            headers["Cookie"] = nxt or ""; i += 2; continue
        if p in ("-A", "--user-agent"):
            headers["User-Agent"] = nxt or ""; i += 2; continue
        if p == "--url":
            url = nxt; i += 2; continue
        if p.startswith("http://") or p.startswith("https://"):
            url = p
        i += 1
    if not url:
        raise ValueError("No URL found in the cURL")
    # let urllib handle encoding ourselves; brotli isn't supported
    for k in list(headers):
        if k.lower() in ("accept-encoding", "content-length", "host"):
            headers.pop(k)
    headers["Accept-Encoding"] = "gzip, deflate"
    return {"method": method or ("POST" if data is not None else "GET"), "url": url,
            "headers": headers, "data": data}


def _fill(s: Optional[str]) -> Optional[str]:
    if s is None:
        return None
    tz = timezone(timedelta(minutes=config.TIMEZONE_OFFSET_MIN))
    now = datetime.now(tz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rep = {"{today}": now.strftime("%Y-%m-%d"), "{today_dmy}": now.strftime("%d-%m-%Y"),
           "{yesterday}": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
           "{start_ms}": str(int(start.timestamp() * 1000)), "{now_ms}": str(int(now.timestamp() * 1000))}
    for k, v in rep.items():
        s = s.replace(k, v)
    return s


def _fetch_sync(req: dict) -> tuple[int, Any, str]:
    headers = {k: _fill(v) for k, v in req["headers"].items()}
    body = _fill(req.get("data"))
    r = urllib.request.Request(_fill(req["url"]), data=body.encode() if body is not None else None,
                               headers=headers, method=req["method"])
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            code, raw, enc = resp.status, resp.read(), resp.headers.get("Content-Encoding", "")
    except urllib.error.HTTPError as e:
        code, raw, enc = e.code, e.read(), e.headers.get("Content-Encoding", "") if e.headers else ""
    if "gzip" in enc:
        raw = gzip.decompress(raw)
    elif "deflate" in enc:
        raw = zlib.decompress(raw)
    text = raw.decode("utf-8", "replace")
    try:
        return code, json.loads(text), text
    except ValueError:
        return code, None, text


# ---------------------------------------------------------------- matching
def _num(v) -> Optional[float]:
    try:
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str) and re.fullmatch(r"\s*[₹]?\s*[0-9][0-9,]*(\.[0-9]+)?\s*", v):
            return float(v.replace("₹", "").replace(",", "").strip())
    except ValueError:
        pass
    return None


def _scalars(d: dict) -> dict:
    return {k: v for k, v in d.items() if not isinstance(v, (dict, list))}


def _flat(d: dict, depth: int = 0) -> dict:
    """Scalars of a dict plus scalars of its direct child dicts (txn objects are often nested once)."""
    out = dict(_scalars(d))
    if depth == 0:
        for k, v in d.items():
            if isinstance(v, dict):
                for k2, v2 in _scalars(v).items():
                    out.setdefault(f"{k2}", v2)
    return out


def _txn_info(d: dict) -> dict:
    f = _flat(d)
    amount = utr = txn = status = None
    for k, v in f.items():
        kl = k.lower()
        if amount is None and AMOUNT_KEYS.search(kl) and "fee" not in kl and "tax" not in kl:
            amount = _num(v)
        if utr is None and UTR_KEYS.search(kl) and v:
            utr = str(v)[:40]
        if txn is None and TXN_KEYS.search(kl) and v:
            txn = str(v)[:60]
        if status is None and STATUS_KEYS.search(kl) and isinstance(v, str):
            status = v
    return {"amount": amount, "utr": utr, "txn_id": txn, "status": status}


def _is_success(status: Optional[str]) -> bool:
    if not status:
        return True  # transaction lists often only include successful payments
    s = status.upper()
    if any(w in s for w in FAIL_WORDS) and "SUCCESS" not in s:
        return False
    return any(w in s for w in SUCCESS_WORDS) or s in ("S", "01", "1")


def find_order(data: Any, order_id: str) -> Optional[dict]:
    """Smallest JSON object that mentions order_id and has an amount."""
    best = None

    def walk(node):
        nonlocal best
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
            if best is None:
                s = json.dumps(node, ensure_ascii=False)
                if order_id in s and len(s) < 6000:
                    info = _txn_info(node)
                    if info["amount"] is not None:
                        best = info
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return best


def count_txn_like(data: Any) -> int:
    n = 0

    def walk(node):
        nonlocal n
        if isinstance(node, dict):
            if _txn_info(node)["amount"] is not None:
                n += 1
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return n


# ---------------------------------------------------------------- public
async def fetch(curl_text: str) -> tuple[Optional[Any], str]:
    """Returns (json_data or None, message). Updates health."""
    try:
        req = parse_curl(curl_text)
    except ValueError as e:
        _set(False, f"cURL problem: {e}")
        return None, health["message"]
    try:
        code, data, text = await asyncio.to_thread(_fetch_sync, req)
    except Exception as e:
        _set(False, f"Network error: {e.__class__.__name__}")
        return None, health["message"]
    if code in (401, 403, 410):
        _set(False, f"HTTP {code}: app login expired — capture a fresh cURL from the Paytm Business app")
        return None, health["message"]
    if code >= 400:
        _set(False, f"HTTP {code}: {text[:120]}")
        return None, health["message"]
    if data is None:
        _set(False, "Paytm replied with non-JSON (login page?) — capture a fresh cURL")
        return None, health["message"]
    low = json.dumps(data)[:3000].lower()
    if any(w in low for w in ("session expired", "invalid token", "unauthori", "token expired", "login again")):
        _set(False, "Paytm says the login expired — capture a fresh cURL from the app")
        return None, health["message"]
    n = count_txn_like(data)
    health["found"] = n
    _set(True, f"Working · {n} payment entries visible")
    return data, health["message"]


def _set(ok: bool, msg: str):
    health.update(ok=ok, message=msg, at=datetime.now(timezone.utc))


async def fetch_throttled(curl_text: str, min_gap: float = 4.0):
    """Shared by the worker and the payment page so Paytm isn't hit too often."""
    global _last_run, _last_result
    async with _lock:
        if time.monotonic() - _last_run < min_gap:
            return _last_result
        _last_result = await fetch(curl_text)
        _last_run = time.monotonic()
        return _last_result
