from fastapi import (
    FastAPI,
    UploadFile,
    File,
    HTTPException,
    Body,
    Depends,
    Form,
    Request,
    status,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware

from sqlalchemy.orm import Session
from sqlalchemy import select, delete

from pathlib import Path
import pandas as pd
import io
import math
import calendar
import datetime
import json
import math
import calendar
import datetime

from sqlalchemy.orm import Session
from sqlalchemy import select, delete, or_, text  # make sure text is imported

from .db import SessionLocal, init_db, ReconEntry, CGDaily, CITIDaily, Employee, engine
from .llm_client import call_llm, API_KEY, DEFAULT_MODEL, SYSTEM_PROMPT


import re
from sqlalchemy import select, delete, or_


from .db import SessionLocal, init_db, ReconEntry, CGDaily, CITIDaily, Employee
from .llm_client import call_llm, API_KEY, DEFAULT_MODEL, SYSTEM_PROMPT
from .sample_data import ensure_sample_workbook

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="CG × Citi — Timesheet, Billing & Chatbot")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(
    SessionMiddleware,
    secret_key="cg-citi-portfolio-secret",
    session_cookie="cg_citi_session",
)

app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")


# ----------------- DB session -----------------


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.on_event("startup")
def on_startup():
    init_db()


# ----------------- Helper functions -----------------

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def parse_month_from_query(q_lower: str) -> str | None:
    """
    Parse something like:
    - 'nov 2025'
    - 'november 2025'
    - '2025-11'
    and return 'YYYY-MM' or None.
    """
    m = re.search(
        r'(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december)\s+(\d{4})',
        q_lower,
    )
    if m:
        mon_word = m.group(1)
        year = int(m.group(2))
        mon = MONTH_MAP.get(mon_word, 0)
        if mon:
            return f"{year:04d}-{mon:02d}"

    m = re.search(r'(\d{4})-(\d{1,2})', q_lower)
    if m:
        year = int(m.group(1))
        mon = int(m.group(2))
        if 1 <= mon <= 12:
            return f"{year:04d}-{mon:02d}"

    return None


def is_weekend(dt: datetime.date) -> bool:
    return dt.weekday() >= 5


def expected_hours_for_month(year: int, month: int, holidays_csv: str | None) -> float:
    holidays: set[datetime.date] = set()
    if holidays_csv:
        for tok in str(holidays_csv).split(","):
            tok = tok.strip()
            if tok:
                try:
                    holidays.add(datetime.date.fromisoformat(tok))
                except Exception:
                    pass
    _, last = calendar.monthrange(year, month)
    hours = 0
    for d in range(1, last + 1):
        day = datetime.date(year, month, d)
        if is_weekend(day) or day in holidays:
            continue
        hours += 8
    return float(hours)


def status_from(total: float, submitted: float) -> str:
    total = float(total or 0)
    submitted = float(submitted or 0)
    if submitted <= 0:
        return "Not Completed"
    if submitted < total:
        return "Partial"
    return "Completed"

def generate_sql_from_question(question: str, project_code: str | None) -> str:
    """
    Ask the LLM to produce a single safe SQL SELECT statement for SQLite
    against our schema (employees, recon_entries, cg_daily, citi_daily).
    Much more robust to non-perfect JSON.
    """
    schema_description = """
We are using SQLite. The relevant tables are:

Table employees:
- id INTEGER PRIMARY KEY
- employee_id TEXT
- name TEXT
- cg_email TEXT
- citi_email TEXT
- region_code TEXT
- region_name TEXT
- default_project_code TEXT
- billing_rate REAL
- role TEXT
- manager TEXT
- status TEXT      -- 'Active' or 'Inactive'
- start_date DATE
- end_date DATE

Table recon_entries:
- id INTEGER PRIMARY KEY
- employee_id TEXT        -- this is a business ID, NOT a foreign key to employees.id
- month TEXT              -- 'YYYY-MM'
- name TEXT
- cg_email TEXT
- citi_email TEXT
- region_code TEXT
- region_name TEXT
- project_name TEXT
- project_code TEXT
- billing_rate REAL
- total_hours_cg REAL
- submitted_hours_cg REAL
- submitted_on_cg TEXT
- status_cg TEXT          -- 'Completed', 'Partial', 'Not Completed'
- total_hours_citi REAL
- submitted_hours_citi REAL
- holidays TEXT
- status_citi TEXT        -- same status codes
- expected_hours REAL
- reconciled_hours REAL
- reconciled_status TEXT  -- 'Completed', 'Partial', 'Mismatch', 'Not Completed'
- reminders INTEGER

Table cg_daily:
- id INTEGER PRIMARY KEY
- citi_email TEXT
- date DATE
- hours REAL
- project_code TEXT

Table citi_daily:
- id INTEGER PRIMARY KEY
- citi_email TEXT
- date DATE
- hours REAL
- project_code TEXT
"""

    project_filter_hint = (
        f"\nThe UI has an optional project filter currently set to: {project_code}.\n"
        "If this is relevant, you may add a condition like `AND project_code = '<code>'`.\n"
        if project_code
        else ""
    )

    prompt = f"""
You are an assistant that writes SQL queries for SQLite.

User question:
{question}

Database schema:
{schema_description}
{project_filter_hint}

Important join guidance:
- If you need to join employees and recon_entries, use:
  employees.citi_email = recon_entries.citi_email
  (do NOT join on employees.id, because recon_entries.employee_id is a TEXT business ID).
- For "completed timesheets" use reconciled_status = 'Completed' in recon_entries.
- For "mismatched timesheets" use reconciled_status = 'Mismatch'.
- When the question refers to a specific month like 'Nov 2025' or 'November 2025',
  convert it to the month column in format 'YYYY-MM' (e.g. '2025-11') and filter by that.

Output format:
- Return a SINGLE SQL statement.
- The statement MUST be a SELECT only. No INSERT/UPDATE/DELETE/DROP/PRAGMA etc.
- Do not use multiple statements or semicolons.
- Prefer simple column names and WHERE/LIMIT clauses.

Return your answer as JSON with keys:
- "sql": the SQL SELECT statement as a string
- "comment": short explanation of what the query returns
"""

    raw = call_llm(
        API_KEY,
        prompt,
        model_name=DEFAULT_MODEL,
        system_prompt="You are a SQL generator that outputs only JSON.",
    )

    # 1) Get the raw text response
    if isinstance(raw, dict):
        text_out = raw.get("content") or raw.get("text") or raw.get("result")
    else:
        text_out = str(raw)
    if text_out is None:
        raise HTTPException(500, f"SQL generator returned empty response: {raw}")

    # 2) First try: strict JSON parse
    sql_clean: str | None = None
    try:
        obj = json.loads(text_out)
        if isinstance(obj, dict) and isinstance(obj.get("sql"), str):
            sql_clean = obj["sql"]
    except Exception:
        sql_clean = None

    # 3) Fallback: regex extract "sql": "..."
    if not sql_clean:
        m = re.search(r'"sql"\s*:\s*"(.+?)"', text_out, flags=re.DOTALL | re.IGNORECASE)
        if not m:
            # try looser pattern (single quotes)
            m = re.search(r"'sql'\s*:\s*'(.+?)'", text_out, flags=re.DOTALL | re.IGNORECASE)
        if not m:
            raise HTTPException(
                500,
                f"SQL generator returned invalid JSON or could not find 'sql': {text_out}",
            )
        sql_raw = m.group(1)
        # Fix backslash-newline line continuations and escaped quotes
        sql_raw = sql_raw.replace("\\\n", " ")
        sql_raw = sql_raw.replace("\n", " ")
        sql_raw = sql_raw.replace('\\"', '"')
        sql_clean = sql_raw

    sql_clean = sql_clean.strip().strip("`").strip().strip(";")

    # 4) Patch common wrong join: employees.id = r.employee_id -> use citi_email
    sql_clean = re.sub(
        r"join\s+recon_entries\s+r\s+on\s+e\.id\s*=\s*r\.employee_id",
        "JOIN recon_entries r ON e.citi_email = r.citi_email",
        sql_clean,
        flags=re.IGNORECASE,
    )

    # 5) Safety checks
    if not sql_clean.lower().startswith("select"):
        raise HTTPException(500, f"Generated SQL is not a SELECT: {sql_clean}")

    forbidden = ["insert ", "update ", "delete ", "drop ", "alter ", "pragma ", "attach ", "detach "]
    lower_sql = sql_clean.lower()
    if any(tok in lower_sql for tok in forbidden):
        raise HTTPException(500, f"Generated SQL contains forbidden operations: {sql_clean}")

    return sql_clean



def run_sql_and_fetch(sql: str) -> list[dict]:
    """Execute a safe SELECT against SQLite and return list of dict rows."""
    with engine.connect() as conn:
        result = conn.execute(text(sql))
        rows = [dict(r) for r in result.mappings().all()]
    return rows


def summarise_sql_answer(question: str, sql: str, rows: list[dict]) -> str:
    """
    Ask the LLM to turn SQL result rows into a natural-language answer.
    The model is NOT allowed to invent rows that are not in the result.
    """
    rows_preview = json.dumps(rows[:100], default=str)  # cap preview for prompt size

    prompt = f"""
You are a portfolio / delivery manager assistant.

You are given:
1) A user question.
2) An actual SQL query that was executed against the live CG × Citi database.
3) The resulting rows in JSON format (up to 100 rows shown).

You MUST base your answer *only* on the rows shown.
If the question asks to "list employees", "show the list", or similar,
you may respond with a bullet list or a compact table based only on those rows.

If there is no data for the question, say so explicitly.
Never invent people, numbers, or projects not present in the rows.

User question:
{question}

Executed SQL:
{sql}

Result rows (JSON):
{rows_preview}

Instructions:
- Be concise and business-focused.
- If listing employees, include name, emails, project_code, status, and any metrics in the rows.
- Do not guess or extrapolate beyond the given rows.
"""

    raw = call_llm(
        API_KEY,
        prompt,
        model_name=DEFAULT_MODEL,
        system_prompt="You explain SQL result sets to portfolio managers, without hallucinating.",
    )

    text_out = None
    if isinstance(raw, dict):
        text_out = raw.get("content") or raw.get("text") or raw.get("result")
        if text_out is None and "outputs" in raw and isinstance(raw["outputs"], list):
            maybe = raw["outputs"][0]
            if isinstance(maybe, dict):
                text_out = maybe.get("content") or maybe.get("text")
    if not text_out:
        text_out = str(raw)

    return text_out


def sanitize(obj):
    if isinstance(obj, float) and math.isnan(obj):
        return None
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize(v) for v in obj]
    return obj


def month_to_range(ym: str):
    year, month = map(int, ym.split("-"))
    last = calendar.monthrange(year, month)[1]
    start = datetime.date(year, month, 1)
    end = datetime.date(year, month, last)
    return start, end


def choose_col(row, *names, default=""):
    for n in names:
        if n in row and not pd.isna(row[n]):
            return row[n]
    return default


def choose_project_code(row):
    candidates = [
        "Project Code_cg",
        "Project Code_citi",
        "Project Code",
        "ProjectCode_cg",
        "ProjectCode_citi",
        "ProjectCode",
        "Proj Code_cg",
        "Proj Code_citi",
        "Proj Code",
        "Project_cg",
        "Project_citi",
        "Project",
    ]
    for key in candidates:
        if key in row and not pd.isna(row[key]):
            val = str(row[key]).strip()
            if val:
                return val
    return "UNKNOWN"


def upsert_employee_from_row(
    db: Session,
    eid: str,
    name: str,
    cg_email: str,
    citi_email: str,
    region_code: str,
    region_name: str,
    project_code: str,
    billing_rate: float,
    year: int,
    mon: int,
):
    """Create/update Employee master record from monthly CG/CITI row."""
    if not citi_email:
        return

    emp = (
        db.execute(
            select(Employee).where(Employee.citi_email == citi_email)
        ).scalar_one_or_none()
    )

    if emp is None:
        emp = Employee(
            employee_id=eid or None,
            name=name or None,
            cg_email=cg_email or None,
            citi_email=citi_email,
            region_code=region_code or None,
            region_name=region_name or None,
            default_project_code=project_code or None,
            billing_rate=billing_rate or 0.0,
            status="Active",
            start_date=datetime.date(year, mon, 1),
        )
        db.add(emp)
    else:
        if eid:
            emp.employee_id = eid
        if name:
            emp.name = name
        if cg_email:
            emp.cg_email = cg_email
        if region_code:
            emp.region_code = region_code
        if region_name:
            emp.region_name = region_name
        if project_code and project_code != "UNKNOWN":
            emp.default_project_code = project_code
        if billing_rate:
            emp.billing_rate = billing_rate

# ----------------- Workbook ingestion -----------------


def ingest_workbook(content: bytes, db: Session):
    # Read Excel
    try:
        xls = pd.ExcelFile(io.BytesIO(content))
    except Exception as e:
        raise HTTPException(400, f"Invalid Excel: {e}")

    required_sheets = ["CG", "CITI", "CG_DAILY", "CITI_DAILY"]
    for sheet in required_sheets:
        if sheet not in xls.sheet_names:
            raise HTTPException(
                400, f"Workbook must include sheets: {', '.join(required_sheets)}"
            )

    df_cg = pd.read_excel(xls, sheet_name="CG")
    df_citi = pd.read_excel(xls, sheet_name="CITI")
    df_cg.columns = [c.strip() for c in df_cg.columns]
    df_citi.columns = [c.strip() for c in df_citi.columns]

    if "Citi Email" not in df_cg.columns or "Citi Email" not in df_citi.columns:
        raise HTTPException(400, "Both CG and CITI sheets must include 'Citi Email'")

    if "Month" not in df_cg.columns:
        df_cg["Month"] = None
    if "Month" not in df_citi.columns:
        df_citi["Month"] = None

    merged = pd.merge(
        df_cg,
        df_citi,
        on=["Citi Email", "Month"],
        how="outer",
        suffixes=("_cg", "_citi"),
    )

    # ⚠️ Ensure uniqueness: one row per (Citi Email, Month)
    merged = merged.sort_values(by=["Citi Email", "Month"])
    merged = merged.drop_duplicates(subset=["Citi Email", "Month"], keep="last")

    # Clear existing ReconEntry for months in this workbook
    months_in_file = set(str(m) for m in merged["Month"].dropna().astype(str).tolist())
    for ym in months_in_file:
        db.execute(delete(ReconEntry).where(ReconEntry.month == ym))

    # Upsert ReconEntry
    for _, row in merged.iterrows():
        month_str = str(row.get("Month") or "")
        if not month_str or month_str == "nan":
            continue
        try:
            year, mon = map(int, month_str.split("-"))
        except Exception:
            continue

        eid = str(choose_col(row, "ID_cg", "ID_citi", "ID") or "")
        name = str(choose_col(row, "Name_cg", "Name_citi", "Name") or "")
        cg_email = str(choose_col(row, "CG Email_cg", "CG Email") or "")
        citi_email = str(
            choose_col(row, "Citi Email", "Citi Email_cg", "Citi Email_citi") or ""
        )
        region_code = str(
            choose_col(row, "Region Code_cg", "Region Code_citi", "Region Code") or ""
        )
        region_name = str(
            choose_col(row, "Region Name_cg", "Region Name_citi", "Region Name") or ""
        )
        project_name = str(
            choose_col(row, "Project Name_cg", "Project Name_citi", "Project Name")
            or ""
        )
        project_code = choose_project_code(row)
        billing_rate = float(
            choose_col(row, "Billing Rate_cg", "Billing Rate_citi", "Billing Rate")
            or 0
        )

        total_cg = float(row.get("Total Hours(CG)") or 0)
        submitted_cg = float(row.get("Submitted Hours(CG)") or 0)
        submitted_on_cg = row.get("Submitted On")
        if pd.isna(submitted_on_cg):
            submitted_on_cg = None

        total_citi = float(row.get("Total Hours(Citi)") or 0)
        submitted_citi = float(row.get("Submitted Hours(Citi)") or 0)
        holidays_csv = str(row.get("Holidays") or "")

        expected = expected_hours_for_month(year, mon, holidays_csv or None)
        status_cg = status_from(total_cg or expected, submitted_cg)
        status_citi = status_from(total_citi or expected, submitted_citi)
        reconciled_hours = min(submitted_cg, submitted_citi)
        diff = abs(submitted_cg - submitted_citi)

        if submitted_cg == 0 and submitted_citi == 0:
            reconciled_status = "Not Completed"
        elif diff > 0.01:
            reconciled_status = "Mismatch"
        elif status_cg == "Completed" and status_citi == "Completed":
            reconciled_status = "Completed"
        else:
            reconciled_status = "Partial"

        # Maintain employee master from this row
        upsert_employee_from_row(
            db=db,
            eid=eid,
            name=name,
            cg_email=cg_email,
            citi_email=citi_email,
            region_code=region_code,
            region_name=region_name,
            project_code=project_code,
            billing_rate=billing_rate,
            year=year,
            mon=mon,
        )
        db.add(
            ReconEntry(
                employee_id=eid,
                month=month_str,
                name=name,
                cg_email=cg_email,
                citi_email=citi_email,
                region_code=region_code,
                region_name=region_name,
                project_name=project_name,
                project_code=project_code,
                billing_rate=billing_rate,
                total_hours_cg=total_cg,
                submitted_hours_cg=submitted_cg,
                submitted_on_cg=str(submitted_on_cg) if submitted_on_cg else None,
                status_cg=status_cg,
                total_hours_citi=total_citi,
                submitted_hours_citi=submitted_citi,
                holidays=holidays_csv or None,
                status_citi=status_citi,
                expected_hours=expected,
                reconciled_hours=reconciled_hours,
                reconciled_status=reconciled_status,
                reminders=0,
            )
        )
    db.commit()

    # Daily sheets
    df_cg_d = pd.read_excel(xls, sheet_name="CG_DAILY")
    df_ci_d = pd.read_excel(xls, sheet_name="CITI_DAILY")
    df_cg_d.columns = [c.strip() for c in df_cg_d.columns]
    df_ci_d.columns = [c.strip() for c in df_ci_d.columns]

    def ym_of(val):
        try:
            d = pd.to_datetime(val).date()
            return f"{d.year:04d}-{d.month:02d}"
        except Exception:
            return None

    months_daily = set(
        filter(
            None,
            df_cg_d["Date"].map(ym_of).tolist()
            + df_ci_d["Date"].map(ym_of).tolist(),
        )
    )

    for ym in months_daily:
        start, end = month_to_range(ym)
        db.execute(
            delete(CGDaily).where(CGDaily.date >= start, CGDaily.date <= end)
        )
        db.execute(
            delete(CITIDaily).where(CITIDaily.date >= start, CITIDaily.date <= end)
        )

    def extract_pcode(row):
        for key in ["Project Code", "ProjectCode", "Proj Code", "Project"]:
            if key in row and not pd.isna(row[key]):
                val = str(row[key]).strip()
                if val:
                    return val
        return "UNKNOWN"

    for _, r in df_cg_d.iterrows():
        try:
            db.add(
                CGDaily(
                    citi_email=str(r["Citi Email"]),
                    date=pd.to_datetime(r["Date"]).date(),
                    hours=float(r.get("Hours", 0) or 0),
                    project_code=extract_pcode(r),
                )
            )
        except Exception:
            pass

    for _, r in df_ci_d.iterrows():
        try:
            db.add(
                CITIDaily(
                    citi_email=str(r["Citi Email"]),
                    date=pd.to_datetime(r["Date"]).date(),
                    hours=float(r.get("Hours", 0) or 0),
                    project_code=extract_pcode(r),
                )
            )
        except Exception:
            pass

    db.commit()


# ----------------- Auth helpers -----------------


def is_logged_in(request: Request) -> bool:
    return request.session.get("user") == "admin"


def require_login(request: Request):
    if not is_logged_in(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated"
        )


# ----------------- HTML pages -----------------


@app.get("/", response_class=HTMLResponse)
def timesheets_page():
    return (APP_DIR / "static" / "index.html").read_text(encoding="utf-8")


@app.get("/billing", response_class=HTMLResponse)
def billing_page(request: Request):
    if not is_logged_in(request):
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    return (APP_DIR / "static" / "billing.html").read_text(encoding="utf-8")


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return (APP_DIR / "static" / "login.html").read_text(encoding="utf-8")


@app.post("/login")
async def login(
    request: Request, username: str = Form(...), password: str = Form(...)
):
    if username == "admin" and password == "password":
        request.session["user"] = "admin"
        return RedirectResponse("/billing", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse("/login?error=1", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return (APP_DIR / "static" / "admin.html").read_text(encoding="utf-8")


@app.get("/chatbot", response_class=HTMLResponse)
def chatbot_page():
    return (APP_DIR / "static" / "chatbot.html").read_text(encoding="utf-8")

@app.get("/employees", response_class=HTMLResponse)
def employees_page():
    return (APP_DIR / "static" / "employees.html").read_text(encoding="utf-8")

# ----------------- Admin grid upload -----------------


@app.post("/api/admin/upload-monthly-grid")
async def upload_monthly_grid(
    system: str = Form(...),
    month: str = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    if system not in ("CG", "CITI"):
        raise HTTPException(400, "system must be 'CG' or 'CITI'")

    content = await file.read()
    try:
        df = pd.read_excel(io.BytesIO(content))
    except Exception as e:
        raise HTTPException(400, f"Invalid Excel: {e}")

    df.columns = [str(c).strip() for c in df.columns]
    if "Citi Email" not in df.columns or "Project Code" not in df.columns:
        raise HTTPException(400, "Grid must include 'Citi Email' and 'Project Code'")

    try:
        start, end = month_to_range(month)
    except Exception:
        raise HTTPException(400, "Month must be YYYY-MM")

    day_cols = [c for c in df.columns if str(c).isdigit() and 1 <= int(c) <= 31]
    if not day_cols:
        raise HTTPException(400, "No day columns (1..31) found")

    if system == "CG":
        db.execute(
            delete(CGDaily).where(CGDaily.date >= start, CGDaily.date <= end)
        )
    else:
        db.execute(
            delete(CITIDaily).where(CITIDaily.date >= start, CITIDaily.date <= end)
        )

    y, m = start.year, start.month
    _, last = calendar.monthrange(y, m)

    for _, row in df.iterrows():
        email = str(row["Citi Email"])
        pcode = str(row["Project Code"] or "UNKNOWN")
        for dcol in day_cols:
            d = int(dcol)
            if d > last:
                continue
            hrs = float(row.get(dcol) or 0)
            if hrs <= 0:
                continue
            dte = datetime.date(y, m, d)
            if system == "CG":
                db.add(CGDaily(citi_email=email, date=dte, hours=hrs, project_code=pcode))
            else:
                db.add(CITIDaily(citi_email=email, date=dte, hours=hrs, project_code=pcode))

    db.commit()
    return {"ok": True}


# ----------------- Upload & sample -----------------


@app.post("/api/upload")
async def upload(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    ingest_workbook(content, db)
    return {"ok": True}


@app.post("/api/use-sample")
def use_sample(db: Session = Depends(get_db)):
    sample = DATA_DIR / "sample_workbook.xlsx"
    ensure_sample_workbook(sample)

    content = sample.read_bytes()
    ingest_workbook(content, db)

    df = pd.read_excel(io.BytesIO(content), sheet_name="CG")
    months = sorted(set(str(m) for m in df["Month"].dropna().astype(str).tolist()))
    latest = max(months) if months else None
    latest_year, latest_month = None, None
    if latest:
        latest_year, latest_month = map(int, latest.split("-"))

    return {
        "ok": True,
        "months": months,
        "latest_year": latest_year,
        "latest_month": latest_month,
    }


# ----------------- Reporting (timesheets) -----------------


@app.get("/api/projects")
def projects(year: int, month: int, db: Session = Depends(get_db)):
    ym = f"{year:04d}-{month:02d}"
    rows = db.execute(
        select(ReconEntry.project_code).where(ReconEntry.month == ym).distinct()
    ).all()
    return {"projects": [r[0] for r in rows if r[0]]}


@app.get("/api/report")
def report(year: int, month: int, db: Session = Depends(get_db)):
    ym = f"{year:04d}-{month:02d}"
    rows = db.execute(select(ReconEntry).where(ReconEntry.month == ym)).scalars().all()

    total = len(rows)
    completed = sum(1 for r in rows if r.reconciled_status == "Completed")
    partial = sum(1 for r in rows if r.reconciled_status == "Partial")
    mismatch = sum(1 for r in rows if r.reconciled_status == "Mismatch")
    not_completed = sum(1 for r in rows if r.reconciled_status == "Not Completed")

    records = [
        {
            "employee_id": r.employee_id,
            "name": r.name,
            "email": r.cg_email or r.citi_email,
            "citi_email": r.citi_email,
            "project_code": r.project_code,
            "total_hours": max(
                r.total_hours_cg or 0, r.total_hours_citi or 0, r.expected_hours or 0
            ),
            "submitted_hours_cg": r.submitted_hours_cg,
            "submitted_hours_citi": r.submitted_hours_citi,
            "submitted_on": r.submitted_on_cg,
            "status_cg": r.status_cg,
            "status_citi": r.status_citi,
            "reconciled_status": r.reconciled_status,
            "reconciled_hours": r.reconciled_hours,
            "project": r.project_name,
            "region": r.region_name,
            "reminders": r.reminders,
        }
        for r in rows
    ]

    return JSONResponse(
        sanitize(
            {
                "year": year,
                "month": month,
                "summary": {
                    "total": total,
                    "completed": completed,
                    "partial": partial,
                    "mismatch": mismatch,
                    "not_completed": not_completed,
                },
                "records": records,
            }
        )
    )


# ----------------- Billing (secured) -----------------


@app.get("/api/billing")
def billing(
    request: Request,
    year: int,
    month: int,
    project_code: str | None = None,
    db: Session = Depends(get_db),
):
    require_login(request)

    ym = f"{year:04d}-{month:02d}"
    q = select(ReconEntry).where(ReconEntry.month == ym)
    if project_code:
        q = q.where(ReconEntry.project_code == project_code)
    current_rows = db.execute(q).scalars().all()

    per_project: dict[str, float] = {}
    for r in current_rows:
        pc = r.project_code or "UNKNOWN"
        amount = (r.reconciled_hours or 0) * (r.billing_rate or 0)
        per_project[pc] = per_project.get(pc, 0.0) + amount

    detail = [
        {
            "name": r.name,
            "email": r.cg_email or r.citi_email,
            "project_code": r.project_code,
            "reconciled_hours": r.reconciled_hours,
            "rate": r.billing_rate,
            "billing": round(
                (r.reconciled_hours or 0) * (r.billing_rate or 0), 2
            ),
        }
        for r in current_rows
    ]

    monthly_total = round(sum(per_project.values()), 2)

    # Regression-based annual projection
    all_months = sorted(set(db.execute(select(ReconEntry.month)).scalars().all()))
    month_totals = []
    for ym_str in all_months:
        q2 = select(ReconEntry).where(ReconEntry.month == ym_str)
        if project_code:
            q2 = q2.where(ReconEntry.project_code == project_code)
        rows2 = db.execute(q2).scalars().all()
        total2 = sum(
            (r.reconciled_hours or 0) * (r.billing_rate or 0) for r in rows2
        )
        month_totals.append((ym_str, total2))

    trend_labels = [m for m, _ in month_totals]
    trend_values = [t for _, t in month_totals]

    annual_projection = monthly_total * 12
    if len(month_totals) >= 2:
        xs = list(range(len(month_totals)))
        ys = trend_values
        n = len(xs)
        x_mean = sum(xs) / n
        y_mean = sum(ys) / n
        denom = sum((x - x_mean) ** 2 for x in xs)
        if denom > 0:
            slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denom
            intercept = y_mean - slope * x_mean
            forecasts = [max(intercept + slope * (len(xs) + i), 0.0) for i in range(12)]
            annual_projection = round(sum(forecasts), 2)
        else:
            annual_projection = round(monthly_total * 12, 2)
    else:
        annual_projection = round(monthly_total * 12, 2)

    return JSONResponse(
        sanitize(
            {
                "per_project": per_project,
                "detail": detail,
                "monthly_total": monthly_total,
                "annual_projection": annual_projection,
                "trend_labels": trend_labels,
                "trend_values": trend_values,
            }
        )
    )


# ----------------- Daily & reminders -----------------


@app.get("/api/daily")
def daily(citi_email: str, year: int, month: int, db: Session = Depends(get_db)):
    ym = f"{year:04d}-{month:02d}"
    start, end = month_to_range(ym)

    cg_rows = db.execute(
        select(CGDaily).where(
            CGDaily.citi_email == citi_email,
            CGDaily.date >= start,
            CGDaily.date <= end,
        )
    ).scalars().all()

    ci_rows = db.execute(
        select(CITIDaily).where(
            CITIDaily.citi_email == citi_email,
            CITIDaily.date >= start,
            CITIDaily.date <= end,
        )
    ).scalars().all()

    def to_map(rows):
        return {r.date.isoformat(): r.hours for r in rows}

    cg_map = to_map(cg_rows)
    ci_map = to_map(ci_rows)

    _, last = calendar.monthrange(year, month)
    days = [datetime.date(year, month, d).isoformat() for d in range(1, last + 1)]

    items = []
    for d in days:
        h_cg = cg_map.get(d, 0.0)
        h_ci = ci_map.get(d, 0.0)
        diff = round(h_cg - h_ci, 2)
        items.append(
            {
                "date": d,
                "hours_cg": h_cg,
                "hours_citi": h_ci,
                "diff": diff,
            }
        )

    return {"citi_email": citi_email, "items": items}


def _trigger_reminders_for_month(db: Session, ym: str, employee_ids=None) -> int:
    """Shared reminder logic for REST endpoint and chatbot.
    Returns number of rows updated.
    """
    rows = db.execute(select(ReconEntry).where(ReconEntry.month == ym)).scalars().all()

    if employee_ids:
        idset = set(map(str, employee_ids))
        rows = [r for r in rows if (r.employee_id in idset or r.citi_email in idset)]
    else:
        rows = [
            r
            for r in rows
            if r.reconciled_status in ("Partial", "Mismatch", "Not Completed")
        ]

    for r in rows:
        r.reminders = (r.reminders or 0) + 1

    db.commit()
    return len(rows)


@app.post("/api/send-reminder")
def send_reminder(payload: dict = Body(...), db: Session = Depends(get_db)):
    year = int(payload.get("year"))
    month = int(payload.get("month"))
    employee_ids = payload.get("employee_ids")

    ym = f"{year:04d}-{month:02d}"
    count = _trigger_reminders_for_month(db, ym, employee_ids=employee_ids)
    return {"ok": True, "count": count}


# ----------------- Chatbot -----------------


@app.post("/api/chatbot")
def chatbot_endpoint(payload: dict = Body(...), db: Session = Depends(get_db)):
    """
    Chatbot flow:
    1) Use LLM to generate a safe SELECT SQL for our schema.
    2) Execute the SQL on SQLite.
    3) Use LLM again to turn the *actual rows* into a natural-language answer.

    This ensures questions like
      "List me all employees whose timesheets are completed for Nov 2025"
    are answered directly from the data.
    """
    question = (payload.get("query") or "").strip()
    if not question:
        raise HTTPException(400, "Query is required")

    project_code = payload.get("project_code")

    # Step 1: generate SQL based on the question + schema
    sql = generate_sql_from_question(question, project_code)

    # Step 2: run SQL on live DB
    try:
        rows = run_sql_and_fetch(sql)
    except Exception as e:
        raise HTTPException(500, f"Failed to execute generated SQL: {e}")

    # Step 3: summarise answer from rows
    answer = summarise_sql_answer(question, sql, rows)

    # We don't automatically send reminders here; that can be a separate endpoint or flow
    return {"answer": answer, "row_count": len(rows), "sql": sql}


# ----------------- Employee master APIs -----------------


@app.get("/api/employees")
def list_employees(status: str | None = None, db: Session = Depends(get_db)):
    q = select(Employee)
    if status in ("Active", "Inactive"):
        q = q.where(Employee.status == status)
    rows = db.execute(q).scalars().all()

    return [
        {
            "id": e.id,
            "employee_id": e.employee_id,
            "name": e.name,
            "cg_email": e.cg_email,
            "citi_email": e.citi_email,
            "region_code": e.region_code,
            "region_name": e.region_name,
            "default_project_code": e.default_project_code,
            "billing_rate": e.billing_rate,
            "role": e.role,
            "manager": e.manager,
            "status": e.status,
            "start_date": e.start_date.isoformat() if e.start_date else None,
            "end_date": e.end_date.isoformat() if e.end_date else None,
        }
        for e in rows
    ]


@app.post("/api/employees")
def create_employee(payload: dict = Body(...), db: Session = Depends(get_db)):
    citi_email = (payload.get("citi_email") or "").strip().lower() or None
    employee_id = (payload.get("employee_id") or "").strip() or None

    # Try to find existing record using citi_email or employee_id
    existing = None
    if citi_email or employee_id:
        conditions = []
        if citi_email:
            conditions.append(Employee.citi_email == citi_email)
        if employee_id:
            conditions.append(Employee.employee_id == employee_id)
        existing = db.execute(
            select(Employee).where(or_(*conditions))
        ).scalar_one_or_none()

    start_date = (
        datetime.date.fromisoformat(payload["start_date"])
        if payload.get("start_date")
        else datetime.date.today()
    )
    end_date = (
        datetime.date.fromisoformat(payload["end_date"])
        if payload.get("end_date")
        else None
    )

    if existing:
        # 🔄 Update existing employee instead of creating a duplicate
        e = existing
        e.employee_id = employee_id or e.employee_id
        e.name = payload.get("name") or e.name
        e.cg_email = payload.get("cg_email") or e.cg_email
        e.citi_email = citi_email or e.citi_email
        e.region_code = payload.get("region_code") or e.region_code
        e.region_name = payload.get("region_name") or e.region_name
        e.default_project_code = (
            payload.get("default_project_code") or e.default_project_code
        )
        if payload.get("billing_rate") is not None:
            e.billing_rate = float(payload.get("billing_rate") or 0.0)
        e.role = payload.get("role") or e.role
        e.manager = payload.get("manager") or e.manager
        e.status = payload.get("status") or e.status or "Active"
        e.start_date = e.start_date or start_date
        e.end_date = end_date or e.end_date
    else:
        # 🆕 Brand new employee
        e = Employee(
            employee_id=employee_id,
            name=payload.get("name"),
            cg_email=payload.get("cg_email"),
            citi_email=citi_email,
            region_code=payload.get("region_code"),
            region_name=payload.get("region_name"),
            default_project_code=payload.get("default_project_code"),
            billing_rate=float(payload.get("billing_rate") or 0.0),
            role=payload.get("role"),
            manager=payload.get("manager"),
            status=payload.get("status") or "Active",
            start_date=start_date,
            end_date=end_date,
        )
        db.add(e)

    db.commit()
    db.refresh(e)

    # 🔗 Link onboarding/update to timesheet: ensure skeleton row for current month
    if e.citi_email:
        today = datetime.date.today()
        ym = f"{today.year:04d}-{today.month:02d}"
        exists_recon = db.execute(
            select(ReconEntry).where(
                ReconEntry.month == ym, ReconEntry.citi_email == e.citi_email
            )
        ).scalar_one_or_none()

        if not exists_recon:
            expected = expected_hours_for_month(today.year, today.month, None)
            db.add(
                ReconEntry(
                    employee_id=e.employee_id,
                    month=ym,
                    name=e.name,
                    cg_email=e.cg_email,
                    citi_email=e.citi_email,
                    region_code=e.region_code,
                    region_name=e.region_name,
                    project_name=None,
                    project_code=e.default_project_code or "UNKNOWN",
                    billing_rate=e.billing_rate or 0.0,
                    total_hours_cg=expected,
                    submitted_hours_cg=0.0,
                    submitted_on_cg=None,
                    status_cg="Not Completed",
                    total_hours_citi=expected,
                    submitted_hours_citi=0.0,
                    holidays=None,
                    status_citi="Not Completed",
                    expected_hours=expected,
                    reconciled_hours=0.0,
                    reconciled_status="Not Completed",
                    reminders=0,
                )
            )
            db.commit()

    return {"id": e.id}


@app.put("/api/employees/{emp_id}")
def update_employee(emp_id: int, payload: dict = Body(...), db: Session = Depends(get_db)):
    e = db.get(Employee, emp_id)
    if not e:
        raise HTTPException(404, "Employee not found")

    for field in [
        "employee_id",
        "name",
        "cg_email",
        "citi_email",
        "region_code",
        "region_name",
        "default_project_code",
        "role",
        "manager",
        "status",
    ]:
        if field in payload:
            setattr(e, field, payload[field])

    if "billing_rate" in payload:
        e.billing_rate = float(payload["billing_rate"] or 0.0)

    if "start_date" in payload:
        e.start_date = (
            datetime.date.fromisoformat(payload["start_date"])
            if payload["start_date"]
            else None
        )
    if "end_date" in payload:
        e.end_date = (
            datetime.date.fromisoformat(payload["end_date"])
            if payload["end_date"]
            else None
        )

    db.commit()
    return {"ok": True}


@app.post("/api/employees/{emp_id}/onboard")
def onboard_employee(emp_id: int, db: Session = Depends(get_db)):
    e = db.get(Employee, emp_id)
    if not e:
        raise HTTPException(404, "Employee not found")
    e.status = "Active"
    if not e.start_date:
        e.start_date = datetime.date.today()
    e.end_date = None
    db.commit()
    return {"ok": True}


@app.post("/api/employees/{emp_id}/deboard")
def deboard_employee(emp_id: int, db: Session = Depends(get_db)):
    e = db.get(Employee, emp_id)
    if not e:
        raise HTTPException(404, "Employee not found")
    e.status = "Inactive"
    e.end_date = datetime.date.today()
    db.commit()
    return {"ok": True}


@app.post("/api/employees/deduplicate")
def deduplicate_employees(db: Session = Depends(get_db)):
    """
    One-time helper: keeps the first employee per (citi_email or employee_id)
    and deletes extra duplicates.
    Call this once via Postman/curl if you already have duplicates.
    """
    rows = db.execute(select(Employee)).scalars().all()
    seen_keys = set()
    to_delete = []

    for e in rows:
        key = (e.citi_email or "").lower() or (e.employee_id or "")
        if not key:
            # treat empty key as unique
            key = f"__tmp_{e.id}"
        if key in seen_keys:
            to_delete.append(e.id)
        else:
            seen_keys.add(key)

    if to_delete:
        db.execute(Employee.__table__.delete().where(Employee.id.in_(to_delete)))
        db.commit()

    return {"removed": len(to_delete)}
