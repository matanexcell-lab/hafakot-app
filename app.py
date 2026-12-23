import datetime
import os
import json
import re
from functools import wraps
from urllib.parse import quote

from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import AuthorizedSession

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID")
SITE_PASSWORD = os.environ.get("SITE_PASSWORD")

SHEET_NAMES = {
    "pension": "פנסיוני",
    "detail": "פרט",
}

ID_COLUMN_INDEX = 1  # column B, zero-based

# Header names used for smart behaviors (status auto-log, transfer flow, previews)
H_CLIENT_NAME = "שם לקוח"
H_COMPANY = "חברה"
H_AGENT = "סוכן מטפל"
H_TRANSFER_COMPANY = "חברה מעבירה"
H_PRODUCT = "סוג ההצעה / מוצר"
H_STATUS = "סטטוס הפקה"
H_TRANSFER_ACTUAL = "ניוד בפועל"
H_TRANSFER_EXPECTED = "ניוד צפוי"
H_DATE = "תאריך"
H_LAST_UPDATE = "תאריך עדכון אחרון"
H_NOTES = "הערות"
H_TRANSFER_FUND_NUMBER = "מספר קופה מעבירה"

PRODUCT_GROUP_MARKER = "__group_non_pension__"
PRODUCT_GROUP_DETAIL_MARKER = "__group_detail_all__"
PRODUCT_GROUP_DETAIL_ITEMS = {
    "הצעה לביטוח חיים",
    "הצעה לביטוח בריאות",
    "הצעה לביטוח בריאות ומחלות קשות",
    "הצעה לביטוח חיים למשכנתא",
    "הצעה לביטוח חיים משועבד",
}
PRODUCT_GROUP_ITEMS = {
    "הצטרפות לקופת גמל",
    "הצטרפות לקופת גמל עם ניוד",
    "הצטרפות לקרן השתלמות",
    "הצטרפות לקרן השתלמות עם ניוד",
    "הצטרפות לקופת גמל להשקעה",
    "הצטרפות לקופת גמל להשקעה עם ניוד",
}


# ---------- Google Sheets helpers ----------

SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"

_http = None


def get_http():
    global _http
    if _http is not None:
        return _http
    creds_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not creds_json:
        raise RuntimeError("Missing GOOGLE_SERVICE_ACCOUNT_JSON environment variable")
    creds_dict = json.loads(creds_json)
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    _http = AuthorizedSession(creds)
    return _http


def _api_get(params):
    http = get_http()
    resp = http.get(f"{SHEETS_API_BASE}/{SPREADSHEET_ID}", params=params)
    if not resp.ok:
        raise RuntimeError(f"שגיאה מגוגל שיטס: {resp.status_code} {resp.text[:300]}")
    return resp.json()


def _api_put_values(range_, values):
    http = get_http()
    url = f"{SHEETS_API_BASE}/{SPREADSHEET_ID}/values/{quote(range_, safe='')}"
    resp = http.put(
        url,
        params={"valueInputOption": "USER_ENTERED"},
        json={"values": [values]},
    )
    if not resp.ok:
        raise RuntimeError(f"שגיאה בשמירה לגוגל שיטס: {resp.status_code} {resp.text[:300]}")


def _api_values_batch_update(data):
    """data = [{"range": "'tab'!A1", "values": [[...]]}, ...] - writes only those cells."""
    http = get_http()
    resp = http.post(
        f"{SHEETS_API_BASE}/{SPREADSHEET_ID}/values:batchUpdate",
        json={"valueInputOption": "USER_ENTERED", "data": data},
    )
    if not resp.ok:
        raise RuntimeError(f"שגיאה בשמירה לגוגל שיטס: {resp.status_code} {resp.text[:300]}")


def _api_batch_update(requests_body):
    http = get_http()
    resp = http.post(f"{SHEETS_API_BASE}/{SPREADSHEET_ID}:batchUpdate", json={"requests": requests_body})
    if not resp.ok:
        raise RuntimeError(f"שגיאה בעדכון פורמט בגוגל שיטס: {resp.status_code} {resp.text[:300]}")


def col_letter(n):
    """1-indexed column count -> spreadsheet column letter (e.g. 28 -> AB)."""
    result = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result


GREEN_RGB = {"red": 0.573, "green": 0.816, "blue": 0.314}
RED_RGB = {"red": 0.957, "green": 0.263, "blue": 0.212}


def _close_to(color, target, tol=0.03):
    if not color:
        return False
    return (
        abs(color.get("red", 1) - target["red"]) <= tol
        and abs(color.get("green", 1) - target["green"]) <= tol
        and abs(color.get("blue", 1) - target["blue"]) <= tol
    )


def is_green(color):
    """Is this exactly the green we use for 'reported' rows?"""
    return _close_to(color, GREEN_RGB)


def is_red(color):
    """Is this exactly the red we use for 'not relevant' rows?"""
    return _close_to(color, RED_RGB)


def resolve_sheet(sheet_type):
    """Ask Google for the exact tab titles + sheetId and match against our configured name.
    Returns {"title": ..., "sheetId": ...}. Avoids mismatches from hidden characters."""
    target = SHEET_NAMES[sheet_type]
    data = _api_get({"fields": "sheets.properties(title,sheetId)"})
    props = [s["properties"] for s in data.get("sheets", [])]
    for p in props:
        if p["title"].strip() == target.strip():
            return {"title": p["title"], "sheetId": p["sheetId"]}
    titles = ", ".join(p["title"] for p in props)
    raise RuntimeError(
        f"לא נמצא טאב בשם '{target}' בגיליון. הטאבים שנמצאו הם: {titles}"
    )


def fetch_sheet(sheet_type):
    """Returns (headers, rows) where rows is a list of dicts:
    {row_number, values: [...], is_green: bool}
    row_number is 1-indexed as it appears in the actual spreadsheet.

    Uses two lighter API calls instead of one heavy one: values for all
    columns (no formatting), and background color for column A only.
    This keeps memory usage low even on large sheets.
    """
    sheet_info = resolve_sheet(sheet_type)
    sheet_name = sheet_info["title"]

    values_resp = _api_get({
        "ranges": f"'{sheet_name}'",
        "includeGridData": "true",
        "fields": "sheets(data(rowData(values(formattedValue))))",
    })
    color_resp = _api_get({
        "ranges": f"'{sheet_name}'!A:A",
        "includeGridData": "true",
        "fields": "sheets(data(rowData(values(effectiveFormat.backgroundColor))))",
    })

    v_sheets = values_resp.get("sheets", [])
    c_sheets = color_resp.get("sheets", [])
    if not v_sheets:
        return [], []
    v_row_data = v_sheets[0].get("data", [{}])[0].get("rowData", [])
    c_row_data = c_sheets[0].get("data", [{}])[0].get("rowData", []) if c_sheets else []
    if not v_row_data:
        return [], []

    header_cells = v_row_data[0].get("values", [])
    headers = [c.get("formattedValue", "") for c in header_cells]
    num_cols = len(headers)

    rows = []
    for idx, row in enumerate(v_row_data[1:], start=2):
        cells = row.get("values", [])
        if not cells:
            continue
        values = []
        for i in range(num_cols):
            if i < len(cells):
                values.append(cells[i].get("formattedValue", ""))
            else:
                values.append("")
        if not any(v.strip() for v in values):
            continue

        row_color = None
        color_row_idx = idx - 1  # 0-indexed into c_row_data
        if color_row_idx < len(c_row_data):
            c_cells = c_row_data[color_row_idx].get("values", [])
            if c_cells:
                row_color = c_cells[0].get("effectiveFormat", {}).get("backgroundColor")

        rows.append(
            {
                "row_number": idx,
                "values": values,
                "is_green": is_green(row_color),
                "is_red": is_red(row_color),
            }
        )
    return headers, rows


def fetch_headers(sheet_type):
    """Returns just the header row (row 1) - lightweight, used for the new-row form."""
    sheet_name = resolve_sheet(sheet_type)["title"]
    data = _api_get({
        "ranges": f"'{sheet_name}'!1:1",
        "includeGridData": "true",
        "fields": "sheets(data(rowData(values(formattedValue))))",
    })
    sheets = data.get("sheets", [])
    if not sheets:
        return []
    row_data = sheets[0].get("data", [{}])[0].get("rowData", [])
    if not row_data:
        return []
    header_cells = row_data[0].get("values", [])
    return [c.get("formattedValue", "") for c in header_cells]


def create_row(sheet_type, values):
    """Writes the new row into the first fully-empty row right after the
    existing data, instead of relying on the API's automatic 'append'
    detection (which can be unreliable)."""
    headers, rows = fetch_sheet(sheet_type)
    next_row_number = (rows[-1]["row_number"] + 1) if rows else 2
    update_row(sheet_type, next_row_number, values)


def update_row(sheet_type, row_number, values):
    sheet_name = resolve_sheet(sheet_type)["title"]
    last_col = col_letter(len(values))
    range_ = f"'{sheet_name}'!A{row_number}:{last_col}{row_number}"
    _api_put_values(range_, values)


def set_row_color(sheet_type, row_number, num_cols, color_name):
    """Paints (or clears) the background color of an entire row.
    color_name is one of: "green", "red", "none"."""
    sheet_id = resolve_sheet(sheet_type)["sheetId"]
    colors = {
        "green": GREEN_RGB,
        "red": RED_RGB,
        "none": {"red": 1, "green": 1, "blue": 1},
    }
    color = colors.get(color_name, colors["none"])
    requests_body = [
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": row_number - 1,
                    "endRowIndex": row_number,
                    "startColumnIndex": 0,
                    "endColumnIndex": num_cols,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColorStyle": {"rgbColor": color}
                    }
                },
                "fields": "userEnteredFormat.backgroundColorStyle",
            }
        }
    ]
    _api_batch_update(requests_body)


def delete_row(sheet_type, row_number):
    """Deletes an entire row from the sheet (rows below shift up)."""
    sheet_id = resolve_sheet(sheet_type)["sheetId"]
    requests_body = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": sheet_id,
                    "dimension": "ROWS",
                    "startIndex": row_number - 1,
                    "endIndex": row_number,
                }
            }
        }
    ]
    _api_batch_update(requests_body)


def parse_amount(s):
    """Parses a number out of a cell like '50,000' or '₪50000' or '50000.5'.
    Returns 0 if the cell is empty or not a number."""
    if not s:
        return 0
    cleaned = re.sub(r"[^\d.\-]", "", s.strip())
    if not cleaned or cleaned in ("-", "."):
        return 0
    try:
        return float(cleaned)
    except ValueError:
        return 0


def parse_month_key(date_str):
    """Extracts a 'YYYY-MM' key from a date string like '16/08/2026'.
    Returns None if it can't be parsed."""
    if not date_str:
        return None
    s = date_str.strip()
    # Sheets serial number (e.g. 46115) shown as a plain number
    if re.match(r"^\d{5}(\.\d+)?$", s):
        d = datetime.date(1899, 12, 30) + datetime.timedelta(days=int(float(s)))
        return f"{d.year:04d}-{d.month:02d}"
    m = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})$", s)
    if not m:
        return None
    day, month, year = m.groups()
    day, month, year = int(day), int(month), int(year)
    if year < 100:
        year += 2000
    if month > 12 and 1 <= day <= 12:  # typed as mm/dd/yyyy
        month = day
    if not (1 <= month <= 12):
        return None
    return f"{year:04d}-{month:02d}"


# 'פרט' tab: premium columns are fixed by letter, as requested
DETAIL_EXPECTED_COL = 7  # column H  - צפי פרמיה
DETAIL_ACTUAL_COL = 9    # column J  - פרמיה בפועל
# which date decides the month, per metric (detail tab, found by header text)
DETAIL_DATE_EXPECTED = "תאריך שנשלח לחברת הביטוח"  # expected premium: month it was sent to the insurer
DETAIL_DATE_ACTUAL = "תאריך הפקה"                  # actual premium: month it was produced


def detail_actual_month(vals, actual_idx, date_idx_actual, date_idx_expected, last_update_idx):
    """Month of an actual premium in the 'פרט' tab. The production date is the rule; when a row HAS an actual
    premium but no (valid) production date, fall back to the sent-to-insurer date, then to the last-update
    date, so the premium is not silently dropped. Returns (month_key, used_fallback)."""
    def at(i):
        return vals[i] if 0 <= i < len(vals) else ""
    mk = parse_month_key(at(date_idx_actual))
    if mk or parse_amount(at(actual_idx)) <= 0:
        return mk, False
    return (parse_month_key(at(date_idx_expected)) or parse_month_key(at(last_update_idx))), True


def month_matches(month_key, wanted):
    """wanted: 'YYYY-MM' (one month) or 'year:YYYY' (a whole year)."""
    if not month_key:
        return False
    if wanted.startswith("year:"):
        return month_key.startswith(wanted[5:] + "-")
    return month_key == wanted


def build_report(sheet_type="pension"):
    """Aggregates, by month (from the 'תאריך' column) and product, the SUM of the
    numeric values (not a row count).
    pension: ניוד בפועל / ניוד צפוי (by header).  detail: פרמיה בפועל (J) / צפי פרמיה (H)."""
    headers, rows = fetch_sheet(sheet_type)

    product_idx = headers.index(H_PRODUCT) if H_PRODUCT in headers else -1
    date_idx = headers.index(H_DATE) if H_DATE in headers else -1
    date_idx_actual = date_idx_potential = date_idx
    if sheet_type == "detail":
        if len(headers) <= DETAIL_ACTUAL_COL:
            raise RuntimeError("בטאב 'פרט' אין מספיק עמודות (נדרשות עד עמודה J)")
        actual_idx, potential_idx = DETAIL_ACTUAL_COL, DETAIL_EXPECTED_COL
        for need in (DETAIL_DATE_EXPECTED, DETAIL_DATE_ACTUAL):
            if need not in headers:
                raise RuntimeError(f"לא נמצאה עמודה בשם '{need}' בטאב פרט. העמודות שנמצאו: " + ", ".join(h for h in headers if h))
        date_idx_potential = headers.index(DETAIL_DATE_EXPECTED)
        date_idx_actual = headers.index(DETAIL_DATE_ACTUAL)
        date_idx = 0  # unused placeholder, real indexes are per metric
    else:
        actual_idx = headers.index(H_TRANSFER_ACTUAL) if H_TRANSFER_ACTUAL in headers else -1
        potential_idx = headers.index(H_TRANSFER_EXPECTED) if H_TRANSFER_EXPECTED in headers else -1
    if date_idx_actual == -1 or date_idx_potential == -1:
        raise RuntimeError(f"לא נמצאה עמודה בשם '{H_DATE}' בטאב. העמודות שנמצאו: " + ", ".join(h for h in headers if h))

    actual_agg = {}
    potential_agg = {}
    actual_co = {}     # month -> product -> company -> sum
    potential_co = {}
    company_idx = headers.index(H_COMPANY) if H_COMPANY in headers else -1
    fallback_rows = []
    last_upd_idx = headers.index(H_LAST_UPDATE) if H_LAST_UPDATE in headers else -1

    def month_of(vals, di):
        return parse_month_key(vals[di]) if 0 <= di < len(vals) else None

    for r in rows:
        vals = r["values"]
        product = vals[product_idx].strip() if 0 <= product_idx < len(vals) else ""
        if not product:
            product = "לא צוין"
        company = vals[company_idx].strip() if 0 <= company_idx < len(vals) else ""
        company = company or "לא צוינה חברה"

        if sheet_type == "detail":
            mk, used_fb = detail_actual_month(vals, actual_idx, date_idx_actual, date_idx_potential, last_upd_idx)
            if used_fb and mk:
                fallback_rows.append(r["row_number"])
        else:
            mk = month_of(vals, date_idx_actual)
        if mk and 0 <= actual_idx < len(vals):
            amt = parse_amount(vals[actual_idx])
            if amt:
                actual_agg.setdefault(mk, {}).setdefault(product, 0)
                actual_agg[mk][product] += amt
                d = actual_co.setdefault(mk, {}).setdefault(product, {})
                d[company] = d.get(company, 0) + amt
        mk = month_of(vals, date_idx_potential)
        if mk and 0 <= potential_idx < len(vals):
            amt = parse_amount(vals[potential_idx])
            if amt:
                potential_agg.setdefault(mk, {}).setdefault(product, 0)
                potential_agg[mk][product] += amt
                d = potential_co.setdefault(mk, {}).setdefault(product, {})
                d[company] = d.get(company, 0) + amt

    def to_list(agg, co):
        result = []
        for month_key in sorted(agg.keys(), reverse=True):
            products = agg[month_key]
            total = sum(products.values())
            result.append({"month": month_key, "products": products, "total": total,
                           "companies": co.get(month_key, {})})
        return result

    return {
        "actual": to_list(actual_agg, actual_co),
        "potential": to_list(potential_agg, potential_co),
        "columns": {
            "actual": headers[actual_idx] if 0 <= actual_idx < len(headers) else "",
            "potential": headers[potential_idx] if 0 <= potential_idx < len(headers) else "",
        },
        "fallback_rows": fallback_rows,
    }


# ---------- Daily report import (per-company adapters) ----------

# Each company has its own report format. The browser reads the Excel file and
# sends only the columns we need, already translated to these generic keys:
#   id, name, acc (transfer account), amount, transfer_status,
#   join_status, reject_desc, reject_detail
# Adding a company = adding a browser-side adapter (script.js) + an entry here.
DAILY_COMPANIES = {
    "meitav": {
        "label": "מיטב",
        "site_company": "מיטב",  # substring that must appear in the site's 'חברה' column
        "pending_statuses": ["ממתין להפקדה ראשונה", "בתהליך קליטת סדין", "ממתין להעברת כספים"],
        "expected_date_statuses": ["ממתין להעברת כספים"],   # only these get ", ניוד צפוי ב-<date>"
        "unknown_with_expected_date": True,   # any other status that comes with an expected date is written with it
        "reject_word": "דחייה",
        "joined_word": "הקופה נפתחה",
        "joined_deposit_text": "הקופה נפתחה ובוצעה הפקדה ראשונה",
        "joined_pending_text": "הקופה נפתחה וממתינה להפקדה ראשונה",
        "join_only_request": "הצטרפות",  # 'סוג בקשה' of a join-without-transfer row
    },
    # הראל: "דוח ניוד נכנס" - transfers only (no join rows)
    "harel": {
        "label": "הראל",
        "site_company": "הראל",
        "pending_statuses": ["ממתין להפקדה ראשונה", "ניוד בתהליך", "נשלח חוסר לבקשת הניוד",
                             "ממתין להשלמת חוסרי הצטרפות"],
        "pending_with_note": True,          # append the report's remark (הערות) to a pending status
        "with_expected_date": True,         # append the target transfer date (pending rows only)
        "reject_word": "דחייה",
        "reject_transfer_statuses": ["התקבלה דחיה מקופה מעבירה"],  # -> "דחייה <הערות>"
        "closed_statuses": ["העברה בוטלה ע\"י העמית"],              # written as-is
        "closed_prefixes": ["בקשה נסגרה"],                          # written as-is (startswith)
        "joined_word": "הקופה נפתחה",
        "joined_deposit_text": "הקופה נפתחה ובוצעה הפקדה ראשונה",
        "joined_pending_text": "הקופה נפתחה וממתינה להפקדה ראשונה",
        "join_only_request": "הצטרפות",
    },
    # אנליסט: גיליונות "העברות פנימה" / "הצטרפויות" / "הפקדות" (מסלולים כבר מאוחדים בדפדפן)
    "analyst": {
        "label": "אנליסט",
        "site_company": "אנליסט",
        "pending_statuses": [],
        "pending_any": True,                # any other status text is written as-is (pending)
        "with_expected_date": True,         # append the expected transfer date (pending rows only)
        "reject_transfer_statuses": ["נדחתה"],   # -> "דחייה <סיבת ליקוי>"
        "reject_word": "דחייה",
        "joined_word": "הקופה נפתחה",
        "joined_deposit_text": "הקופה נפתחה ובוצעה הפקדה ראשונה",
        "joined_pending_text": "הקופה נפתחה וממתינה להפקדה ראשונה",
        "join_only_request": "הצטרפות",
    },
    # מור: "מעקב יומי תהליכי ניוד והצטרפות" - amount in 'סכום ניוד' => done; any other status as-is
    "mor": {
        "label": "מור",
        "site_company": "מור",
        "pending_statuses": [],
        "pending_any": True,                # any non-empty status text is written as-is (pending)
        "with_expected_date": True,         # append the expected transfer date (pending rows only)
        "reject_word": "דחייה",
        "joined_word": "הקופה נפתחה",
        "joined_deposit_text": "הקופה נפתחה ובוצעה הפקדה ראשונה",
        "joined_pending_text": "הקופה נפתחה וממתינה להפקדה ראשונה",
        "join_only_request": "הצטרפות",
    },
}

# PILOT LOCK: while this list is non-empty, the daily import can preview and
# write ONLY for these IDs, whatever the report or the browser sends.
# To open it to everyone: set the list to [] (or set env DAILY_PILOT_IDS=off).
DAILY_PILOT_IDS = ["239149982", "324190263"]  # ליאם מאיר פרחי, קורל קולדובסקי
_env_pilot = os.environ.get("DAILY_PILOT_IDS")
if _env_pilot is not None:
    DAILY_PILOT_IDS = [] if _env_pilot.strip().lower() in ("", "off") else [
        x for x in re.split(r"[\s,;]+", _env_pilot) if x]


def pilot_lock():
    return {norm_id(x) for x in DAILY_PILOT_IDS if norm_id(x)}


DONE_TEXT = "ניוד בוצע לפי דוח יומי ממוכן"
DEVIATION_TEXT = "בוצע ניוד אבל יש סטייה של יותר מ15%, יש לבדוק מדוע"
DEVIATION_LIMIT = 0.15
MIN_COMMON = 5  # a shared sequence of this many characters is enough to match accounts


def norm_id(s):
    """Digits only, leading zeros dropped (so 066690355 == 66690355)."""
    return re.sub(r"\D", "", s or "").lstrip("0")


def norm_acc(s):
    return re.sub(r"[^0-9A-Za-z֐-׿]", "", s or "").lower()


def accounts_match(a, b, k=MIN_COMMON):
    a, b = norm_acc(a), norm_acc(b)
    if not a or not b:
        return False
    if len(a) < k or len(b) < k:
        return a == b
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return any(short[i:i + k] in long_ for i in range(len(short) - k + 1))


def fmt_amount(x):
    return f"{x:.2f}".rstrip("0").rstrip(".")


def classify_report_row(r, cfg):
    """Returns (kind, text, amount) for a single report row.
    kind: 'done' | 'pending' | 'reject' | 'none'"""
    amount = parse_amount(r.get("amount", ""))
    if amount > 0:
        return "done", DONE_TEXT, amount
    fd = parse_amount(r.get("first_deposit", ""))
    if r.get("no_transfer") and fd > 0:
        # first deposit into a fund that is not in the incoming-transfers sheet = a fund WITHOUT transfer
        return "firstdep", cfg["joined_deposit_text"], fd
    transfer_status = re.sub(r"\s+", " ", (r.get("transfer_status") or "")).strip()
    note = (r.get("reject_desc") or "").strip()
    if transfer_status in cfg["pending_statuses"]:
        text = transfer_status
        if cfg.get("pending_with_note") and note:
            text += " - " + note
        want_exp = cfg.get("with_expected_date") or transfer_status in cfg.get("expected_date_statuses", [])
        exp = (r.get("expected_date") or "").strip() if want_exp else ""
        if exp and re.search(r"\d", exp):
            text += ", ניוד צפוי ב-" + exp
        return "pending", text, 0
    if transfer_status and transfer_status in cfg.get("reject_transfer_statuses", []):
        return "reject", cfg["reject_word"] + (" " + note if note else ""), 0
    if cfg.get("pending_any"):
        parts = [transfer_status] if transfer_status else []
        waiting = "ממתין להפקדה ראשונה"
        # a remark such as "בקשת הניוד ממתינה להפקדה ראשונה" => write 'ממתין להפקדה ראשונה'
        if re.search(r"ממתינ[הת]?\s+להפקדה\s+ראשונה", note) and waiting not in transfer_status:
            parts.append(waiting)
        exp = (r.get("expected_date") or "").strip() if cfg.get("with_expected_date") else ""
        if exp:
            parts.append("ניוד צפוי ב-" + exp)
        if parts:
            return "pending", ", ".join(parts), 0
        return "none", "", 0
    if transfer_status and transfer_status in cfg.get("reject_transfer_statuses", []):
        return "reject", cfg["reject_word"] + (" " + note if note else ""), 0
    if transfer_status and (transfer_status in cfg.get("closed_statuses", [])
                            or any(transfer_status.startswith(p) for p in cfg.get("closed_prefixes", []))):
        return "reject", transfer_status, 0
    if (r.get("join_status") or "").strip() == cfg["reject_word"]:
        desc = (r.get("reject_desc") or "").strip()
        detail = (r.get("reject_detail") or "").strip()
        text = cfg["reject_word"]
        if desc:
            text += " " + desc
        if detail and desc == "אחר":
            text += " - " + detail
        return "reject", text, 0
    # a status we do not know, but the report gives an expected transfer date => the transfer is in process:
    # write the report's own status together with the expected date
    exp = (r.get("expected_date") or "").strip()
    if cfg.get("unknown_with_expected_date") and transfer_status and exp and re.search(r"\d", exp):
        return "pending", transfer_status + ", ניוד צפוי ב-" + exp, 0
    return "none", "", 0


def last_status_text(status_cell):
    """Text of the last line in the status history, without its leading date."""
    lines = [l.strip() for l in (status_cell or "").splitlines() if l.strip()]
    if not lines:
        return ""
    return re.sub(r"^\d{1,2}/\d{1,2}/\d{2,4}\s*-\s*", "", lines[-1]).strip()


def norm_product(s):
    """'הצטרפות לקרן השתלמות עם ניוד' / 'קרן השתלמות' -> 'קרןהשתלמות'"""
    t = re.sub(r"הצטרפות|עם ניוד|מיטב", " ", s or "").strip()
    t = norm_acc(t)
    t = t[1:] if t.startswith("ל") and len(t) > 3 else t
    # "קרן פנסיה" (site) and "פנסיה" (report) are the same product; likewise "קרן השתלמות"
    if "פנסיה" in t:
        return "פנסיה"
    if "השתלמות" in t:
        return "קרןהשתלמות"
    return t


PRODUCT_KEYWORDS = ("קרןהשתלמות", "קופתגמל", "פנסיה")


def product_is_known(norm_prod):
    return any(k in norm_prod for k in PRODUCT_KEYWORDS)


def classify_join_row(r, cfg):
    """Join-only report row -> status text (or '' when there is nothing to write)."""
    st = (r.get("join_status") or "").strip()
    if not st:
        return ""
    if st == cfg["reject_word"]:
        desc = (r.get("reject_desc") or "").strip()
        detail = (r.get("reject_detail") or "").strip()
        text = st + (" " + desc if desc else "")
        if detail and desc == "אחר":
            text += " - " + detail
        return text
    if st == cfg["joined_word"]:
        if (r.get("deposit_date") or "").strip():
            return cfg["joined_deposit_text"]
        return cfg["joined_pending_text"]
    return st


def is_with_transfer(product):
    """'הצטרפות לקרן השתלמות עם ניוד': the production is not finished until the transfer arrives."""
    return bool(re.search(r"עם\s+ניוד", product or ""))


def _dmy(text):
    """'05/10/2026' -> 20261005 (0 when missing)"""
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})", text or "")
    return int(m.group(3)) * 10000 + int(m.group(2)) * 100 + int(m.group(1)) if m else 0


def _req_ord(text):
    """Request date in any of the forms the report shows ('05/10/2026', Sheets serial '46243', ISO) -> sortable int, 0 if none."""
    t = (text or "").strip()
    if re.match(r"^\d{5}(\.\d+)?$", t):
        d = datetime.date(1899, 12, 30) + datetime.timedelta(days=int(float(t)))
        return d.year * 10000 + d.month * 100 + d.day
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t)
    if m:
        return int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3))
    m = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})", t)
    if not m:
        return 0
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000
    if mo > 12 and 1 <= d <= 12:
        d, mo = mo, d
    return y * 10000 + mo * 100 + d if 1 <= mo <= 12 else 0


def fund_key(fund):
    """'033-639-000445743-933-0' (a self-employed deposit track) -> '445743933' + '0': the
    account part, shared by all the tracks of one fund. Short numbers: digits only."""
    parts = [p for p in re.split(r"[-\s]+", (fund or "").strip()) if p]
    if len(parts) >= 5:
        parts = parts[2:]
    return "-".join(re.sub(r"\D", "", p).lstrip("0") or "0" for p in parts)


def product_kind(s):
    n = norm_product(s)
    for k in PRODUCT_KEYWORDS:
        if k in n:
            return k
    return ""


def deposit_info(deposits, rid, site_product):
    """Self-employed first-deposit rule. Returns None when it does not apply, or
    {"ok": True, "amount": sum, "count": n} / {"ok": False, "reason": text}."""
    kind = product_kind(site_product)
    mine = []
    for d in deposits or []:
        if norm_id(d.get("id", "")) != rid or (d.get("status") or "").strip() != "עצמאי":
            continue
        if kind and product_kind(d.get("product", "")) not in ("", kind):
            continue
        if parse_amount(str(d.get("amount", ""))) == 0:
            continue
        mine.append(d)
    if not mine:
        return None
    keys = {fund_key(d.get("fund", "")) for d in mine}
    if len(keys) > 1:
        return {"ok": False, "reason": "הפקדות לכמה קופות שונות: " + " / ".join(sorted(keys))}
    total = round(sum(parse_amount(str(d["amount"])) for d in mine), 2)
    if total <= 0:
        return {"ok": False, "reason": f"סך ההפקדות בגיליון מעקב הפקדות אינו חיובי ({fmt_amount(total)})"}
    return {"ok": True, "amount": total, "count": len(mine)}


def plan_daily_updates(company_key, report_rows, headers, sheet_rows, pilot_ids=None, deposits=None):
    """Pure function: decides what WOULD be written. Never touches Google.

    Only site rows that (a) belong to the company, (b) have an empty
    'ניוד בפועל', (c) are neither green nor red, are considered.
    Returns {"items": [...], "stats": {...}}"""
    cfg = DAILY_COMPANIES[company_key]

    def idx(name):
        return headers.index(name) if name in headers else -1

    i_name, i_company = idx(H_CLIENT_NAME), idx(H_COMPANY)
    i_product, i_tcomp = idx(H_PRODUCT), idx(H_TRANSFER_COMPANY)
    i_fund, i_status = idx(H_TRANSFER_FUND_NUMBER), idx(H_STATUS)
    i_actual = idx(H_TRANSFER_ACTUAL)
    i_expected = idx(H_TRANSFER_EXPECTED)
    for need, i in ((H_TRANSFER_ACTUAL, i_actual), (H_STATUS, i_status), (H_COMPANY, i_company)):
        if i == -1:
            raise RuntimeError(f"לא נמצאה עמודה בשם '{need}' בגיליון")

    def cell(r, i):
        return (r["values"][i] if 0 <= i < len(r["values"]) else "").strip()

    pilot = {norm_id(x) for x in (pilot_ids or []) if norm_id(x)}

    # report rows grouped by id
    by_id = {}
    for n, r in enumerate(report_rows):
        rid = norm_id(r.get("id", ""))
        if not rid or (pilot and rid not in pilot):
            continue
        r = dict(r)
        r["_n"] = n
        by_id.setdefault(rid, []).append(r)

    stats = {"site_rows_total": len(sheet_rows), "skipped_has_actual": 0, "skipped_color": 0,
             "skipped_other_company": 0, "eligible": 0, "id_not_in_report": 0}
    eligible = []
    site_ids = set()
    skip_why = {}  # rid -> why its site rows were not examined

    def why(rid, text):
        skip_why.setdefault(rid, []).append(text)

    for r in sheet_rows:
        rid = norm_id(r["values"][ID_COLUMN_INDEX] if len(r["values"]) > ID_COLUMN_INDEX else "")
        if not rid:
            continue
        site_ids.add(rid)
        if pilot and rid not in pilot:
            continue
        if cfg["site_company"] not in cell(r, i_company):
            stats["skipped_other_company"] += 1
            why(rid, f"שורה {r['row_number']} באתר: החברה היא '{cell(r, i_company)}' ולא '{cfg['site_company']}'")
            continue
        if re.search(r"\d", cell(r, i_actual)):  # text like 'אין ניוד' is not an actual transfer
            stats["skipped_has_actual"] += 1
            why(rid, f"שורה {r['row_number']} באתר: כבר יש ניוד בפועל ({cell(r, i_actual)})")
            continue
        if r["is_green"] or r["is_red"]:
            stats["skipped_color"] += 1
            why(rid, f"שורה {r['row_number']} באתר: צבועה {'בירוק' if r['is_green'] else 'באדום'}")
            continue
        eligible.append((r, rid))
    stats["eligible"] = len(eligible)

    # candidates per site row
    def _is_join_rep(rep):
        req = norm_acc(rep.get("request_type", ""))
        return (req == norm_acc(cfg["join_only_request"])) if req else not norm_acc(rep.get("acc", ""))

    # report join rows already claimed by a site row with a KNOWN product type
    # (a vague row such as "קבלת בעלות" must not steal them)
    claimed = set()
    for r, rid in eligible:
        if re.search(r"\d", cell(r, i_fund)):
            continue
        sp = norm_product(cell(r, i_product))
        if not product_is_known(sp):
            continue
        for rep in by_id.get(rid, []):
            if _is_join_rep(rep) and norm_product(rep.get("product", "")) == sp:
                claimed.add(rep["_n"])

    cands = {}
    usage = {}  # report row n -> list of site row numbers that matched it
    for r, rid in eligible:
        fund = cell(r, i_fund)
        if not re.search(r"\d", fund):
            fund = ""  # e.g. "אין ניוד" = no transfer account => join-only
        found = []
        site_prod = norm_product(cell(r, i_product))
        # an exact account number beats a "similar" one (e.g. ...3959 vs ...3962 share a long prefix)
        def _digits(x):
            return re.sub(r"\D", "", x or "").lstrip("0")
        exact_reps = [rep for rep in by_id.get(rid, []) if fund and _digits(fund) and _digits(fund) == _digits(rep.get("acc", ""))]
        def _common(a, b):  # longest shared run of digits
            a, b, best = _digits(a), _digits(b), 0
            for i in range(len(a)):
                for j in range(len(b)):
                    k = 0
                    while i + k < len(a) and j + k < len(b) and a[i + k] == b[j + k]:
                        k += 1
                    best = max(best, k)
            return best

        loose_reps = []
        if fund and not exact_reps:
            loose_reps = [rep for rep in by_id.get(rid, []) if accounts_match(fund, rep.get("acc", ""))]
            if len(loose_reps) > 1:  # several similar accounts: keep the closest one(s)
                top = max(_common(fund, rep.get("acc", "")) for rep in loose_reps)
                loose_reps = [rep for rep in loose_reps if _common(fund, rep.get("acc", "")) == top]
        # a "with transfer" row whose account is not in the report, but the report has the JOIN (opened fund)
        # for the same product: the join status applies (the transfer itself is not in the report yet)
        join_fallback = []
        has_other_transfer = any(
            norm_acc(x.get("acc", "")) and norm_product(x.get("product", "")) in (site_prod, "")
            for x in by_id.get(rid, []))
        # if the report already holds a transfer for this client+product under ANOTHER account number, the
        # row's own transfer fund is simply not in the report: write nothing (a "fund opened" would be a guess)
        if fund and not exact_reps and not loose_reps and not has_other_transfer and product_is_known(site_prod):
            join_fallback = [rep for rep in by_id.get(rid, [])
                             if (_is_join_rep(rep) or (not re.search(r"\d", rep.get("acc", "") or "")
                                                       and (rep.get("join_status") or "").strip()))
                             and norm_product(rep.get("product", "")) in (site_prod, "")]
        for rep in by_id.get(rid, []):
            if fund and join_fallback:
                if rep in join_fallback:
                    found.append((rep, "join", classify_join_row(rep, cfg), 0))
                continue
            if fund:
                if exact_reps:
                    if rep not in exact_reps:
                        continue
                elif rep not in loose_reps:
                    continue
                kind, text, amount = classify_report_row(rep, cfg)
                found.append((rep, kind, text, amount))
            else:
                # no transfer fund number on the site => a join-only production
                req = norm_acc(rep.get("request_type", ""))
                is_join = (req == norm_acc(cfg["join_only_request"])) if req else not norm_acc(rep.get("acc", ""))
                rep_prod = norm_product(rep.get("product", ""))
                loose_ok = (not product_is_known(site_prod)) and rep["_n"] not in claimed
                if is_join and (not rep_prod or not site_prod or rep_prod == site_prod or loose_ok):
                    found.append((rep, "join", classify_join_row(rep, cfg), 0))
        cands[r["row_number"]] = found
        for rep, *_ in found:
            usage.setdefault(rep["_n"], []).append(r["row_number"])

    items = []
    for r, rid in eligible:
        rn = r["row_number"]
        base = {
            "row_number": rn,
            "id": r["values"][ID_COLUMN_INDEX].strip(),
            "name": cell(r, i_name),
            "product": cell(r, i_product),
            "transfer_company": cell(r, i_tcomp),
            "fund": cell(r, i_fund),
            "has_fund": bool(re.search(r"\d", cell(r, i_fund))),
            "current_status": cell(r, i_status),
        }
        found = cands.get(rn, [])
        if not found and not base["has_fund"]:
            dep = None if is_with_transfer(base["product"]) else deposit_info(deposits, rid, base["product"])
            if dep and dep["ok"]:
                text = cfg["joined_deposit_text"]
                lvl, nt, kd = "warn", (f"עצמאי – {dep['count']} הפקדות באותה קופה בגיליון מעקב הפקדות, בסך "
                                       f"{fmt_amount(dep['amount'])}. אין שורת הצטרפות מתאימה בדוח – בדוק לפני סימון"), "join"
                if last_status_text(base["current_status"]) == text:
                    lvl, nt, kd = "skip", "הסטטוס הזה כבר רשום אחרון בהיסטוריה – לא יתווסף שוב", ""
                base.update(level=lvl, kind=kd, text=text, amount=dep["amount"], note=nt,
                            report=[_rep_view(x) for x in by_id.get(rid, [])])
                items.append(base)
                continue
        if not found:
            if rid in by_id and not base["has_fund"] and all(
                    norm_acc(x.get("acc", "")) and not _is_join_rep(x) for x in by_id[rid]):
                # the report holds only TRANSFER rows (with an account) for this ID – they belong to other site
                # rows (e.g. a pension with transfer), not to this join-only row: nothing to report here
                stats["other_transfer_only"] = stats.get("other_transfer_only", 0) + 1
                continue
            if rid in by_id:
                base.update(level="nomatch", kind="", text="", amount=0,
                            note=("ת.ז קיימת בדוח אבל אף מספר חשבון לא תאם · בדוח: " + " | ".join(
                                f"סוג בקשה '{x.get('request_type', '')}', מוצר '{x.get('product', '')}'" for x in by_id[rid][:3])) if base["has_fund"]
                            else "אין מספר קופה מעבירה (הצטרפות בלבד), ובדוח אין הצטרפות עם אותו סוג מוצר",
                            report=[_rep_view(x) for x in by_id[rid]])
                items.append(base)
            else:
                stats["id_not_in_report"] += 1
            continue

        # several transfer REQUESTS for the same account (e.g. an old rejected/expired one and a new one in
        # process): the newest request (by "תאריך בקשה") is the live one
        req_note = ""
        if base["has_fund"] and len(found) > 1:
            ords = [_req_ord(f[0].get("request_date")) for f in found]
            if all(ords) and len(set(ords)) > 1:
                latest = max(ords)
                keep = [f for f, o in zip(found, ords) if o == latest]
                older = sorted({(f[0].get("transfer_status") or f[0].get("join_status") or "").split(" - ")[0][:40]
                                for f, o in zip(found, ords) if o != latest} - {""})
                d = latest
                req_note = (f"בדוח כמה בקשות ניוד לאותו חשבון – נבחרה הבקשה האחרונה (מתאריך {d % 100:02d}/{d // 100 % 100:02d}/{d // 10000})"
                            + (": בבקשה ישנה יותר – " + " / ".join(older) if older else ""))
                found = keep
        if not base["has_fund"] or all(f[1] == "join" for f in found):
            pick_note = ""
            if len({f[2] for f in found}) > 1 and all(_dmy(f[0].get("event_date")) for f in found):
                # conflicting statuses: the LATEST one in the report wins
                latest = max(_dmy(f[0]["event_date"]) for f in found)
                winners = [f for f in found if _dmy(f[0]["event_date"]) == latest]
                if len({f[2] for f in winners}) == 1:
                    others = sorted({f[2] for f in found if f not in winners and f[2]})
                    pick_note = (f"בדוח כמה סטטוסים לאותה הצטרפות – נבחר המאוחר ביותר ({winners[0][0]['event_date']})"
                                 + (": בדוח גם " + " / ".join(others) if others else ""))
                    found = winners
            texts = {f[2] for f in found}
            report_view = [_rep_view(f[0]) for f in found]
            if texts == {""}:
                level, note = "review", "נמצאה הצטרפות בדוח אבל אין בה סטטוס בהצטרפות – אין מה לעדכן"
                kind, text = "", ""
            elif len(texts) > 1:
                level, note = "review", "כמה שורות הצטרפות שונות לאותה ת.ז ולאותו מוצר: " + " / ".join(sorted(t for t in texts if t))
                kind, text = "", ""
            else:
                kind, text = "join", texts.pop()
                level, note = ("warn", pick_note) if pick_note else ("ok", "")
                if not product_is_known(norm_product(base["product"])):
                    level, note = "warn", "סוג המוצר באתר (" + base["product"] + ") לא מזוהה כגמל/השתלמות/פנסיה – ההתאמה לפי ת.ז בלבד. בדוק לפני סימון"
                if len(found) > 1:
                    level, note = "warn", (note + " · " if note else "") + f"{len(found)} שורות הצטרפות זהות בדוח"
                elif any(len(usage.get(f[0]["_n"], [])) > 1 for f in found):
                    level, note = "warn", "שורת דוח אחת מתאימה ליותר משורה אחת באתר (אותו מוצר)"
                if last_status_text(base["current_status"]) == text:
                    level, note, kind = "skip", "הסטטוס הזה כבר רשום אחרון בהיסטוריה – לא יתווסף שוב", ""
            amount = 0
            dep = deposit_info(deposits, rid, base["product"]) if (kind == "join" and not is_with_transfer(base["product"])) else None
            if dep and not text.startswith(cfg["reject_word"]):
                if dep["ok"]:
                    text, amount = cfg["joined_deposit_text"], dep["amount"]
                    note = (note + " · " if note else "") + (
                        f"עצמאי – {dep['count']} הפקדות באותה קופה בגיליון מעקב הפקדות, בסך {fmt_amount(amount)}")
                    if level == "skip":
                        level = "ok"
                else:
                    level, note = "warn", (note + " · " if note else "") + dep["reason"] + " – הסכום לא נכתב"
            if kind == "join" and not amount and not is_with_transfer(base["product"]) and text == cfg["joined_deposit_text"]:
                fd_reps = [f[0] for f in found if f[0].get("no_transfer") and parse_amount(f[0].get("first_deposit", "")) > 0]
                if fd_reps:
                    amount = round(sum(parse_amount(x["first_deposit"]) for x in fd_reps), 2)
                    note = (note + " · " if note else "") + ("הפקדה ראשונה בקופה ללא ניוד (אין לה ניוד בדוח). "
                                                              f"סכום ההפקדה ({fmt_amount(amount)}) יירשם בניוד בפועל")
                    if len(fd_reps) > 1:
                        level = "warn"
                        note += f" · {len(fd_reps)} שורות הפקדה ראשונה"
                    elif level == "skip":
                        level = "ok"
            if kind == "join" and not amount and last_status_text(base["current_status"]) == text:
                level, note, kind = "skip", "הסטטוס הזה כבר רשום אחרון בהיסטוריה – לא יתווסף שוב", ""
            base.update(level=level, kind=kind, text=text, amount=amount, note=note, report=report_view)
            items.append(base)
            continue

        done = [f for f in found if f[1] == "done"]
        pending = [f for f in found if f[1] == "pending"]
        reject = [f for f in found if f[1] == "reject"]
        none_ = [f for f in found if f[1] == "none"]
        firstdep = [f for f in found if f[1] == "firstdep"]
        report_view = [_rep_view(f[0]) for f in found]
        level, kind, text, amount, note = "ok", "", "", 0, ""

        if done:
            kind, text = "done", DONE_TEXT
            amount = round(sum(f[3] for f in done), 2)
            expected = parse_amount(cell(r, i_expected))
            base["expected"] = fmt_amount(expected) if expected > 0 else ""
            deviation = None
            if expected > 0:
                deviation = abs(amount - expected) / expected
                if deviation > DEVIATION_LIMIT:
                    text = DEVIATION_TEXT
            shared = [f for f in done if len(usage.get(f[0]["_n"], [])) > 1]
            if shared:
                level, kind, text, amount = "review", "", "", 0
                note = "שורת דוח אחת מתאימה ליותר משורה אחת באתר – לא ניתן לשייך סכום. לבדיקה ידנית"
            elif len(done) > 1:
                level = "warn"
                note = f"סכום של {len(done)} שורות בדוח עם אותו חשבון: " + " + ".join(
                    fmt_amount(f[3]) for f in done)
            if kind == "done" and text == DEVIATION_TEXT:
                level = "warn"
                dnote = (f"סטייה של {deviation * 100:.0f}% – ניוד צפוי {fmt_amount(expected)}, "
                         f"בדוח {fmt_amount(amount)}. השורה לא תיצבע בירוק")
                note = (note + " · " if note else "") + dnote
        elif firstdep:
            kind, text = "join", cfg["joined_deposit_text"]
            if is_with_transfer(base["product"]):
                amount = 0
                level, note = "warn", "הפקדה ראשונה, אבל המוצר באתר הוא 'עם ניוד' – הסכום לא נכתב ולא תיצבע בירוק"
            else:
                amount = round(sum(f[3] for f in firstdep), 2)
                note = ("הפקדה ראשונה בקופה ללא ניוד (אין לה ניוד בדוח). "
                        f"סכום ההפקדה ({fmt_amount(amount)}) יירשם בניוד בפועל")
            if len(firstdep) > 1:
                level, note = "warn", note + f" · {len(firstdep)} שורות הפקדה ראשונה באותו חשבון"
            elif any(len(usage.get(f[0]["_n"], [])) > 1 for f in firstdep):
                level, note = "warn", note + " · שורת דוח אחת מתאימה ליותר משורה אחת באתר"
        elif pending:
            texts = {f[2] for f in pending}
            if len(texts) > 1:
                level, note = "review", "בדוח כמה סטטוסים שונים לאותו חשבון: " + " / ".join(sorted(texts))
            else:
                kind, text = "pending", pending[0][2]
                if len(pending) > 1:
                    level, note = "warn", f"{len(pending)} שורות בדוח עם אותו סטטוס"
        elif reject:
            texts = {f[2] for f in reject}
            if len(texts) > 1:
                level, note = "review", "כמה דחיות שונות לאותו חשבון: " + " / ".join(sorted(texts))
            else:
                kind, text = "reject", reject[0][2]
                if len(reject) > 1:
                    level, note = "warn", f"{len(reject)} שורות דחייה זהות בדוח"
        else:
            level = "review"
            note = "נמצאה התאמה, אבל אין בדוח סכום בפועל וגם הסטטוס אינו אחד מהמוגדרים – אין מה לעדכן"

        # a mix of outcomes (e.g. one fund moved, another rejected) deserves a look
        if level == "ok" and kind and (len({f[1] for f in found if f[1] != "none"}) > 1):
            level = "warn"
            note = "בדוח יש גם שורות מסוג אחר לאותו חשבון (למשל דחייה לצד ניוד שבוצע) – נבחר הניוד שבוצע"

        if kind and last_status_text(base["current_status"]) == text and not (kind == "join" and amount > 0):
            level, note = "skip", "הסטטוס הזה כבר רשום אחרון בהיסטוריה – לא יתווסף שוב"
            kind = ""

        if req_note:
            note = req_note + (" · " + note if note else "")
            if level == "ok":
                level = "warn"
        base.update(level=level, kind=kind, text=text, amount=amount, note=note, report=report_view)
        items.append(base)

    for x in items:
        x["green"] = bool(x.get("kind")) and should_paint_green(x["kind"], x.get("text", ""))
        if x["green"] and x["kind"] == "join" and is_with_transfer(x.get("product", "")):
            x["green"] = False  # "עם ניוד": the transfer has not arrived yet
            x["note"] = ((x.get("note") or "") + " · " if x.get("note") else "") + "הצטרפות עם ניוד שעוד לא בוצע – לא תיצבע בירוק"
            if x["level"] == "ok":
                x["level"] = "warn"
    items.sort(key=lambda x: x["row_number"])
    # report ids that got no card at all, with the reason
    handled = {norm_id(x["id"]) for x in items}
    unhandled, seen = [], set()
    for rep in report_rows:
        rid = norm_id(rep.get("id", ""))
        if not rid or rid in handled or rid in seen:
            continue
        seen.add(rid)
        if pilot and rid not in pilot:
            reason = "מחוץ לרשימת הפיילוט"
        elif rid in skip_why:
            reason = " · ".join(skip_why[rid])
        elif rid not in site_ids:
            reason = "ת.ז לא קיימת בגיליון באתר"
        else:
            reason = "אין בגיליון באתר שורה שנבדקה"
        mine = [x for x in report_rows if norm_id(x.get("id", "")) == rid]
        unhandled.append({
            "id": rep.get("id", ""), "name": rep.get("name", ""), "reason": reason,
            "report": [_rep_view(x) for x in mine][:4],
        })
    stats["unhandled"] = len(unhandled)
    stats["will_write"] = sum(1 for x in items if x["level"] in ("ok", "warn") and x["kind"])
    return {"items": items, "stats": stats, "unhandled": unhandled}


def _rep_view(rep):
    return {
        "name": rep.get("name", ""),
        "acc": rep.get("acc", ""),
        "amount": rep.get("amount", "") or rep.get("first_deposit", ""),
        "transfer_status": rep.get("transfer_status", ""),
        "join_status": rep.get("join_status", ""),
        "reject_desc": rep.get("reject_desc", ""),
    }


def should_paint_green(kind, text):
    """Green = 'reported/finished': a transfer with an actual amount, or a join
    where the account was opened AND the first deposit was made."""
    if kind == "done":
        if text == DEVIATION_TEXT:
            return False  # needs a look - keep it in the update list
        return True
    return kind == "join" and any(c["joined_deposit_text"] == text for c in DAILY_COMPANIES.values())


def paint_rows_green(rows, num_cols):
    sheet_id = resolve_sheet("pension")["sheetId"]
    requests_body = [
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": rn - 1, "endRowIndex": rn,
                          "startColumnIndex": 0, "endColumnIndex": num_cols},
                "cell": {"userEnteredFormat": {"backgroundColorStyle": {"rgbColor": GREEN_RGB}}},
                "fields": "userEnteredFormat.backgroundColorStyle",
            }
        }
        for rn in rows
    ]
    if requests_body:
        _api_batch_update(requests_body)


def apply_daily_updates(items, today):
    """Writes ONLY the chosen cells, after re-reading the sheet and re-checking
    every safety condition. Returns a per-row result list."""
    sheet_info = resolve_sheet("pension")
    title = sheet_info["title"]
    headers, rows = fetch_sheet("pension")
    by_row = {r["row_number"]: r for r in rows}

    def idx(name):
        return headers.index(name) if name in headers else -1

    i_status, i_actual, i_last = idx(H_STATUS), idx(H_TRANSFER_ACTUAL), idx(H_LAST_UPDATE)
    i_product = idx(H_PRODUCT)
    if min(i_status, i_actual, i_last) == -1:
        raise RuntimeError("חסרה אחת העמודות: סטטוס הפקה / ניוד בפועל / תאריך עדכון אחרון")

    results, data, green_rows = [], [], []
    for it in items:
        rn = it.get("row_number")
        res = {"row_number": rn, "name": it.get("name", ""), "ok": False, "msg": ""}
        results.append(res)
        r = by_row.get(rn)
        text = (it.get("text") or "").strip()
        kind = it.get("kind")
        if not r or not text or kind not in ("done", "pending", "reject", "join"):
            res["msg"] = "נתונים לא תקינים / השורה לא נמצאה"
            continue
        if norm_id(r["values"][ID_COLUMN_INDEX]) != norm_id(it.get("id", "")):
            res["msg"] = "הת.ז בשורה השתנתה מאז התצוגה המקדימה – לא נכתב"
            continue
        if re.search(r"\d", r["values"][i_actual] or ""):
            res["msg"] = "כבר יש ערך בניוד בפועל – לא נכתב"
            continue
        if r["is_green"] or r["is_red"]:
            res["msg"] = "השורה צבועה – לא נכתב"
            continue
        existing = r["values"][i_status] or ""
        if last_status_text(existing) == text:
            res["msg"] = "הסטטוס כבר רשום – לא נכתב"
            continue
        new_status = (existing.rstrip() + "\n" if existing.strip() else "") + f"{today}-{text}"
        cells = [(i_status, new_status), (i_last, today)]
        with_transfer = kind == "join" and 0 <= i_product < len(r["values"]) and is_with_transfer(r["values"][i_product])
        amount = parse_amount(str(it.get("amount", "")))
        if kind == "done" and amount <= 0:
            res["msg"] = "סכום לא תקין – לא נכתב"
            continue
        if kind == "done" or (kind == "join" and amount > 0 and not with_transfer):
            cells.append((i_actual, fmt_amount(amount)))
        for ci, val in cells:
            data.append({"range": f"'{title}'!{col_letter(ci + 1)}{rn}", "values": [[val]]})
        res["ok"], res["msg"] = True, "נכתב"
        if should_paint_green(kind, text) and not with_transfer:
            green_rows.append(rn)
            res["msg"] = "נכתב וצבוע בירוק"
    if data:
        _api_values_batch_update(data)
    if green_rows:
        # separate call, AFTER the values (a value write must not undo the colour)
        paint_rows_green(green_rows, len(headers))
    return results


# ---------- Auth ----------


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if SITE_PASSWORD and not session.get("authed"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)

    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    if not SITE_PASSWORD:
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        if request.form.get("password") == SITE_PASSWORD:
            session["authed"] = True
            return redirect(url_for("index"))
        error = "סיסמה שגויה"
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.pop("authed", None)
    return redirect(url_for("login"))


# ---------- Routes ----------


@app.route("/")
@login_required
def index():
    return render_template("index.html")


@app.route("/api/search", methods=["POST"])
@login_required
def api_search():
    data = request.get_json(force=True)
    sheet_type = data.get("sheet_type")
    search_by = data.get("search_by", "tz")
    query = (data.get("query") or "").strip()
    mode = data.get("mode")

    if sheet_type not in SHEET_NAMES:
        return jsonify({"error": "סוג גיליון לא תקין"}), 400
    if not query:
        return jsonify({"error": "יש להזין ערך לחיפוש"}), 400

    try:
        headers, rows = fetch_sheet(sheet_type)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    if search_by == "company":
        if H_COMPANY not in headers:
            return jsonify({"error": f"לא נמצאה עמודה בשם '{H_COMPANY}'"}), 500
        idx = headers.index(H_COMPANY)
        q = query.lower()
        matched = [r for r in rows if r["values"] and q in r["values"][idx].lower()]
    elif search_by == "agent":
        norm_h = [re.sub(r"\s+", " ", h or "").strip() for h in headers]
        if H_AGENT not in norm_h:
            return jsonify({"error": f"לא נמצאה עמודה בשם '{H_AGENT}'"}), 500
        idx = norm_h.index(H_AGENT)
        q = re.sub(r"\s+", " ", query).strip()
        # exact name: "מתן" must not also return "מתן אביה" / "מתן יוסי"
        matched = [r for r in rows if r["values"] and len(r["values"]) > idx
                   and re.sub(r"\s+", " ", r["values"][idx]).strip() == q]
    elif search_by == "name":
        if H_CLIENT_NAME not in headers:
            return jsonify({"error": f"לא נמצאה עמודה בשם '{H_CLIENT_NAME}'"}), 500
        idx = headers.index(H_CLIENT_NAME)
        q = query.lower()
        matched = [r for r in rows if r["values"] and q in r["values"][idx].lower()]
    elif search_by == "product":
        if H_PRODUCT not in headers:
            return jsonify({"error": f"לא נמצאה עמודה בשם '{H_PRODUCT}'"}), 500
        idx = headers.index(H_PRODUCT)
        if query == PRODUCT_GROUP_MARKER:
            matched = [
                r for r in rows if r["values"] and r["values"][idx].strip() in PRODUCT_GROUP_ITEMS
            ]
        elif query == PRODUCT_GROUP_DETAIL_MARKER:
            # all insurance products together: the 5 known products, plus any other product typed via "אחר"
            matched = [r for r in rows if r["values"] and len(r["values"]) > idx and r["values"][idx].strip()]
        else:
            matched = [r for r in rows if r["values"] and r["values"][idx].strip() == query]

    else:
        # leading zeros are ignored on both sides: 66690355 finds 066690355 (and vice versa)
        q = norm_id(query)
        matched = [
            r for r in rows
            if q and len(r["values"]) > ID_COLUMN_INDEX and norm_id(r["values"][ID_COLUMN_INDEX]) == q
        ] if q else []

    if search_by in ("product", "company", "agent"):
        month = (data.get("month") or "").strip()
        if month:
            # pension: one date column; detail ("פרט"): sent-to-insurer date or production date
            want = [H_DATE] if sheet_type == "pension" else [DETAIL_DATE_EXPECTED, DETAIL_DATE_ACTUAL]
            date_idxs = [headers.index(h) for h in want if h in headers]
            if not date_idxs:
                return jsonify({"error": "לא נמצאה עמודת תאריך: " + " / ".join(want)}), 500
            matched = [
                r for r in matched
                if r["values"] and any(
                    i < len(r["values"]) and month_matches(parse_month_key(r["values"][i]), month) for i in date_idxs
                )
            ]

    if mode == "update":
        matched = [r for r in matched if not r["is_green"] and not r["is_red"]]

    return jsonify({"headers": headers, "rows": matched})


# ---------- custom status options (shared between devices: stored in a tab of the same spreadsheet) ----------
STATUS_TAB = "סטטוסים מותאמים"


def _status_tab_exists():
    meta = _api_get({"fields": "sheets.properties.title"})
    return any(sh["properties"]["title"] == STATUS_TAB for sh in meta.get("sheets", []))


def _ensure_status_tab():
    if _status_tab_exists():
        return
    _api_batch_update([{"addSheet": {"properties": {"title": STATUS_TAB, "rightToLeft": True}}}])
    _api_put_values(f"'{STATUS_TAB}'!A1:B1", ["סוג גיליון", "סטטוס"])


def read_custom_statuses():
    """-> list of (sheet_type, text); empty when the tab does not exist yet."""
    if not _status_tab_exists():
        return []
    http = get_http()
    url = f"{SHEETS_API_BASE}/{SPREADSHEET_ID}/values/{quote(chr(39) + STATUS_TAB + chr(39) + '!A2:B', safe='')}"
    resp = http.get(url)
    if not resp.ok:
        raise RuntimeError(f"שגיאה מגוגל שיטס: {resp.status_code} {resp.text[:300]}")
    out = []
    for row in resp.json().get("values", []):
        if len(row) >= 2 and row[0] in SHEET_NAMES and row[1].strip():
            out.append((row[0], row[1].strip()))
    return out


def _write_custom_statuses(items):
    http = get_http()
    rng = quote(f"'{STATUS_TAB}'!A2:B", safe="")
    http.post(f"{SHEETS_API_BASE}/{SPREADSHEET_ID}/values/{rng}:clear", json={})
    if items:
        resp = http.put(
            f"{SHEETS_API_BASE}/{SPREADSHEET_ID}/values/{quote(f'{chr(39)}{STATUS_TAB}{chr(39)}!A2:B{len(items) + 1}', safe='')}",
            params={"valueInputOption": "RAW"},
            json={"values": [[t, x] for t, x in items]},
        )
        if not resp.ok:
            raise RuntimeError(f"שגיאה בשמירה לגוגל שיטס: {resp.status_code} {resp.text[:300]}")


@app.route("/api/status_options", methods=["GET"])
@login_required
def api_status_options():
    try:
        items = read_custom_statuses()
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({k: [x for t, x in items if t == k] for k in SHEET_NAMES})


@app.route("/api/status_options/add", methods=["POST"])
@login_required
def api_status_options_add():
    data = request.get_json(force=True)
    sheet_type, text = data.get("sheet_type"), re.sub(r"\s+", " ", (data.get("text") or "")).strip()
    if sheet_type not in SHEET_NAMES or not text:
        return jsonify({"error": "נתונים חסרים"}), 400
    if len(text) > 200:
        return jsonify({"error": "הטקסט ארוך מדי"}), 400
    try:
        _ensure_status_tab()
        items = read_custom_statuses()
        if (sheet_type, text) not in items:
            items.append((sheet_type, text))
            _write_custom_statuses(items)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({k: [x for t, x in items if t == k] for k in SHEET_NAMES})


@app.route("/api/status_options/delete", methods=["POST"])
@login_required
def api_status_options_delete():
    data = request.get_json(force=True)
    sheet_type, text = data.get("sheet_type"), (data.get("text") or "").strip()
    try:
        items = [it for it in read_custom_statuses() if it != (sheet_type, text)]
        _write_custom_statuses(items)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({k: [x for t, x in items if t == k] for k in SHEET_NAMES})


@app.route("/api/headers", methods=["POST"])
@login_required
def api_headers():
    data = request.get_json(force=True)
    sheet_type = data.get("sheet_type")
    if sheet_type not in SHEET_NAMES:
        return jsonify({"error": "סוג גיליון לא תקין"}), 400
    try:
        headers = fetch_headers(sheet_type)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"headers": headers})


@app.route("/api/create_row", methods=["POST"])
@login_required
def api_create_row():
    data = request.get_json(force=True)
    sheet_type = data.get("sheet_type")
    values = data.get("values")

    if sheet_type not in SHEET_NAMES:
        return jsonify({"error": "סוג גיליון לא תקין"}), 400
    if not isinstance(values, list):
        return jsonify({"error": "נתונים חסרים"}), 400

    try:
        create_row(sheet_type, values)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/api/report", methods=["POST"])
@login_required
def api_report():
    body = request.get_json(silent=True) or {}
    sheet_type = body.get("sheet_type", "pension")
    if sheet_type not in SHEET_NAMES:
        return jsonify({"error": "סוג גיליון לא תקין"}), 400
    try:
        data = build_report(sheet_type)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify(data)


# ---------- Gap explanation (expected vs actual) ----------
HEB_MONTHS = ["ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני", "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"]


def month_label(key):
    try:
        y, m = key.split("-")
        return f"{HEB_MONTHS[int(m) - 1]} {y}"
    except (ValueError, IndexError, AttributeError):
        return key or "ללא תאריך"


def explain_gap(sheet_type, month, product_scope, company=""):
    """Explains, row by row, why the actual total of a month differs from the expected one.
    Every row falls into exactly one bucket, and the buckets' signed amounts add up to (actual - expected):
      both      expected and actual in this month, different amounts   -> (a - e)
      not_done  expected this month, nothing actual (red = rejected)   -> -e
      moved     expected this month, actual dated in another month     -> -e
      extra     actual this month without an expected in this month   -> +a"""
    headers, rows = fetch_sheet(sheet_type)
    pi = headers.index(H_PRODUCT) if H_PRODUCT in headers else -1
    if sheet_type == "detail":
        ai, ei = DETAIL_ACTUAL_COL, DETAIL_EXPECTED_COL
        for need in (DETAIL_DATE_EXPECTED, DETAIL_DATE_ACTUAL):
            if need not in headers:
                raise RuntimeError(f"לא נמצאה עמודה בשם '{need}'")
        dai, dei = headers.index(DETAIL_DATE_ACTUAL), headers.index(DETAIL_DATE_EXPECTED)
        lui = headers.index(H_LAST_UPDATE) if H_LAST_UPDATE in headers else -1
        unit_pl, unit_one = "הפקות", "הפקה"
    else:
        ai = headers.index(H_TRANSFER_ACTUAL) if H_TRANSFER_ACTUAL in headers else -1
        ei = headers.index(H_TRANSFER_EXPECTED) if H_TRANSFER_EXPECTED in headers else -1
        if H_DATE not in headers:
            raise RuntimeError(f"לא נמצאה עמודה בשם '{H_DATE}'")
        dai = dei = headers.index(H_DATE)
        lui = -1
        unit_pl, unit_one = "ניודים", "ניוד"
    name_i = headers.index(H_CLIENT_NAME) if H_CLIENT_NAME in headers else -1
    id_i = ID_COLUMN_INDEX
    st_i = headers.index(H_STATUS) if H_STATUS in headers else -1

    def val(vals, i):
        return vals[i] if 0 <= i < len(vals) else ""

    ci = headers.index(H_COMPANY) if H_COMPANY in headers else -1

    def in_period(mk):
        """month = 'YYYY-MM' (one month), 'YYYY' (a whole year) or 'all'"""
        if not mk:
            return False
        if month == "all":
            return True
        if re.fullmatch(r"\d{4}", month):
            return mk.startswith(month + "-")
        return mk == month

    buckets = {k: [] for k in ("both", "not_done_red", "not_done_open", "moved", "extra_none", "extra_other")}
    exp_total = act_total = 0.0
    for r in rows:
        vals = r["values"]
        prod = val(vals, pi).strip() or "לא צוין"
        if product_scope == "__group__":
            if prod not in PRODUCT_GROUP_ITEMS:
                continue
        elif product_scope not in ("", "__all__") and prod != product_scope:
            continue
        if company:
            if (val(vals, ci).strip() or "לא צוינה חברה") != company:
                continue
        e, a = parse_amount(val(vals, ei)), parse_amount(val(vals, ai))
        em = parse_month_key(val(vals, dei))
        if sheet_type == "detail":
            am, used_fb = detail_actual_month(vals, ai, dai, dei, lui)
        else:
            am, used_fb = parse_month_key(val(vals, dai)), False
        in_e = e > 0 and in_period(em)
        in_a = a > 0 and in_period(am)
        if in_e:
            exp_total += e
        if in_a:
            act_total += a
        if not in_e and not in_a:
            continue
        item = {
            "row": r["row_number"], "name": val(vals, name_i).strip(), "id": val(vals, id_i).strip(),
            "product": prod, "expected": round(e, 2), "actual": round(a, 2),
            "status": last_status_text(val(vals, st_i)), "other_month": "", "no_prod_date": used_fb,
        }
        if in_e and in_a:
            item["delta"] = round(a - e, 2)
            if abs(a - e) >= 0.5:
                buckets["both"].append(item)
        elif in_e and a <= 0:
            item["delta"] = round(-e, 2)
            buckets["not_done_red" if r.get("is_red") else "not_done_open"].append(item)
        elif in_e:
            item["delta"] = round(-e, 2)
            item["other_month"] = month_label(am) if am else "ללא תאריך"
            buckets["moved"].append(item)
        else:  # in_a only
            item["delta"] = round(a, 2)
            if e > 0:
                item["other_month"] = month_label(em) if em else "ללא תאריך"
                buckets["extra_other"].append(item)
            else:
                buckets["extra_none"].append(item)

    texts = {
        "both": f"{unit_pl} שבוצעו בסכום שונה מהצפי",
        "not_done_red": f"{unit_pl} שהיו צפויים החודש ונדחו (מסומנות באדום)",
        "not_done_open": f"{unit_pl} שהיו צפויים החודש ועדיין לא בוצעו",
        "moved": f"{unit_pl} שהיו צפויים החודש אך בוצעו בחודש אחר",
        "extra_none": f"{unit_pl} שבוצעו החודש בלי שהיה להם צפי",
        "extra_other": f"{unit_pl} שבוצעו החודש אך נצפו בחודש אחר",
    }
    out = []
    for key in ("not_done_open", "not_done_red", "moved", "both", "extra_other", "extra_none"):
        items = buckets[key]
        if not items:
            continue
        items.sort(key=lambda x: abs(x["delta"]), reverse=True)
        out.append({
            "key": key, "text": texts[key], "count": len(items),
            "amount": round(sum(x["delta"] for x in items), 2),
            "rows": items, "more": 0,
        })
    out.sort(key=lambda b: abs(b["amount"]), reverse=True)
    gap = act_total - exp_total
    return {
        "month": month, "month_label": (month_label(month) if re.fullmatch(r"\d{4}-\d{2}", month) else ("כל התקופה" if month == "all" else "שנת " + month)), "expected": round(exp_total, 2), "actual": round(act_total, 2),
        "gap": round(gap, 2), "gap_pct": round(gap / exp_total * 100, 1) if exp_total else None,
        "buckets": out, "unit": unit_pl,
    }


@app.route("/api/report/explain", methods=["POST"])
@login_required
def api_report_explain():
    body = request.get_json(silent=True) or {}
    sheet_type = body.get("sheet_type", "pension")
    month = (body.get("month") or "").strip()
    if sheet_type not in SHEET_NAMES or not re.match(r"^(\d{4}(-\d{2})?|all)$", month):
        return jsonify({"error": "נתונים לא תקינים"}), 400
    try:
        return jsonify(explain_gap(sheet_type, month, (body.get("product") or "").strip(), (body.get("company") or "").strip()))
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/update", methods=["POST"])
@login_required
def api_update():
    data = request.get_json(force=True)
    sheet_type = data.get("sheet_type")
    row_number = data.get("row_number")
    values = data.get("values")

    if sheet_type not in SHEET_NAMES:
        return jsonify({"error": "סוג גיליון לא תקין"}), 400
    if not row_number or not isinstance(values, list):
        return jsonify({"error": "נתונים חסרים"}), 400

    try:
        update_row(sheet_type, row_number, values)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/api/mark_row", methods=["POST"])
@login_required
def api_mark_row():
    data = request.get_json(force=True)
    sheet_type = data.get("sheet_type")
    row_number = data.get("row_number")
    num_cols = data.get("num_cols")
    color = data.get("color", "none")

    if sheet_type not in SHEET_NAMES:
        return jsonify({"error": "סוג גיליון לא תקין"}), 400
    if not row_number or not num_cols:
        return jsonify({"error": "נתונים חסרים"}), 400
    if color not in ("green", "red", "none"):
        return jsonify({"error": "צבע לא תקין"}), 400

    try:
        set_row_color(sheet_type, row_number, num_cols, color)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/api/delete_row", methods=["POST"])
@login_required
def api_delete_row():
    data = request.get_json(force=True)
    sheet_type = data.get("sheet_type")
    row_number = data.get("row_number")

    if sheet_type not in SHEET_NAMES:
        return jsonify({"error": "סוג גיליון לא תקין"}), 400
    if not row_number:
        return jsonify({"error": "נתונים חסרים"}), 400

    try:
        delete_row(sheet_type, row_number)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/api/daily/preview", methods=["POST"])
@login_required
def api_daily_preview():
    """Dry run: reads the sheet, decides what would be written, writes NOTHING."""
    data = request.get_json(force=True)
    company = data.get("company")
    rows = data.get("rows")
    if company not in DAILY_COMPANIES:
        return jsonify({"error": "חברה לא נתמכת"}), 400
    if not isinstance(rows, list) or not rows:
        return jsonify({"error": "לא התקבלו שורות מהדוח"}), 400
    try:
        headers, sheet_rows = fetch_sheet("pension")
        lock = pilot_lock()
        pilot = sorted(lock) if lock else data.get("pilot_ids")
        result = plan_daily_updates(company, rows, headers, sheet_rows, pilot, data.get("deposits"))
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    result["stats"]["pilot_locked"] = sorted(lock)
    result["stats"]["report_rows"] = len(rows)
    return jsonify(result)


@app.route("/api/daily/apply", methods=["POST"])
@login_required
def api_daily_apply():
    data = request.get_json(force=True)
    items = data.get("items")
    today = (data.get("today") or "").strip()
    if not isinstance(items, list) or not items:
        return jsonify({"error": "לא נבחרו שורות"}), 400
    if not re.match(r"^\d{2}/\d{2}/\d{4}$", today):
        return jsonify({"error": "תאריך לא תקין"}), 400
    lock = pilot_lock()
    if lock and any(norm_id(it.get("id", "")) not in lock for it in items):
        return jsonify({"error": "מצב פיילוט: מותר לעדכן רק את הת.ז שהוגדרו לפיילוט"}), 403
    try:
        results = apply_daily_updates(items, today)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"results": results})


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
