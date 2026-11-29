"""Paytm Gateway — your own ZapUPI-style payment checker for a Paytm merchant account."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from datetime import timedelta

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.templating import Jinja2Templates

import config, paytm, security, services, session_check, upi
from store import make_store, utcnow

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("gateway")

import jinja2
import templates as tpl

templates = Jinja2Templates(env=jinja2.Environment(loader=jinja2.DictLoader(tpl.TEMPLATES), autoescape=True))
templates.env.filters["ist"] = lambda d, fmt="%d %b %Y, %I:%M %p": services.ist(d).strftime(fmt) if d else "—"
templates.env.filters["inr"] = lambda v: f"₹{float(v or 0):,.2f}"

store = make_store()


# ------------------------------------------------------------------ helpers
def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "?"


def base_url(request: Request) -> str:
    if config.BASE_URL:
        return config.BASE_URL
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.url.netloc)
    return f"{proto}://{host}"


def err(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


def render(request: Request, name: str, **ctx):
    ctx.setdefault("csrf", security.csrf_token(request.session))
    ctx.setdefault("health", paytm.health)
    ctx.setdefault("app_health", session_check.health)
    ctx.setdefault("flash", request.session.pop("flash", None))
    return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, msg: str, kind: str = "ok"):
    request.session["flash"] = {"msg": msg, "kind": kind}


def is_admin(request: Request) -> bool:
    return bool(request.session.get("admin"))


def admin_required(fn):
    async def wrapper(request: Request):
        if not is_admin(request):
            return RedirectResponse("/admin/login", status_code=303)
        if request.method == "POST":
            form = await request.form()
            if not security.csrf_ok(request.session, form.get("csrf")):
                return PlainTextResponse("Session expired, go back and reload the page.", status_code=403)
            request.state.form = form
        return await fn(request)
    return wrapper


async def api_key_from(request: Request):
    raw = request.headers.get("x-api-key") or ""
    auth = request.headers.get("authorization", "")
    if not raw and auth.lower().startswith("bearer "):
        raw = auth[7:].strip()
    if not raw:
        return None
    return await store.find_key(security.hash_key(raw))


# ------------------------------------------------------------------ public
async def home(request: Request):
    return RedirectResponse("/admin", status_code=303)


async def css(request: Request):
    return Response(tpl.CSS, media_type="text/css", headers={"Cache-Control": "public, max-age=3600"})


async def health_ep(request: Request):
    h = paytm.health
    a = session_check.health
    return JSONResponse({"ok": True, "paytm_ok": h["ok"], "paytm_message": h["message"],
                         "app_login_ok": a["ok"], "app_login_message": a["message"],
                         "paytm_checked_at": h["at"].isoformat() if h["at"] else None})


async def pay_page(request: Request):
    order = await store.get_order(request.path_params["order_id"])
    if not order:
        return render(request, "pay.html", order=None, settings={}, remaining=0)
    settings = await store.get_settings()
    remaining = max(0, int((order["expires_at"] - utcnow()).total_seconds()))
    return render(request, "pay.html", order=order, settings=settings, remaining=remaining)


async def pay_status(request: Request):
    if not security.public_limiter.allow("st:" + client_ip(request)):
        return err("Too many requests", 429)
    order = await store.get_order(request.path_params["order_id"])
    if not order:
        return err("Order not found", 404)
    # speed things up while the customer is on the page
    last = order.get("last_check_at")
    if order["status"] == "pending" and (not last or utcnow() - last > timedelta(seconds=3)):
        order = await services.verify_order(store, order)
    return JSONResponse({"status": order["status"], "redirect_url": order.get("redirect_url"),
                         "utr": order.get("utr"),
                         "remaining": max(0, int((order["expires_at"] - utcnow()).total_seconds()))})


async def qr_image(request: Request):
    order = await store.get_order(request.path_params["order_id"])
    if not order:
        return PlainTextResponse("Not found", status_code=404)
    try:
        png = upi.qr_png(order["upi_link"])
    except ImportError:
        return PlainTextResponse("qrcode package not installed", status_code=503)
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=600"})


# ------------------------------------------------------------------ API
async def api_create_order(request: Request):
    key = await api_key_from(request)
    if not key:
        return err("Invalid or missing API key", 401)
    if not security.api_limiter.allow("api:" + key["key_id"]):
        return err("Rate limit exceeded", 429)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except Exception:
        return err("Body must be a JSON object")
    try:
        order = await services.create_order(
            store, amount=body.get("amount"), customer_ref=body.get("customer_ref"), note=body.get("note"),
            meta=body.get("meta"), webhook_url=body.get("webhook_url") or key.get("default_webhook_url"),
            redirect_url=body.get("redirect_url"), key_id=key["key_id"])
    except services.OrderError as e:
        return err(str(e))
    await store.update_key(key["key_id"], {"last_used_at": utcnow()})
    return JSONResponse({"ok": True, "order": services.public_order(order, base_url(request))}, status_code=201)


async def api_get_order(request: Request):
    key = await api_key_from(request)
    if not key:
        return err("Invalid or missing API key", 401)
    if not security.api_limiter.allow("api:" + key["key_id"]):
        return err("Rate limit exceeded", 429)
    order = await store.get_order(request.path_params["order_id"])
    if not order or order.get("key_id") != key["key_id"]:
        return err("Order not found", 404)
    if request.query_params.get("refresh") in ("1", "true") and order["status"] in ("pending", "expired"):
        order = await services.verify_order(store, order)
    return JSONResponse({"ok": True, "order": services.public_order(order, base_url(request))})


async def api_notify(request: Request):
    settings = await store.get_settings()
    secret = settings.get("notify_secret") or ""
    given = request.headers.get("x-notify-secret") or request.query_params.get("secret") or ""
    if not secret or not security.csrf_ok({"csrf": secret}, given):
        return err("Bad secret", 401)
    try:
        ctype = request.headers.get("content-type", "")
        if "json" in ctype:
            body = await request.json()
        else:
            body = dict(await request.form())
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    text = str(body.get("text") or body.get("message") or "")
    title = str(body.get("title") or "")
    full = (title + " " + text).strip()
    low = full.lower()
    if body.get("amount") is None and not any(w in low for w in ("received", "credited", "paid you", "got ₹", "payment of")):
        return JSONResponse({"ok": True, "matched": False, "reason": "not a payment-received message"})
    result = await services.handle_notification(store, full, amount=body.get("amount"), utr=body.get("utr"))
    return JSONResponse({"ok": True, **result})


# ------------------------------------------------------------------ admin
async def login(request: Request):
    if request.method == "GET":
        if is_admin(request):
            return RedirectResponse("/admin", status_code=303)
        return render(request, "login.html", no_password=not config.ADMIN_PASSWORD, error=None)
    form = await request.form()
    if not security.csrf_ok(request.session, form.get("csrf")):
        return render(request, "login.html", no_password=False, error="Session expired, try again.")
    if not security.login_limiter.allow("login:" + client_ip(request)):
        return render(request, "login.html", no_password=False, error="Too many attempts. Wait 10 minutes.")
    if security.check_admin_password(str(form.get("username", "")), str(form.get("password", ""))):
        request.session.clear()
        request.session["admin"] = True
        return RedirectResponse("/admin", status_code=303)
    return render(request, "login.html", no_password=not config.ADMIN_PASSWORD, error="Wrong username or password.")


@admin_required
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin/login", status_code=303)


@admin_required
async def dashboard(request: Request):
    st = await services.stats(store)
    recent = await store.list_orders(limit=8)
    settings = await store.get_settings()
    return render(request, "dashboard.html", st=st, recent=recent, settings=settings, page="home")


@admin_required
async def orders_page(request: Request):
    qp = request.query_params
    status = qp.get("status") or None
    if status not in (None, "pending", "paid", "expired", "cancelled", "review"):
        status = None
    q = (qp.get("q") or "").strip()[:60] or None
    page = max(1, int(qp.get("page", "1") or 1)) if (qp.get("page") or "1").isdigit() else 1
    per = 25
    total = await store.count_orders(status, q)
    rows = await store.list_orders(status, q, limit=per, skip=(page - 1) * per)
    return render(request, "orders.html", rows=rows, status=status, q=q or "", pg=page,
                  pages=max(1, math.ceil(total / per)), total=total, page="orders")


@admin_required
async def order_detail(request: Request):
    order = await store.get_order(request.path_params["order_id"])
    if not order:
        return PlainTextResponse("Order not found", status_code=404)
    return render(request, "order.html", o=order, base=base_url(request), page="orders",
                  meta_json=json.dumps(order.get("meta") or {}, indent=2, ensure_ascii=False))


@admin_required
async def order_action(request: Request):
    oid = request.path_params["order_id"]
    form = request.state.form
    action = form.get("action")
    order = await store.get_order(oid)
    if not order:
        return PlainTextResponse("Order not found", status_code=404)
    if action == "recheck":
        if order["status"] == "review":
            await store.update_order(oid, {"status": "pending"}, only_if_status=["review"])
            order["status"] = "pending"
        before = order["status"]
        order = await services.verify_order(store, {**order, "status": "pending" if before == "expired" else before})
        flash(request, f"Checked with Paytm: {order.get('last_check_msg') or order['status']}")
    elif action == "mark_paid":
        utr = (form.get("utr") or "").strip()[:40] or None
        ok = await services.mark_paid(store, order, utr=utr, via="manual", by="admin")
        flash(request, "Marked as paid — bot will be notified." if ok else "Could not mark paid (already handled?)",
              "ok" if ok else "bad")
    elif action == "cancel":
        ok = await store.update_order(oid, {"status": "cancelled"}, only_if_status=["pending", "expired", "review"])
        if ok:
            await store.push_order_log(oid, {"at": utcnow(), "msg": "Cancelled by admin"})
        flash(request, "Order cancelled." if ok else "Can't cancel this order.", "ok" if ok else "bad")
    elif action == "resend_webhook":
        if order["status"] == "paid" and order.get("webhook_url"):
            await store.update_order(oid, {"webhook_state": "pending", "webhook_next_at": utcnow(),
                                           "webhook_attempts": 0})
            flash(request, "Webhook queued.")
        else:
            flash(request, "Only paid orders with a webhook URL can be resent.", "bad")
    return RedirectResponse(f"/admin/orders/{oid}", status_code=303)


@admin_required
async def test_order(request: Request):
    form = request.state.form
    try:
        order = await services.create_order(store, amount=form.get("amount") or 1, note="Dashboard test",
                                            customer_ref="admin-test")
    except services.OrderError as e:
        flash(request, str(e), "bad")
        return RedirectResponse("/admin", status_code=303)
    return RedirectResponse(f"/pay/{order['order_id']}", status_code=303)


@admin_required
async def settings_page(request: Request):
    if request.method == "POST":
        f = request.state.form
        try:
            expiry = min(60, max(2, int(f.get("order_expiry_minutes") or 10)))
        except ValueError:
            expiry = 10
        values = {
            "mid": (f.get("mid") or "").strip()[:40],
            "upi_id": (f.get("upi_id") or "").strip()[:80],
            "payee_name": (f.get("payee_name") or "").strip()[:50] or "Store",
            "order_expiry_minutes": expiry,
            "unique_amount": f.get("unique_amount") == "on",
            "gateway_enabled": f.get("gateway_enabled") == "on",
            "check_mode": f.get("check_mode") if f.get("check_mode") in ("mid", "session", "both") else "mid",
        }
        curl = (f.get("session_curl") or "").strip()
        if f.get("clear_session") == "1":
            values["session_curl"] = ""
            session_check.health.update(ok=None, message="Not set up", at=None)
        elif curl:
            try:
                session_check.parse_curl(curl)
            except ValueError as e:
                flash(request, f"App login cURL not saved: {e}", "bad")
                return RedirectResponse("/admin/settings", status_code=303)
            values["session_curl"] = curl[:20000]
        if values["check_mode"] in ("session", "both") and not (curl or (await store.get_settings()).get("session_curl")) \
                and f.get("clear_session") != "1":
            flash(request, "Paste the Paytm Business app cURL to use App login mode.", "bad")
            return RedirectResponse("/admin/settings", status_code=303)
        if values["upi_id"] and "@" not in values["upi_id"]:
            flash(request, "UPI ID looks wrong — it should contain @", "bad")
            return RedirectResponse("/admin/settings", status_code=303)
        if f.get("regen_notify") == "1":
            values["notify_secret"] = security.new_webhook_secret().replace("whsec_", "ntf_")
        await store.update_settings(values)
        flash(request, "Settings saved.")
        return RedirectResponse("/admin/settings", status_code=303)
    settings = await store.get_settings()
    return render(request, "settings.html", s=settings, base=base_url(request), page="settings")


@admin_required
async def test_paytm(request: Request):
    settings = await store.get_settings()
    res = await paytm.check_order(settings.get("mid", ""), "TESTCHECK" + utcnow().strftime("%H%M%S"))
    if res.state == "error":
        flash(request, f"Paytm check failed: {res.message}", "bad")
    else:
        flash(request, f"Paytm is answering (reply: “{res.message or res.state}”). Auto-check should work.")
    return RedirectResponse("/admin/settings", status_code=303)


@admin_required
async def test_session(request: Request):
    settings = await store.get_settings()
    if not settings.get("session_curl"):
        flash(request, "No app login cURL saved yet.", "bad")
        return RedirectResponse("/admin/settings", status_code=303)
    data, msg = await session_check.fetch(settings["session_curl"])
    flash(request, ("App login works: " if data is not None else "App login failed: ") + msg,
          "ok" if data is not None else "bad")
    return RedirectResponse("/admin/settings", status_code=303)


@admin_required
async def keys_page(request: Request):
    if request.method == "POST":
        f = request.state.form
        name = (f.get("name") or "My bot").strip()[:40]
        hook = (f.get("default_webhook_url") or "").strip()[:300] or None
        if hook and not hook.startswith(("http://", "https://")):
            flash(request, "Webhook URL must start with https://", "bad")
            return RedirectResponse("/admin/keys", status_code=303)
        raw = security.new_api_key()
        key = {"key_id": raw[4:14], "name": name, "key_hash": security.hash_key(raw), "prefix": raw[:12],
               "webhook_secret": security.new_webhook_secret(), "default_webhook_url": hook,
               "active": True, "created_at": utcnow(), "last_used_at": None}
        await store.insert_key(key)
        request.session["new_key"] = raw
        return RedirectResponse("/admin/keys", status_code=303)
    keys = await store.list_keys()
    new_key = request.session.pop("new_key", None)
    return render(request, "keys.html", keys=keys, new_key=new_key, base=base_url(request), page="keys")


@admin_required
async def key_action(request: Request):
    kid = request.path_params["key_id"]
    act = request.state.form.get("action")
    if act == "revoke":
        await store.update_key(kid, {"active": False})
        flash(request, "API key revoked.")
    elif act == "hook":
        hook = (request.state.form.get("default_webhook_url") or "").strip()[:300] or None
        if hook and not hook.startswith(("http://", "https://")):
            flash(request, "Webhook URL must start with https://", "bad")
        else:
            await store.update_key(kid, {"default_webhook_url": hook})
            flash(request, "Webhook URL saved.")
    return RedirectResponse("/admin/keys", status_code=303)


# ------------------------------------------------------------------ app
@contextlib.asynccontextmanager
async def lifespan(app):
    await store.init()
    if not config.MONGO_URL:
        log.warning("MONGO_URL not set — using in-memory store. Data will be lost on restart!")
    if not config.ADMIN_PASSWORD:
        log.warning("ADMIN_PASSWORD not set — admin login is disabled until you set it.")
    stop = asyncio.Event()
    task = asyncio.create_task(services.worker(store, stop))
    try:
        yield
    finally:
        stop.set()
        await task


routes = [
    Route("/", home),
    Route("/health", health_ep),
    Route("/pay/{order_id:str}", pay_page),
    Route("/pay/{order_id:str}/status", pay_status),
    Route("/qr/{order_id:str}.png", qr_image),
    Route("/api/orders", api_create_order, methods=["POST"]),
    Route("/api/orders/{order_id:str}", api_get_order),
    Route("/api/notify", api_notify, methods=["POST"]),
    Route("/admin/login", login, methods=["GET", "POST"]),
    Route("/admin/logout", logout, methods=["POST"]),
    Route("/admin", dashboard),
    Route("/admin/orders", orders_page),
    Route("/admin/orders/{order_id:str}", order_detail),
    Route("/admin/orders/{order_id:str}/action", order_action, methods=["POST"]),
    Route("/admin/test-order", test_order, methods=["POST"]),
    Route("/admin/settings", settings_page, methods=["GET", "POST"]),
    Route("/admin/settings/test", test_paytm, methods=["POST"]),
    Route("/admin/settings/test-session", test_session, methods=["POST"]),
    Route("/admin/keys", keys_page, methods=["GET", "POST"]),
    Route("/admin/keys/{key_id:str}", key_action, methods=["POST"]),
    Route("/static/style.css", css),
]

app = Starlette(
    routes=routes,
    lifespan=lifespan,
    middleware=[Middleware(SessionMiddleware, secret_key=config.SECRET_KEY, session_cookie="pg_session",
                           max_age=60 * 60 * 24 * 7, same_site="lax",
                           https_only=config.BASE_URL.startswith("https"))],
)
