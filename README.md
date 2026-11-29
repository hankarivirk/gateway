# Paytm Gateway — your own ZapUPI (Paytm merchant only)

Your bot creates an order → customer pays a UPI QR with any app → the server checks your
Paytm merchant account by **MID** → order turns **PAID** → your bot delivers the product with the order ID.
Money goes straight to your Paytm/bank. No per-transaction fee.

## How it works
1. `POST /api/orders` creates an order like `ORD2611291430K7Q2M9XA` and a UPI link:
   `upi://pay?pa=<your paytm UPI>&am=99.00&tr=<order_id>&tn=<order_id>`
2. Customer scans the QR (or taps "Pay with UPI app" on the payment page).
3. Every 5 s the server asks Paytm `order/status` with `{MID, ORDERID}`.
   On `TXN_SUCCESS` with the right amount → **paid** (UTR saved).
4. Your bot finds out by polling `GET /api/orders/<id>`, or by a signed webhook.
5. Wrong amount → **review** (never auto-delivered). After expiry it keeps checking for 5 more
   minutes, so a late payment still gets delivered.

## Deploy on Railway
1. Upload ALL these files to the **root** of a GitHub repo — no folder. `main.py` and `requirements.txt` must be visible on the repo main page → Railway → New project → Deploy from repo.
2. Create a free MongoDB Atlas cluster and copy the connection string.
3. Railway → Variables: set `MONGO_URL`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `SECRET_KEY`
   (any long random text), `BASE_URL` (your Railway domain, with https://).
4. Open `https://your-app.up.railway.app/admin` and log in.
5. **Settings**: enter your Paytm **MID** and Paytm **merchant UPI ID** (scan your Paytm Business QR
   with a QR reader and copy the `pa=` value). Tap **Test Paytm connection**.
6. **Home → Test payment ₹1**: pay it from PhonePe/GPay and watch the page turn green.
7. **API Keys**: create a key for your bot.

Keep Railway at 1 replica (the checker runs inside the web process).

## API
All API calls need `X-API-Key: pgk_...`

**Create order**
```
POST /api/orders
{"amount": 99, "customer_ref": "tg:123456", "note": "Netflix 1M",
 "meta": {"product": "netflix"}, "webhook_url": "https://bot/hook", "redirect_url": "https://t.me/yourbot"}
```
Returns `order.order_id`, `order.amount`, `order.upi_link`, `order.qr_image` (PNG URL),
`order.payment_page`, `order.expires_at`.

**Check order**: `GET /api/orders/<order_id>` (add `?refresh=1` to ask Paytm right now)
Status: `pending` · `paid` · `expired` · `review` · `cancelled`

**Webhook** (sent once paid, retried up to 8 times):
```
POST <webhook_url>
X-Signature: hex(HMAC_SHA256(webhook_secret, raw_body))
{"event":"order.paid","order_id":"...","amount":99.0,"utr":"...","customer_ref":"tg:123456","meta":{...}}
```
Verify the signature **and** re-fetch the order before delivering — see `example_verify_webhook.py`.
Save delivered order IDs in your bot so nothing is delivered twice.

Full working bot: `example_shop_bot.py`.

## Paytm Business app login (recommended)
Uses the same login as your Paytm Business Android app, so it keeps working as long as the app stays logged in.
1. On the phone with Paytm Business, install HTTP Toolkit (or HttpCanary / PCAPdroid) and start capturing.
2. Open Paytm Business → payments / transactions list → pull to refresh.
3. Find the request whose response contains your payments → **Copy as cURL**.
4. Settings → paste it in *Paytm Business app login* → set mode to **Both** → Save → **Test app login**.
5. If the URL/body has today's date, replace it with `{today}` (`{today_dmy}`, `{yesterday}`, `{start_ms}`, `{now_ms}` also work).

One request per cycle checks all open orders. An order is paid when a transaction in the reply contains its
order ID and the right amount. If the app logs out, the dashboard shows **App login: Error** — capture a fresh cURL.
The cURL contains your login token: treat it like a password and don't log out of the app.

## If Paytm blocks the MID check
The dashboard shows **Paytm API: Error** with the reason (e.g. HTTP 403). Backup options already built in:
- **Manual**: open the order → check your Paytm Business app → *Mark paid* (bot gets notified).
- **Phone notification forwarding**: Settings → turn ON *Unique amount* → create a notification secret.
  On the phone logged into Paytm Business, use a notification-forwarder app (e.g. MacroDroid / Tasker /
  any "notification to webhook" app) to POST Paytm's "received ₹…" notifications to
  `/api/notify?secret=...` as JSON `{"title": "...", "text": "..."}`. Orders are matched by the exact amount.

## Local testing
```
pip install -r requirements.txt
PAYTM_MOCK=1 ADMIN_PASSWORD=test uvicorn main:app --reload
```
Without `MONGO_URL` it uses memory (data is lost on restart) — only for testing.

## Notes
- The MID status endpoint is not an official "no-key" API; Paytm can change it. That's the same risk
  ZapUPI-type services have. If it breaks, the rest of the system keeps working with the backups above.
- Never share your admin password, API keys, or the notification secret.
