"""Configuration loaded from environment variables (.env supported)."""
import os
import secrets

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # dotenv is optional
    pass


def _bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# --- Core ---
MONGO_URL = os.getenv("MONGO_URL", "").strip()          # empty = in-memory store (testing only)
DB_NAME = os.getenv("DB_NAME", "paytm_gateway")
SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)
BASE_URL = os.getenv("BASE_URL", "").rstrip("/")         # e.g. https://pay.yourdomain.com

# --- Admin login ---
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")         # required in production

# --- Paytm defaults (can be changed from the dashboard Settings page) ---
PAYTM_MID = os.getenv("PAYTM_MID", "")
PAYTM_UPI_ID = os.getenv("PAYTM_UPI_ID", "")              # your Paytm merchant VPA, e.g. paytmqr...@paytm
PAYEE_NAME = os.getenv("PAYEE_NAME", "My Store")

# --- Behaviour ---
ORDER_EXPIRY_MINUTES = int(os.getenv("ORDER_EXPIRY_MINUTES", "10"))
LATE_CHECK_MINUTES = int(os.getenv("LATE_CHECK_MINUTES", "5"))   # keep checking this long after expiry
POLL_INTERVAL_SECONDS = float(os.getenv("POLL_INTERVAL_SECONDS", "5"))
MIN_AMOUNT = float(os.getenv("MIN_AMOUNT", "1"))
MAX_AMOUNT = float(os.getenv("MAX_AMOUNT", "100000"))
UNIQUE_AMOUNT = _bool("UNIQUE_AMOUNT", False)             # add random paise so amounts never clash
PAYTM_STATUS_URL = os.getenv("PAYTM_STATUS_URL", "https://securegw.paytm.in/order/status")
PAYTM_MOCK = _bool("PAYTM_MOCK", False)                   # local testing only
TIMEZONE_OFFSET_MIN = int(os.getenv("TIMEZONE_OFFSET_MIN", "330"))  # IST
