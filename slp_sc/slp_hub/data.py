"""
גישה ל-Airtable וחוקי הרשאה.

  calls  → Airtable SLP2 (Calls / Massages)            — "הקריאות שלי"
  tasks  → Airtable SLP3 (TASKS / massages / handlers) — "משימות פקח שטח"
"""
import os
import time
import threading

import requests

AIRTABLE2_TOKEN   = os.getenv("AIRTABLE_SLP2_ACCESS_TOKEN", "")
AIRTABLE2_BASE_ID = os.getenv("AIRTABLE_SLP2_BASE_ID", "")
AIRTABLE3_TOKEN   = os.getenv("AIRTABLE_SLP3_ACCESS_TOKEN", "")
AIRTABLE3_BASE_ID = os.getenv("AIRTABLE_SLP3_BASE_ID", "")

# קריאות שירות
CALLS_TBL     = "Calls"
CALL_MSGS_TBL = "Massages"
CALL_CLOSED   = "קריאה סגורה"
CALL_REPLIED  = "סוכן הגיב"
SUPPORTERS_TBL = "Supporters"
ASSEMBLY_CALL_TYPE = "4"          # מוצג רק למשתמשים עם hub_assembly = 1

# משימות פקח שטח
TASKS_TBL     = "TASKS"
TASK_MSGS_TBL = "massages"
HANDLERS_TBL  = "handlers"
TASK_CLOSED   = "משימה סגורה"
AGENT_OF_CUSTOMER_ID = "999"      # ב-handlers.sap_user_id: הסוכן של הלקוח לפי TASKS.slp_code
TASK_ATTACHMENTS     = 10

CLOSED_VISIBLE_DAYS = 2

BASES = {
    "calls": lambda: (AIRTABLE2_BASE_ID, AIRTABLE2_TOKEN),
    "tasks": lambda: (AIRTABLE3_BASE_ID, AIRTABLE3_TOKEN),
}


# ══════════════════════════════════════════════
#  Airtable helpers
# ══════════════════════════════════════════════
def _url(src, table, rec_id=None):
    base_id, _ = BASES[src]()
    url = f"https://api.airtable.com/v0/{base_id}/{table}"
    return f"{url}/{rec_id}" if rec_id else url


def _headers(src):
    _, token = BASES[src]()
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def at_list(src, table, params=None):
    records, offset = [], None
    while True:
        p = dict(params or {})
        if offset:
            p["offset"] = offset
        r = requests.get(_url(src, table), headers=_headers(src), params=p, timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"Airtable {table} {r.status_code}: {r.text[:300]}")
        data = r.json()
        records.extend(data.get("records", []))
        offset = data.get("offset")
        if not offset:
            return records


def at_get(src, table, rec_id):
    r = requests.get(_url(src, table, rec_id), headers=_headers(src), timeout=20)
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise RuntimeError(f"Airtable {table} {r.status_code}: {r.text[:300]}")
    return r.json()


def at_create(src, table, fields):
    return requests.post(_url(src, table), headers=_headers(src), json={"fields": fields}, timeout=20)


def at_patch(src, table, rec_id, fields):
    return requests.patch(_url(src, table, rec_id), headers=_headers(src), json={"fields": fields}, timeout=20)


def f_str(value):
    """מחרוזת בטוחה לנוסחת Airtable"""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def norm_num(value):
    """12 / 12.0 / '12' → '12'"""
    if value is None or value == "":
        return ""
    try:
        return str(int(float(value)))
    except (TypeError, ValueError):
        return str(value).strip()


def _closed_clause(status_field, closed_value):
    return (
        f"OR(NOT({{{status_field}}}={f_str(closed_value)}),"
        f"AND({{{status_field}}}={f_str(closed_value)},"
        f"DATETIME_DIFF(NOW(),{{close_date}},'days')<={CLOSED_VISIBLE_DAYS}))"
    )


# ══════════════════════════════════════════════
#  חוקי הרשאה — קריאות שירות
# ══════════════════════════════════════════════
def has_calls_section(u):
    return bool(u["assembly"] or u["slp_code"])


def calls_formula(u):
    # סוכן: הקריאות שלו (ללא סוג 4) | hub_assembly: כל קריאות סוג 4
    parts = []
    if u["slp_code"]:
        parts.append(f'AND({{slp-code}}={int(u["slp_code"])},NOT({{call_type}}={f_str(ASSEMBLY_CALL_TYPE)}))')
    if u["assembly"]:
        parts.append(f"{{call_type}}={f_str(ASSEMBLY_CALL_TYPE)}")
    if not parts:
        return None
    return f"AND(OR({','.join(parts)}),{_closed_clause('status', CALL_CLOSED)})"


def call_visible(u, fields):
    if str(fields.get("call_type", "")).strip() == ASSEMBLY_CALL_TYPE:
        return u["assembly"]
    if u["slp_code"]:
        return norm_num(fields.get("slp-code")) == u["slp_code"]
    return False


# ══════════════════════════════════════════════
#  חוקי הרשאה — משימות פקח שטח
#  TASKS.Assignee = handlers.name ; handlers.sap_user_id מכיל את sap_userid
#  או 999 + TASKS.slp_code = slp_code של המשתמש
# ══════════════════════════════════════════════
_handlers_cache = {"ts": 0, "rows": []}
_handlers_lock = threading.Lock()


def get_handlers():
    with _handlers_lock:
        if time.time() - _handlers_cache["ts"] < 60:
            return _handlers_cache["rows"]
    rows = []
    for rec in at_list("tasks", HANDLERS_TBL):
        fld = rec.get("fields", {})
        status = str(fld.get("status", "active")).strip().lower()
        if status and status != "active":
            continue
        ids = fld.get("sap_user_id") or []
        if isinstance(ids, str):
            ids = [ids]
        rows.append({
            "name" : str(fld.get("name", "")).strip(),
            "email": str(fld.get("email", "")).strip(),
            "ids"  : {norm_num(i) for i in ids},
        })
    with _handlers_lock:
        _handlers_cache.update(ts=time.time(), rows=rows)
    return rows


def handler_groups(u):
    direct, via_agent = [], []
    for h in get_handlers():
        if not h["name"]:
            continue
        if u["sap_userid"] in h["ids"]:
            direct.append(h["name"])
        elif AGENT_OF_CUSTOMER_ID in h["ids"] and u["slp_code"]:
            via_agent.append(h["name"])
    return direct, via_agent


def _tasks_closed_clause():
    # פתוחה — תמיד | "משימה סגורה" — רק אם close_date מלא ועברו פחות מ-48 שעות
    return (
        f"OR(NOT({{Status}}={f_str(TASK_CLOSED)}),"
        f"AND({{Status}}={f_str(TASK_CLOSED)},{{close_date}},"
        f"DATETIME_DIFF(NOW(),{{close_date}},'hours')<{CLOSED_VISIBLE_DAYS * 24}))"
    )


def tasks_formula(u):
    # field_inspections = 1 → כל המשימות (בלי סינון לפי handlers)
    if u.get("inspector"):
        return _tasks_closed_clause()
    direct, via_agent = handler_groups(u)
    parts = []
    if direct:
        parts.append("OR(" + ",".join(f"TRIM({{Assignee}})={f_str(n)}" for n in direct) + ")")
    if via_agent:
        parts.append(
            "AND(OR(" + ",".join(f"TRIM({{Assignee}})={f_str(n)}" for n in via_agent) + "),"
            f'{{slp_code}}={int(u["slp_code"])})'
        )
    if not parts:
        return None
    return f"AND(OR({','.join(parts)}),{_tasks_closed_clause()})"


def task_visible(u, fields):
    if u.get("inspector"):
        return True
    direct, via_agent = handler_groups(u)
    assignee = str(fields.get("Assignee", "")).strip()
    if assignee in direct:
        return True
    if assignee in via_agent and norm_num(fields.get("slp_code")) == u["slp_code"]:
        return True
    return False


# ══════════════════════════════════════════════
#  המרת רשומות לפורמט ל-UI
# ══════════════════════════════════════════════
def call_to_item(rec):
    f = rec.get("fields", {})
    return {
        "id"        : rec["id"],
        "source"    : "calls",
        "num"       : f.get("call_num", ""),
        "type"      : str(f.get("call_type", "") or "").strip(),
        "status"    : f.get("status", ""),
        "title"     : f.get("slp_issue", ""),
        "date"      : f.get("create_date", ""),
        "supporter" : f.get("supporter", ""),
        "slp_name"  : f.get("slp_name", ""),
        "attachment": f.get("attachment", ""),
    }


def task_to_item(rec):
    f = rec.get("fields", {})
    attachments = []
    for i in range(1, TASK_ATTACHMENTS + 1):
        url    = str(f.get(f"Attachment{i}", "") or "").strip()
        remark = str(f.get(f"Attachment{i}-remark", "") or "").strip()
        if url or remark:
            attachments.append({"n": i, "url": url, "remark": remark})
    return {
        "id"         : rec["id"],
        "source"     : "tasks",
        "num"        : f.get("task_num", ""),
        "type"       : f.get("task_type", ""),
        "status"     : f.get("Status", ""),
        "title"      : f.get("task_type", ""),
        "date"       : f.get("create_date", ""),
        "start_date" : f.get("start_date", ""),
        "close_date" : f.get("close_date", ""),
        "card_code"  : norm_num(f.get("card_code")),
        "card_name"  : f.get("card_name", ""),
        "details"    : f.get("details", ""),
        "last_visit" : f.get("last-visit-date", ""),
        "assignee"   : str(f.get("Assignee", "")).strip(),
        "slp_code"   : norm_num(f.get("slp_code")),
        "attachments": attachments,
    }


def msg_to_item(rec):
    f = rec.get("fields", {})
    return {
        "name"      : f.get("name", ""),
        "date"      : f.get("date", ""),
        "text"      : f.get("massage", ""),
        "attachment": f.get("attachment", ""),
    }


SOURCES = {
    "calls": {"table": CALLS_TBL, "msgs": CALL_MSGS_TBL, "link": "call_num",
              "visible": call_visible, "to_item": call_to_item},
    # massages.task_num ↔ TASKS.massages | massages.TASKS ↔ TASKS.LINK_TO_massages_DO_NOT_DELETE — ממלאים את שניהם
    "tasks": {"table": TASKS_TBL, "msgs": TASK_MSGS_TBL, "link": "task_num", "extra_links": ["TASKS"],
              "visible": task_visible, "to_item": task_to_item},
}


def load_allowed_record(src, rec_id, u):
    cfg = SOURCES[src]
    rec = at_get(src, cfg["table"], rec_id)
    if not rec or not cfg["visible"](u, rec.get("fields", {})):
        return None
    return rec


def list_items(src, u):
    formula = calls_formula(u) if src == "calls" else tasks_formula(u)
    if not formula:
        return []
    cfg = SOURCES[src]
    recs = at_list(src, cfg["table"], {
        "filterByFormula"   : formula,
        "sort[0][field]"    : "create_date",
        "sort[0][direction]": "desc",
    })
    return [cfg["to_item"](r) for r in recs]


def list_messages(src, item):
    cfg = SOURCES[src]
    num = norm_num(item["num"])
    links = [cfg["link"]] + cfg.get("extra_links", [])
    formula = "OR(" + ",".join(f"{{{f}}}={num}" for f in links) + ")"
    recs = at_list(src, cfg["msgs"], {
        "filterByFormula"   : formula,
        "sort[0][field]"    : "date",
        "sort[0][direction]": "asc",
    })
    return [msg_to_item(m) for m in recs]


def next_call_num():
    r = requests.get(_url("calls", CALLS_TBL), headers=_headers("calls"), params={
        "fields[]"          : "call_num",
        "sort[0][field]"    : "call_num",
        "sort[0][direction]": "desc",
        "maxRecords"        : 1,
    }, timeout=20)
    records = r.json().get("records") or []
    return (int(records[0]["fields"].get("call_num", 0)) if records else 0) + 1


def get_supporter_email(name):
    try:
        recs = at_list("calls", SUPPORTERS_TBL, {"filterByFormula": f"{{name}}={f_str(name)}", "maxRecords": 1})
        if recs:
            return recs[0]["fields"].get("email", "")
    except Exception:
        pass
    return ""


def get_manager_email(manager_sap_code=46):
    try:
        recs = at_list("calls", SUPPORTERS_TBL, {"filterByFormula": f"{{sap-user-code}}={manager_sap_code}", "maxRecords": 1})
        if recs:
            return recs[0]["fields"].get("email", "")
    except Exception:
        pass
    return ""
