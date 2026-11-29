"""UPI payment link + QR generation."""
from __future__ import annotations

import io
import secrets
import string
import urllib.parse
from datetime import datetime, timezone, timedelta

from . import config

_ALPHABET = string.ascii_uppercase + string.digits


def new_order_id() -> str:
    """e.g. ORD2611291430K7Q2M9XA  (alphanumeric only — safe for every UPI app)."""
    ist = datetime.now(timezone.utc) + timedelta(minutes=config.TIMEZONE_OFFSET_MIN)
    return "ORD" + ist.strftime("%y%m%d%H%M") + "".join(secrets.choice(_ALPHABET) for _ in range(8))


def upi_link(upi_id: str, payee_name: str, amount: float, order_id: str) -> str:
    params = {
        "pa": upi_id,
        "pn": payee_name,
        "am": f"{amount:.2f}",
        "cu": "INR",
        "tr": order_id,   # Paytm stores this as ORDERID -> used for the MID status check
        "tn": order_id,   # shown to the customer as the payment note
    }
    # keep "@" readable — a few UPI apps reject "%40" in the payee address
    return "upi://pay?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote, safe="@")


def qr_png(data: str, box_size: int = 10) -> bytes:
    import qrcode  # imported lazily so the rest of the app runs without it
    from qrcode.constants import ERROR_CORRECT_M

    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_M, box_size=box_size, border=2)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
