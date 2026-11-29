"""Minimal Telegram shop bot using your Paytm Gateway.

pip install python-telegram-bot==21.* httpx
env: BOT_TOKEN, GATEWAY_URL (https://your-gateway.up.railway.app), GATEWAY_API_KEY (pgk_...)

Flow: /start -> Buy button -> gateway creates order -> bot sends QR + pay link
      -> bot asks the gateway every 5s -> when PAID, bot delivers the product with the order ID.
No public URL needed for the bot (it polls). For webhooks, see verify_webhook.py.
"""
import asyncio
import os

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

BOT_TOKEN = os.environ["BOT_TOKEN"]
GATEWAY_URL = os.environ["GATEWAY_URL"].rstrip("/")
API_KEY = os.environ["GATEWAY_API_KEY"]
HEADERS = {"X-API-Key": API_KEY}

PRODUCTS = {
    "test": {"name": "Test product", "price": 1, "content": "🎁 Your test product: HELLO-1234"},
}


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    kb = [[InlineKeyboardButton(f"Buy {p['name']} · ₹{p['price']}", callback_data=f"buy:{pid}")]
          for pid, p in PRODUCTS.items()]
    await update.message.reply_text("Welcome! Choose a product:", reply_markup=InlineKeyboardMarkup(kb))


async def buy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    pid = q.data.split(":", 1)[1]
    product = PRODUCTS[pid]
    user_id = q.from_user.id
    async with httpx.AsyncClient(timeout=20) as http:
        r = await http.post(f"{GATEWAY_URL}/api/orders", headers=HEADERS, json={
            "amount": product["price"], "customer_ref": f"tg:{user_id}", "meta": {"product": pid}})
    data = r.json()
    if not data.get("ok"):
        await q.message.reply_text(f"Couldn't create order: {data.get('error')}")
        return
    order = data["order"]
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Open payment page", url=order["payment_page"])]])
    await q.message.reply_photo(
        order["qr_image"],
        caption=(f"🧾 Order: <code>{order['order_id']}</code>\n"
                 f"💰 Pay exactly <b>₹{order['amount']:.2f}</b> with any UPI app.\n"
                 f"⏳ Valid for a few minutes. I'll deliver automatically after payment."),
        parse_mode="HTML", reply_markup=kb)
    ctx.application.create_task(wait_and_deliver(ctx, q.message.chat_id, order["order_id"], pid))


async def wait_and_deliver(ctx, chat_id: int, order_id: str, pid: str):
    async with httpx.AsyncClient(timeout=20) as http:
        for _ in range(240):  # ~20 minutes max
            await asyncio.sleep(5)
            try:
                r = await http.get(f"{GATEWAY_URL}/api/orders/{order_id}", headers=HEADERS)
                order = r.json().get("order") or {}
            except Exception:
                continue
            status = order.get("status")
            if status == "paid":
                # TODO: mark this order as delivered in YOUR database before sending, so it's never sent twice
                await ctx.bot.send_message(
                    chat_id,
                    f"✅ Payment received!\nOrder: <code>{order_id}</code>\nUTR: {order.get('utr') or '-'}\n\n"
                    f"{PRODUCTS[pid]['content']}",
                    parse_mode="HTML")
                return
            if status in ("cancelled", "review"):
                await ctx.bot.send_message(chat_id, f"⚠️ Order {order_id} needs support ({status}).")
                return
            # "expired" is still checked for a few minutes in case of a late payment
    await ctx.bot.send_message(chat_id, f"⌛ Order {order_id} expired. Tap /start to try again.")


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(buy, pattern=r"^buy:"))
    app.run_polling()


if __name__ == "__main__":
    main()
