"""
PNG Hub (קריאות שירות + משימות פקח שטח) — נטען מתוך D:\\Partners\\Cloudflare\\main.py:

    sys.path.append(r"D:\\PythonProjects\\support_center\\slp_sc")
    from slp_hub import router as hub_router
    app.include_router(hub_router)

נתיבים:
    /hub                                   -> index.html (כניסה + Hub)
    /hub/api/auth/login                    -> כניסה (שם משתמש + סיסמה, הרשאה massages_hub)
    /hub/api/me                            -> פרטי המשתמש המחובר
    /hub/api/calls  | /hub/api/tasks       -> רשימות
    /hub/api/item/{src}/{rec_id}           -> פריט + הודעות
    /hub/api/item/{src}/{rec_id}/messages  -> שליחת הודעה (POST)
    /hub/api/calls/new                     -> פתיחת קריאה (POST, סוכנים בלבד)
"""
import re
import sys
import logging
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

HUB_DIR       = Path(__file__).resolve().parent            # ...\support_center\slp_sc\slp_hub
PROJECTS_ROOT = HUB_DIR.parents[2]                         # ...\PythonProjects

if str(PROJECTS_ROOT) not in sys.path:
    sys.path.append(str(PROJECTS_ROOT))
load_dotenv(PROJECTS_ROOT / ".env")

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status  # noqa: E402
from fastapi.responses import FileResponse                                              # noqa: E402
from pydantic import BaseModel                                                          # noqa: E402

from . import data                                                                       # noqa: E402
from .auth import login, require_hub_user                                                # noqa: E402
from .services import send_email, s3_upload, sign_url                                    # noqa: E402

log = logging.getLogger(__name__)

router = APIRouter(prefix="/hub", tags=["PNG Hub"])

MAX_UPLOAD_MB = 20
NOTIFY_EMAIL  = "office@pngroup.co.il"

# מיפוי סוג קריאה → נמעני מייל (תואם ללוגיקה של ציונה)
CALL_TYPE_EMAILS = {
    "1": ["office@pngroup.co.il"],
    "2": ["yael@pngroup.co.il", "natali@pngroup.co.il"],
    "3": ["or@pngroup.co.il"],
}


class LoginRequest(BaseModel):
    username: str
    password: str


def _me(u):
    return {
        "name"           : u["name"],
        "username"       : u["username"],
        "slp_code"       : u["slp_code"],
        "show_calls"     : data.has_calls_section(u),
        "can_create_call": bool(u["slp_code"]),
    }


def _safe_name(name: str) -> str:
    name = Path(name or "file").name
    return re.sub(r"[^\w.\-]+", "_", name)[:120] or "file"


def _read_upload(file: UploadFile):
    if not file or not file.filename:
        return None
    content = file.file.read()
    if len(content) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"הקובץ גדול מ-{MAX_UPLOAD_MB}MB")
    return content


def _sign_item(item):
    if item.get("attachment"):
        item["attachment"] = sign_url(item["attachment"])
    for a in item.get("attachments", []):
        a["url"] = sign_url(a["url"])
    return item


# ══════════════════════════════════════════════
#  דפים + כניסה
# ══════════════════════════════════════════════
@router.get("")
def hub_page():
    return FileResponse(HUB_DIR / "index.html")


@router.post("/api/auth/login")
def do_login(req: LoginRequest):
    token, user = login(req.username, req.password)
    if token == "locked":
        raise HTTPException(status_code=429, detail="יותר מדי ניסיונות כושלים. נסה שוב בעוד 15 דקות")
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="שם משתמש או סיסמה שגויים")
    return {"token": token, "me": _me(user)}


@router.get("/api/me")
def me(u: dict = Depends(require_hub_user)):
    return _me(u)


# ══════════════════════════════════════════════
#  רשימות
# ══════════════════════════════════════════════
@router.get("/api/calls")
def api_calls(u: dict = Depends(require_hub_user)):
    try:
        return {"items": data.list_items("calls", u)}
    except Exception as e:
        log.exception("api_calls: %s", e)
        raise HTTPException(status_code=500, detail="שגיאה בטעינת קריאות")


@router.get("/api/tasks")
def api_tasks(u: dict = Depends(require_hub_user)):
    try:
        return {"items": data.list_items("tasks", u)}
    except Exception as e:
        log.exception("api_tasks: %s", e)
        raise HTTPException(status_code=500, detail="שגיאה בטעינת משימות")


# ══════════════════════════════════════════════
#  פריט + הודעות
# ══════════════════════════════════════════════
@router.get("/api/item/{src}/{rec_id}")
def api_item(src: str, rec_id: str, u: dict = Depends(require_hub_user)):
    if src not in data.SOURCES:
        raise HTTPException(status_code=404, detail="not found")
    try:
        rec = data.load_allowed_record(src, rec_id, u)
        if not rec:
            raise HTTPException(status_code=403, detail="אין הרשאה לרשומה זו")
        item = data.SOURCES[src]["to_item"](rec)
        msgs = data.list_messages(src, item)
    except HTTPException:
        raise
    except Exception as e:
        log.exception("api_item %s/%s: %s", src, rec_id, e)
        raise HTTPException(status_code=500, detail="שגיאה בטעינת הנתונים")
    for m in msgs:
        m["attachment"] = sign_url(m["attachment"])
    return {"item": _sign_item(item), "messages": msgs}


# הערה: endpoints רגילים (def ולא async) — FastAPI מריץ אותם ב-threadpool,
# כך שקריאות Airtable/S3 לא חוסמות את שאר המערכות שרצות באותו main.py
@router.post("/api/item/{src}/{rec_id}/messages")
def api_send_message(src: str, rec_id: str,
                           text: str = Form(...),
                           file: UploadFile = File(None),
                           u: dict = Depends(require_hub_user)):
    if src not in data.SOURCES:
        raise HTTPException(status_code=404, detail="not found")
    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="יש לכתוב הודעה")

    cfg = data.SOURCES[src]
    rec = data.load_allowed_record(src, rec_id, u)
    if not rec:
        raise HTTPException(status_code=403, detail="אין הרשאה לרשומה זו")
    item = cfg["to_item"](rec)

    warnings = []
    attachment_url = None
    content = _read_upload(file)
    if content is not None:
        try:
            prefix = "slp-calls/call" if src == "calls" else "field-tasks/task"
            attachment_url = s3_upload(f"{prefix}_{item['num']}_{_safe_name(file.filename)}", content, file.content_type)
        except Exception as e:
            log.exception("S3 upload: %s", e)
            warnings.append("העלאת הקובץ נכשלה")

    fields = {
        cfg["link"]: [rec_id],
        "date"     : datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "name"     : u["name"],
        "massage"  : text,
    }
    for extra in cfg.get("extra_links", []):
        fields[extra] = [rec_id]
    if attachment_url:
        fields["attachment"] = attachment_url

    resp = data.at_create(src, cfg["msgs"], fields)
    if resp.status_code not in (200, 201):
        log.error("Airtable create message: %s %s", resp.status_code, resp.text)
        raise HTTPException(status_code=500, detail="שמירת ההודעה נכשלה")

    try:
        if src == "calls":
            data.at_patch("calls", data.CALLS_TBL, rec_id, {"status": data.CALL_REPLIED})
            _notify_call_reply(u["name"], item)
        else:
            _notify_task_reply(u, item, text)
    except Exception as e:
        log.exception("post-send actions: %s", e)
        warnings.append("עדכון סטטוס / שליחת מייל נכשלו")

    return {"success": True, **({"warnings": warnings} if warnings else {})}


def _notify_call_reply(user_name, item):
    supporter = item.get("supporter", "")
    to_email  = data.get_supporter_email(supporter) or NOTIFY_EMAIL
    cc_email  = data.get_manager_email()
    send_email(
        f"הסוכן {user_name} השיב לקריאה {item['num']}",
        f"שלום {supporter},\n\n"
        f"הסוכן {user_name} השיב לקריאה מספר {item['num']}.\n"
        f"נושא הקריאה: {item.get('title', '')}\n\n"
        f"ניתן לצפות בהודעה דרך ה-Hub.",
        to_email, cc_email,
    )


def _notify_task_reply(u, item, text):
    """מייל ל-handlers.email של המטפל במשימה (אם הוגדר ב-Airtable)"""
    emails = [h["email"] for h in data.get_handlers() if h["name"] == item["assignee"] and h["email"]]
    for addr in emails:
        send_email(
            f"{u['name']} הגיב/ה למשימת פקח שטח {item['num']}",
            f"משימה מספר {item['num']} — {item.get('type', '')}\n"
            f"לקוח: {item.get('card_code', '')} {item.get('card_name', '')}\n\n"
            f"{u['name']} כתב/ה:\n{text}\n\n"
            f"ניתן לצפות בהודעה דרך ה-Hub.",
            addr,
        )


# ══════════════════════════════════════════════
#  פתיחת קריאה חדשה (סוכנים בלבד)
# ══════════════════════════════════════════════
@router.post("/api/calls/new")
def create_call(call_type: str = Form(...),
                      issue: str = Form(...),
                      file: UploadFile = File(None),
                      u: dict = Depends(require_hub_user)):
    if not u["slp_code"]:
        raise HTTPException(status_code=403, detail="פתיחת קריאה זמינה לסוכנים בלבד")
    call_type, issue = call_type.strip(), issue.strip()
    if call_type not in ("1", "2", "3"):
        raise HTTPException(status_code=400, detail="סוג קריאה לא תקין")
    if not issue:
        raise HTTPException(status_code=400, detail="יש למלא תוכן קריאה")

    warnings = []
    try:
        call_num = data.next_call_num()
    except Exception as e:
        log.exception("next_call_num: %s", e)
        raise HTTPException(status_code=500, detail="שגיאה בקבלת מספר קריאה")

    attachment_url = None
    content = _read_upload(file)
    if content is not None:
        try:
            attachment_url = s3_upload(f"slp-calls/call_{call_num}_{_safe_name(file.filename)}", content, file.content_type)
        except Exception as e:
            log.exception("S3 upload: %s", e)
            warnings.append("העלאת הקובץ נכשלה")

    fields = {
        "call_num" : call_num,
        "slp_name" : u["name"],
        "slp_issue": issue,
        "call_type": call_type,
        "slp-code" : int(u["slp_code"]),
    }
    if attachment_url:
        fields["attachment"] = attachment_url

    resp = data.at_create("calls", data.CALLS_TBL, fields)
    if resp.status_code not in (200, 201) and attachment_url:
        warnings.append("שמירת המסמך המצורף נכשלה")
        fields.pop("attachment", None)
        resp = data.at_create("calls", data.CALLS_TBL, fields)
    if resp.status_code not in (200, 201):
        log.error("Airtable create call: %s %s", resp.status_code, resp.text)
        raise HTTPException(status_code=500, detail="פתיחת הקריאה נכשלה")

    for addr in CALL_TYPE_EMAILS.get(call_type, [NOTIFY_EMAIL]):
        try:
            send_email(f"נפתחה קריאת סוכנים חדשה במערכת {call_num}",
                       f"הודעה נשלחה מ{u['name']}\n\n{issue}", addr)
        except Exception as e:
            log.exception("create_call email %s: %s", addr, e)
            warnings.append(f"שליחת מייל ל-{addr} נכשלה")

    return {"success": True, "call_num": call_num, **({"warnings": warnings} if warnings else {})}
