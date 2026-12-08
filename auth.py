"""تسجيل دخول بجلسة موقّعة HMAC — بدون مكتبات خارجية."""
import hmac, hashlib, time, base64, os

SECRET = os.getenv("SESSION_SECRET", "change-me-please-secret")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
TOKEN_TTL = 60 * 60 * 12  # 12 ساعة


def _sign(payload: bytes) -> str:
    return hmac.new(SECRET.encode(), payload, hashlib.sha256).hexdigest()


def create_token() -> str:
    payload = str(int(time.time()) + TOKEN_TTL).encode()
    return base64.urlsafe_b64encode(payload).decode() + "." + _sign(payload)


def verify_token(token) -> bool:
    if not token or "." not in token:
        return False
    try:
        b64, sig = token.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(b64.encode())
        if not hmac.compare_digest(sig, _sign(payload)):
            return False
        return int(payload) > time.time()
    except Exception:
        return False
