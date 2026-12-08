"""
כניסה ל-Hub — שם משתמש + סיסמה מול png_app_users (דרך app_users המשותף), הרשאה: massages_hub.

1. מסך הכניסה שולח שם משתמש + סיסמה ל-/hub/api/auth/login.
2. אם נכונים, המשתמש פעיל ויש לו massages_hub = 1 — מוחזר token חתום (HMAC) לתקופה של HUB_SESSION_DAYS.
3. כל בקשה שולחת את ה-token. השרת בודק חתימה ותוקף, ושולף מחדש את פרטי המשתמש מ-SQL
   (עם cache קצר) — חסימה (active = 0) או הסרת הרשאה נכנסות לתוקף תוך דקה.

החתימה נעשית עם HUB_TOKEN_SECRET מה-.env. החלפה שלו מנתקת את כל המשתמשים.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time

from fastapi import Header, HTTPException, status

from Connections.ConnectToSql import connect_to_db
from app_users.users import authenticate

log = logging.getLogger(__name__)

PERMISSION      = "massages_hub"
SECRET_ENV_NAME = "HUB_TOKEN_SECRET"
SESSION_DAYS    = int(os.getenv("HUB_SESSION_DAYS", 30))
USER_CACHE_SEC  = 60

# הגבלת ניסיונות כניסה לפי שם משתמש
MAX_FAILS     = 5
FAIL_WINDOW   = 15 * 60
LOCK_SECONDS  = 15 * 60

USER_QUERY = """
SELECT TOP 1 t2.id 'sap_userid', t2.username, t1.SlpCode 'slp_code', t1.SlpName, t2.hub_assembly, t2.field_inspections
FROM dbo.png_app_users t2
     LEFT JOIN OUSR t0 ON t0.USERID = t2.id
     LEFT JOIN OSLP t1 ON t0.PortNum = t1.Mobil AND t1.Active = 'Y'
WHERE t2.id = ? AND t2.active = 1 AND t2.massages_hub = 1
ORDER BY t1.SlpCode
"""


# ══════════════════════════════════════════════
#  Token
# ══════════════════════════════════════════════
def _secret() -> bytes:
    secret = os.getenv(SECRET_ENV_NAME)
    if not secret:
        raise RuntimeError(f"{SECRET_ENV_NAME} is not set in .env")
    return secret.encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(body: str) -> str:
    return _b64(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())


def _make_token(user_id: int) -> str:
    body = _b64(json.dumps({"uid": user_id, "exp": int(time.time()) + SESSION_DAYS * 86400}).encode("utf-8"))
    return f"{body}.{_sign(body)}"


# ══════════════════════════════════════════════
#  פרטי משתמש ל-Hub (sap_userid / slp_code / hub_assembly)
# ══════════════════════════════════════════════
_user_cache = {}
_cache_lock = threading.Lock()


def _flag(value) -> bool:
    try:
        return int(value or 0) == 1
    except (TypeError, ValueError):
        return False


def load_hub_user(user_id: int, use_cache: bool = True):
    now = time.time()
    if use_cache:
        with _cache_lock:
            hit = _user_cache.get(user_id)
            if hit and now - hit[0] < USER_CACHE_SEC:
                return hit[1]

    conn = None
    try:
        conn = connect_to_db()
        cursor = conn.cursor()
        cursor.execute(USER_QUERY, (user_id,))
        row = cursor.fetchone()
        cols = [c[0] for c in cursor.description] if row else []
    finally:
        if conn:
            conn.close()

    user = None
    if row:
        rec = dict(zip(cols, row))
        slp_code = rec.get("slp_code")
        user = {
            "sap_userid": str(rec["sap_userid"]),
            "username"  : rec.get("username") or "",
            "slp_code"  : str(int(slp_code)) if slp_code is not None else "",
            "name"      : rec.get("SlpName") or rec.get("username") or str(rec["sap_userid"]),
            "assembly"  : _flag(rec.get("hub_assembly")),
            "inspector" : _flag(rec.get("field_inspections")),   # רואה את כל משימות הפקח
        }
    with _cache_lock:
        _user_cache[user_id] = (now, user)
    return user


# ══════════════════════════════════════════════
#  הגבלת ניסיונות
# ══════════════════════════════════════════════
_fails = {}           # username → [timestamps]
_locked = {}          # username → until
_fails_lock = threading.Lock()


def _is_locked(username: str) -> bool:
    with _fails_lock:
        until = _locked.get(username)
        if until and until > time.time():
            return True
        _locked.pop(username, None)
        return False


def _register_fail(username: str):
    now = time.time()
    with _fails_lock:
        lst = [t for t in _fails.get(username, []) if now - t < FAIL_WINDOW] + [now]
        _fails[username] = lst
        if len(lst) >= MAX_FAILS:
            _locked[username] = now + LOCK_SECONDS
            _fails.pop(username, None)
            log.warning("Hub login locked for user '%s' (%s failures)", username, len(lst))


def _clear_fails(username: str):
    with _fails_lock:
        _fails.pop(username, None)
        _locked.pop(username, None)


# ══════════════════════════════════════════════
#  API
# ══════════════════════════════════════════════
def login(username: str, password: str):
    """מחזיר (token, user) / ('locked', None) / (None, None)"""
    key = (username or "").strip().lower()
    if not key or not password:
        return None, None
    if _is_locked(key):
        return "locked", None

    base = authenticate(username, password, PERMISSION)
    if not base:
        _register_fail(key)
        return None, None

    user = load_hub_user(int(base["id"]), use_cache=False)
    if not user:
        _register_fail(key)
        return None, None

    _clear_fails(key)
    return _make_token(int(base["id"])), user


def require_hub_user(authorization: str = Header(None)) -> dict:
    """Dependency: def endpoint(user: dict = Depends(require_hub_user))"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="נדרשת התחברות")
    token = authorization[len("Bearer "):].strip()
    try:
        body, signature = token.split(".")
        if not hmac.compare_digest(signature, _sign(body)):
            raise ValueError("bad signature")
        payload = json.loads(_unb64(body))
        if payload["exp"] < time.time():
            raise ValueError("expired")
        user_id = int(payload["uid"])
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="פג תוקף הכניסה, יש להתחבר מחדש")

    user = load_hub_user(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="המשתמש חסום או ללא הרשאה")
    return user
