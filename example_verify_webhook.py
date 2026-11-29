"""How your bot should verify a webhook from the gateway.

The gateway POSTs JSON with header  X-Signature = HMAC_SHA256(webhook_secret, raw_body)
Never deliver on the webhook alone: check the signature AND re-fetch the order from the API.
"""
import hashlib
import hmac
import os

import httpx

WEBHOOK_SECRET = os.environ["GATEWAY_WEBHOOK_SECRET"]   # whsec_... from the API Keys page
GATEWAY_URL = os.environ["GATEWAY_URL"].rstrip("/")
API_KEY = os.environ["GATEWAY_API_KEY"]


def signature_ok(raw_body: bytes, header_sig: str) -> bool:
    expected = hmac.new(WEBHOOK_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header_sig or "")


async def confirm_paid(order_id: str) -> dict | None:
    async with httpx.AsyncClient(timeout=15) as http:
        r = await http.get(f"{GATEWAY_URL}/api/orders/{order_id}", headers={"X-API-Key": API_KEY})
    order = r.json().get("order")
    return order if order and order["status"] == "paid" else None


# Example with aiohttp:
#
# async def handler(request):
#     raw = await request.read()
#     if not signature_ok(raw, request.headers.get("X-Signature")):
#         return web.Response(status=401)
#     data = json.loads(raw)
#     order = await confirm_paid(data["order_id"])
#     if order:
#         ...deliver once (store order_id as delivered)...
#     return web.Response(text="ok")
