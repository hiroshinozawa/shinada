import sqlite3
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from flask import Flask, abort, g, redirect, render_template_string, request, send_from_directory, url_for
from werkzeug.utils import secure_filename


BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "shinada.db"
SCHEMA_PATH = BASE_DIR / "schema.sql"
UPLOAD_DIR = BASE_DIR / "uploads"
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
PDF_EXTENSIONS = {".pdf"}

app = Flask(__name__)


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    UPLOAD_DIR.mkdir(exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    migrate_projects_schema(db)
    migrate_legacy_process_to_steps(db)
    migrate_process_steps_unlimited(db)
    migrate_master_process_tables(db)
    migrate_order_amount_fields(db)
    db.commit()
    db.close()


def migrate_projects_schema(db):
    cols = {c[1] for c in db.execute("PRAGMA table_info(projects)").fetchall()}
    if not cols:
        return
    if "project_name" in cols and "master_project_name_id" not in cols:
        return
    if "master_project_name_id" in cols:
        _migrate_projects_master_fk_to_text(db)
        return
    if "company_name" in cols:
        _migrate_projects_company_name_only(db)


def _migrate_projects_master_fk_to_text(db):
    db.executescript(
        """
        CREATE TABLE projects_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            project_name TEXT NOT NULL,
            due_date TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (company_id) REFERENCES companies(id)
        );

        INSERT INTO projects_new (id, company_id, project_name, due_date, created_at)
        SELECT p.id, p.company_id, COALESCE(m.name, '（プロジェクト名不明）'), p.due_date, p.created_at
        FROM projects p
        LEFT JOIN master_project_names m ON m.id = p.master_project_name_id;
        """
    )
    db.execute("PRAGMA foreign_keys = OFF")
    db.execute("DROP TABLE projects")
    db.execute("ALTER TABLE projects_new RENAME TO projects")
    db.execute("PRAGMA foreign_keys = ON")
    mx = db.execute("SELECT MAX(id) FROM projects").fetchone()[0]
    if mx is not None:
        db.execute("DELETE FROM sqlite_sequence WHERE name = 'projects'")
        db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('projects', ?)", (mx,))
    db.execute("DROP TABLE IF EXISTS master_project_names")


def _migrate_projects_company_name_only(db):
    old_rows = db.execute("SELECT id, company_name, due_date, created_at FROM projects").fetchall()
    company_cache = {}

    def get_company_id(name):
        if name in company_cache:
            return company_cache[name]
        row = db.execute("SELECT id FROM companies WHERE name = ?", (name,)).fetchone()
        if row:
            company_cache[name] = row[0]
            return row[0]
        db.execute("INSERT INTO companies (name) VALUES (?)", (name,))
        cid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        company_cache[name] = cid
        return cid

    id_rows = []
    for row in old_rows:
        cid = get_company_id(row["company_name"])
        pname = f"移行案件 (旧プロジェクト#{row['id']})"
        id_rows.append((row["id"], cid, pname, row["due_date"], row["created_at"]))

    db.executescript(
        """
        CREATE TABLE projects_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            project_name TEXT NOT NULL,
            due_date TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (company_id) REFERENCES companies(id)
        );
        """
    )
    for old_id, cid, pname, due, created in id_rows:
        db.execute(
            """
            INSERT INTO projects_new (id, company_id, project_name, due_date, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (old_id, cid, pname, due, created),
        )

    db.execute("PRAGMA foreign_keys = OFF")
    db.execute("DROP TABLE projects")
    db.execute("ALTER TABLE projects_new RENAME TO projects")
    db.execute("PRAGMA foreign_keys = ON")
    mx = db.execute("SELECT MAX(id) FROM projects").fetchone()[0]
    if mx is not None:
        db.execute("DELETE FROM sqlite_sequence WHERE name = 'projects'")
        db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('projects', ?)", (mx,))


def ensure_process_steps(db, drawing_id):
    for sn in range(1, 7):
        db.execute(
            """
            INSERT OR IGNORE INTO drawing_process_steps
                (drawing_id, step_number, work_type, is_completed)
            VALUES (?, ?, 'internal', 0)
            """,
            (drawing_id, sn),
        )


def delete_files_for_project(db, project_id):
    rows = db.execute(
        """
        SELECT d.drawing_path FROM drawings d
        JOIN units u ON u.id = d.unit_id
        WHERE u.project_id = ? AND d.drawing_path IS NOT NULL
        """,
        (project_id,),
    ).fetchall()
    for r in rows:
        delete_uploaded_file(r[0])


def delete_files_for_unit(db, unit_id):
    rows = db.execute(
        "SELECT drawing_path FROM drawings WHERE unit_id = ? AND drawing_path IS NOT NULL", (unit_id,)
    ).fetchall()
    for r in rows:
        delete_uploaded_file(r[0])


def migrate_legacy_process_to_steps(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS drawing_process_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            drawing_id INTEGER NOT NULL,
            step_number INTEGER NOT NULL CHECK (step_number >= 1),
            work_type TEXT NOT NULL DEFAULT 'internal' CHECK (work_type IN ('internal', 'partner')),
            machine_name TEXT,
            internal_contact TEXT,
            internal_scheduled_at TEXT,
            partner_company TEXT,
            partner_contact TEXT,
            partner_scheduled_at TEXT,
            estimated_hours REAL,
            estimated_amount INTEGER,
            actual_hours REAL,
            invoice_amount INTEGER,
            is_completed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT,
            internal_machine_id INTEGER,
            internal_staff_id INTEGER,
            outsource_vendor_id INTEGER,
            UNIQUE (drawing_id, step_number),
            FOREIGN KEY (drawing_id) REFERENCES drawings(id) ON DELETE CASCADE
        );
        """
    )
    for row in db.execute("SELECT id FROM drawings").fetchall():
        ensure_process_steps(db, row[0])

    pr = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='process_records'"
    ).fetchone()
    if not pr:
        return

    for r in db.execute(
        "SELECT drawing_id, process_order, estimated_hours, actual_hours FROM process_records"
    ).fetchall():
        od = r["process_order"]
        if od < 1:
            continue
        db.execute(
            """
            INSERT OR IGNORE INTO drawing_process_steps
                (drawing_id, step_number, work_type, is_completed)
            VALUES (?, ?, 'internal', 0)
            """,
            (r["drawing_id"], od),
        )
        ah = r["actual_hours"]
        db.execute(
            """
            UPDATE drawing_process_steps
            SET estimated_hours = ?, actual_hours = ?, is_completed = ?
            WHERE drawing_id = ? AND step_number = ?
            """,
            (r["estimated_hours"], ah, 1 if ah is not None else 0, r["drawing_id"], od),
        )
    db.execute("DROP TABLE process_records")


def migrate_process_steps_unlimited(db):
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='drawing_process_steps'"
    ).fetchone()
    if not row or not row[0]:
        return
    sql = row[0]
    if "step_number <= 6" not in sql and "AND step_number <= 6" not in sql:
        return
    db.executescript(
        """
        CREATE TABLE drawing_process_steps_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            drawing_id INTEGER NOT NULL,
            step_number INTEGER NOT NULL CHECK (step_number >= 1),
            work_type TEXT NOT NULL DEFAULT 'internal' CHECK (work_type IN ('internal', 'partner')),
            machine_name TEXT,
            internal_contact TEXT,
            internal_scheduled_at TEXT,
            partner_company TEXT,
            partner_contact TEXT,
            partner_scheduled_at TEXT,
            estimated_hours REAL,
            estimated_amount INTEGER,
            actual_hours REAL,
            invoice_amount INTEGER,
            is_completed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT,
            internal_machine_id INTEGER,
            internal_staff_id INTEGER,
            outsource_vendor_id INTEGER,
            UNIQUE (drawing_id, step_number),
            FOREIGN KEY (drawing_id) REFERENCES drawings(id) ON DELETE CASCADE
        );
        INSERT INTO drawing_process_steps_new (
            id, drawing_id, step_number, work_type, machine_name, internal_contact, internal_scheduled_at,
            partner_company, partner_contact, partner_scheduled_at,
            estimated_hours, estimated_amount, actual_hours, invoice_amount,
            is_completed, created_at, updated_at,
            internal_machine_id, internal_staff_id, outsource_vendor_id
        )
        SELECT
            id, drawing_id, step_number, work_type, machine_name, internal_contact, internal_scheduled_at,
            partner_company, partner_contact, partner_scheduled_at,
            estimated_hours, estimated_amount, actual_hours, invoice_amount,
            is_completed, created_at, updated_at,
            NULL, NULL, NULL
        FROM drawing_process_steps;
        DROP TABLE drawing_process_steps;
        ALTER TABLE drawing_process_steps_new RENAME TO drawing_process_steps;
        """
    )
    mx = db.execute("SELECT MAX(id) FROM drawing_process_steps").fetchone()[0]
    if mx is not None:
        db.execute("DELETE FROM sqlite_sequence WHERE name = 'drawing_process_steps'")
        db.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES ('drawing_process_steps', ?)", (mx,)
        )


def migrate_master_process_tables(db):
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS master_outsource_vendors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS master_internal_machines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS master_internal_staff (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    cols = {c[1] for c in db.execute("PRAGMA table_info(drawing_process_steps)").fetchall()}
    for col, sql in [
        ("internal_machine_id", "ALTER TABLE drawing_process_steps ADD COLUMN internal_machine_id INTEGER"),
        ("internal_staff_id", "ALTER TABLE drawing_process_steps ADD COLUMN internal_staff_id INTEGER"),
        ("outsource_vendor_id", "ALTER TABLE drawing_process_steps ADD COLUMN outsource_vendor_id INTEGER"),
    ]:
        if col not in cols:
            db.execute(sql)


def migrate_order_amount_fields(db):
    # projects / units に受注金額（order_amount）を追加
    pcols = {c[1] for c in db.execute("PRAGMA table_info(projects)").fetchall()}
    if "order_amount" not in pcols:
        db.execute("ALTER TABLE projects ADD COLUMN order_amount INTEGER")

    ucols = {c[1] for c in db.execute("PRAGMA table_info(units)").fetchall()}
    if "order_amount" not in ucols:
        db.execute("ALTER TABLE units ADD COLUMN order_amount INTEGER")


def save_uploaded_drawing(file_storage):
    if not file_storage or not file_storage.filename:
        return None

    safe_name = secure_filename(file_storage.filename)
    if not safe_name:
        return None
    unique_name = f"{uuid4().hex}_{safe_name}"
    save_path = UPLOAD_DIR / unique_name
    file_storage.save(save_path)
    return unique_name


def delete_uploaded_file(stored_name):
    if not stored_name:
        return
    path = UPLOAD_DIR / stored_name
    if path.is_file():
        path.unlink()


def _parse_float(v):
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_int(v):
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _backfill_process_master_ids(db, sd):
    if sd.get("internal_machine_id") is None and sd.get("machine_name"):
        r = db.execute(
            "SELECT id FROM master_internal_machines WHERE name = ?",
            (str(sd["machine_name"]).strip(),),
        ).fetchone()
        if r:
            sd["internal_machine_id"] = r["id"]
    if sd.get("internal_staff_id") is None and sd.get("internal_contact"):
        r = db.execute(
            "SELECT id FROM master_internal_staff WHERE name = ?",
            (str(sd["internal_contact"]).strip(),),
        ).fetchone()
        if r:
            sd["internal_staff_id"] = r["id"]
    if sd.get("outsource_vendor_id") is None and sd.get("partner_company"):
        r = db.execute(
            "SELECT id FROM master_outsource_vendors WHERE name = ?",
            (str(sd["partner_company"]).strip(),),
        ).fetchone()
        if r:
            sd["outsource_vendor_id"] = r["id"]


def _fmt_datetime_local(val):
    if not val:
        return ""
    s = str(val).strip()
    if "T" in s:
        return s[:16]
    if len(s) >= 16 and s[10] in " T":
        return s[:10] + "T" + s[11:16]
    return s


def _fmt_short_schedule(val):
    if not val:
        return "未設定"
    s = str(val).strip()
    if "T" in s:
        return s[:16].replace("T", " ")
    if len(s) >= 16 and s[10] in " T":
        return s[:10] + " " + s[11:16]
    return s[:10] if len(s) >= 10 else s


def detect_preview_type(file_name):
    if not file_name:
        return "none"
    ext = Path(file_name).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in PDF_EXTENSIONS:
        return "pdf"
    return "file"


def drawing_row_with_preview(row):
    item = dict(row)
    item["preview_type"] = detect_preview_type(item.get("drawing_path"))
    return item


BASE_HTML = """
<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>シナダ社内管理システム</title>
  <style>
    :root {
      --bg: #eef1f5;
      --surface: #ffffff;
      --border: #c5ced9;
      --text: #1a2332;
      --muted: #5c6b7f;
      --header: #1e3a5f;
      --header-accent: #2d5a8c;
      --accent: #0d6efd;
      --accent-hover: #0b5ed7;
      --row-alt: #f4f7fb;
      --success-bg: #e8f4ec;
      --radius: 8px;
      --shadow: 0 1px 3px rgba(30, 58, 95, 0.08);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", "Hiragino Sans", "Hiragino Kaku Gothic ProN", Meiryo, sans-serif;
      font-size: 15px;
      line-height: 1.55;
      color: var(--text);
      background: var(--bg);
      min-height: 100vh;
    }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    .app-header {
      background: linear-gradient(135deg, var(--header) 0%, var(--header-accent) 100%);
      color: #fff;
      padding: 0.85rem 1.25rem;
      box-shadow: var(--shadow);
    }
    .app-header-inner {
      max-width: 1200px;
      margin: 0 auto;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.5rem 1rem;
    }
    .app-title { font-size: 1.15rem; font-weight: 700; margin: 0; letter-spacing: 0.02em; }
    .app-sub { font-size: 0.8rem; opacity: 0.88; margin: 0; width: 100%; }
    @media (min-width: 640px) {
      .app-sub { width: auto; margin-left: auto; }
    }
    .app-nav {
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 0.5rem 1rem;
      position: sticky;
      top: 0;
      z-index: 10;
      box-shadow: 0 1px 0 rgba(0,0,0,0.04);
    }
    .app-nav-inner {
      max-width: 1200px;
      margin: 0 auto;
      display: flex;
      flex-wrap: wrap;
      gap: 0.35rem;
    }
    .nav-link {
      display: inline-block;
      padding: 0.45rem 0.85rem;
      border-radius: 6px;
      color: var(--text);
      font-size: 0.9rem;
      font-weight: 500;
      border: 1px solid transparent;
    }
    .nav-link:hover { background: var(--row-alt); text-decoration: none; color: var(--header); }
    .nav-link.is-active { background: var(--header); color: #fff; }
    .app-main {
      max-width: 1200px;
      margin: 0 auto;
      padding: 1.25rem 1rem 2.5rem;
    }
    .page-header {
      display: flex;
      flex-wrap: wrap;
      align-items: flex-end;
      justify-content: space-between;
      gap: 0.75rem 1rem;
      margin-bottom: 1rem;
    }
    .page-header h2 { margin: 0; font-size: 1.35rem; color: var(--header); }
    .page-actions { display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 1.15rem 1.25rem;
      margin-bottom: 1.25rem;
      box-shadow: var(--shadow);
    }
    .card h3 {
      margin: 0 0 0.85rem;
      font-size: 1.05rem;
      color: var(--header);
      padding-bottom: 0.5rem;
      border-bottom: 2px solid var(--row-alt);
    }
    .small { color: var(--muted); font-size: 0.85rem; }
    .table-responsive {
      width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
      border-radius: var(--radius);
      border: 1px solid var(--border);
      background: var(--surface);
    }
    table.data-table {
      width: 100%;
      min-width: 560px;
      border-collapse: collapse;
      font-size: 0.92rem;
    }
    table.data-table th,
    table.data-table td {
      padding: 0.65rem 0.75rem;
      text-align: left;
      border-bottom: 1px solid var(--border);
      vertical-align: middle;
    }
    table.data-table th {
      background: linear-gradient(180deg, #f0f4f8 0%, #e4eaf1 100%);
      font-weight: 600;
      color: var(--header);
      white-space: nowrap;
    }
    table.data-table tbody tr:nth-child(even) { background: var(--row-alt); }
    table.data-table tbody tr:hover { background: #e8eef6; }
    table.data-table tbody tr:last-child td { border-bottom: none; }
    .col-actions { white-space: nowrap; }
    .col-actions a + a { margin-left: 0.5rem; }
    .btn {
      display: inline-block;
      padding: 0.45rem 1rem;
      border-radius: 6px;
      font-size: 0.9rem;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      text-decoration: none;
      line-height: 1.3;
    }
    .btn:hover { text-decoration: none; background: var(--row-alt); }
    .btn-primary {
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
    }
    .btn-primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); color: #fff; }
    .btn-sm { padding: 0.3rem 0.65rem; font-size: 0.82rem; }
    form.form-card {
      margin: 0;
      padding: 0;
      border: none;
      background: transparent;
    }
    .form-grid {
      display: grid;
      gap: 1rem;
      max-width: 42rem;
    }
    @media (min-width: 560px) {
      .form-grid.cols-2 { grid-template-columns: 1fr 1fr; }
    }
    .field { display: flex; flex-direction: column; gap: 0.35rem; }
    .field label, .field .label-text { font-size: 0.88rem; font-weight: 600; color: var(--muted); }
    .field input[type="text"],
    .field input[type="number"],
    .field input[type="date"],
    .field input[type="file"],
    .field select,
    .field textarea {
      width: 100%;
      max-width: 100%;
      padding: 0.5rem 0.65rem;
      border: 1px solid var(--border);
      border-radius: 6px;
      font-size: 0.95rem;
    }
    .field textarea { min-height: 4rem; resize: vertical; }
    .form-actions { margin-top: 1rem; display: flex; flex-wrap: wrap; gap: 0.5rem; }
    .detail-dl {
      display: grid;
      grid-template-columns: auto 1fr;
      gap: 0.5rem 1.25rem;
      max-width: 40rem;
    }
    .detail-dl dt {
      margin: 0;
      font-weight: 600;
      color: var(--muted);
      font-size: 0.88rem;
    }
    .detail-dl dd { margin: 0; }
    .process-panel {
      background: var(--success-bg);
      border: 1px solid #b8d4c4;
      border-radius: var(--radius);
      padding: 1rem 1.15rem;
      margin-top: 1rem;
    }
    .process-panel .panel-title {
      font-weight: 700;
      color: #1e5c3a;
      margin: 0 0 0.75rem;
      font-size: 1rem;
    }
    table.process-table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
    table.process-table th, table.process-table td {
      padding: 0.5rem 0.6rem;
      border: 1px solid #b8d4c4;
      text-align: left;
    }
    table.process-table th { background: #d4eadc; color: #143d28; }
    table.process-table tbody tr:nth-child(even) { background: rgba(255,255,255,0.6); }
    .preview-box {
      margin-top: 0.75rem;
      padding: 0.75rem;
      background: var(--row-alt);
      border-radius: var(--radius);
      border: 1px dashed var(--border);
    }
    .preview-hint {
      margin: 0.35rem 0 0;
      font-size: 0.82rem;
      color: var(--muted);
    }
    /* 右下のつまみでマウスドラッグ拡大。中身はスクロールで全体確認 */
    .preview-viewport {
      margin-top: 0.5rem;
      resize: both;
      overflow: auto;
      min-width: 200px;
      min-height: 200px;
      width: 100%;
      height: clamp(260px, 58vh, 640px);
      max-width: 100%;
      box-sizing: border-box;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: #fafbfc;
      box-shadow: inset 0 0 0 1px rgba(255,255,255,0.8);
    }
    .preview-viewport img.preview-img {
      display: block;
      width: auto;
      height: auto;
      max-width: none;
      max-height: none;
      border-radius: 4px;
    }
    .preview-viewport iframe.preview-pdf {
      display: block;
      width: 100%;
      height: 100%;
      min-height: 240px;
      border: none;
      border-radius: 4px;
      background: #525659;
    }
    .actions { margin-top: 1.25rem; display: flex; flex-wrap: wrap; gap: 0.5rem; }
    ul.plain { margin: 0.5rem 0; padding-left: 1.25rem; }
    .app-subnav {
      background: #e8edf4;
      border-bottom: 1px solid var(--border);
      padding: 0.4rem 1rem;
    }
    .app-subnav-inner {
      max-width: 1200px;
      margin: 0 auto;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.35rem 1rem;
      font-size: 0.88rem;
    }
    .subnav-label { font-weight: 700; color: var(--header); margin-right: 0.25rem; }
    .subnav-link {
      padding: 0.3rem 0.65rem;
      border-radius: 6px;
      color: var(--text);
      font-weight: 500;
    }
    .subnav-link:hover { background: #d8e2f0; text-decoration: none; color: var(--header); }
    .filter-bar { margin-bottom: 1rem; display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }
    .drawing-detail-grid {
      display: grid;
      gap: 1.25rem;
    }
    @media (min-width: 960px) {
      .drawing-detail-grid { grid-template-columns: 1fr 1fr; align-items: start; }
    }
    .drawing-col-left, .drawing-col-right { min-width: 0; }
    .preview-pdf-landscape-wrap {
      margin-top: 0.5rem;
      width: 100%;
      border-radius: 8px;
      overflow: hidden;
      border: 1px solid #1a1a1a;
      background: linear-gradient(180deg, #3d3d3d 0%, #2a2a2a 100%);
      box-shadow: inset 0 2px 8px rgba(0,0,0,0.35);
    }
    .preview-pdf-landscape-wrap iframe.preview-pdf-wide {
      display: block;
      width: 100%;
      height: min(72vh, 680px);
      min-height: 380px;
      border: none;
    }
    .drawing-meta-panel .field { margin-bottom: 0.65rem; }
    .process-step-card {
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 0.85rem 1rem;
      margin-bottom: 0.85rem;
      background: var(--surface);
    }
    .process-step-card.done {
      background: #d4edda;
      border-color: #28a745;
    }
    .process-step-card h4 { margin: 0 0 0.65rem; font-size: 0.98rem; color: var(--header); }
    .work-type-row { display: flex; flex-wrap: wrap; gap: 1rem; margin-bottom: 0.75rem; }
    .drawing-mini-list { margin: 0.25rem 0 0; padding-left: 1.1rem; font-size: 0.88rem; }
    .unit-row td { vertical-align: top; }
    .alert-msg { color: #b02a37; font-size: 0.9rem; margin-bottom: 0.75rem; }
    details.process-accordion {
      border: 1px solid var(--border);
      border-radius: 8px;
      margin-bottom: 0.65rem;
      background: var(--surface);
    }
    details.process-accordion.done { border-color: #28a745; background: #f0fff4; }
    details.process-accordion > summary.process-summary {
      list-style: none;
      cursor: pointer;
      padding: 0.65rem 0.85rem;
      display: flex;
      align-items: flex-start;
      gap: 0.5rem;
      font-size: 0.92rem;
    }
    details.process-accordion > summary::-webkit-details-marker { display: none; }
    details.process-accordion > summary::marker { display: none; }
    .acc-icon {
      display: inline-flex;
      width: 1.25rem;
      height: 1.25rem;
      align-items: center;
      justify-content: center;
      font-weight: 700;
      color: var(--header);
      border: 1px solid var(--border);
      border-radius: 4px;
      flex-shrink: 0;
      transition: transform 0.15s ease;
      line-height: 1;
    }
    details.process-accordion[open] > summary .acc-icon { transform: rotate(45deg); }
    .acc-summary-main { flex: 1; line-height: 1.45; }
    .process-accordion-body {
      padding: 0 0.85rem 0.85rem;
      border-top: 1px solid var(--row-alt);
    }
    .process-accordion-body .process-step-form { margin: 0; padding-top: 0.75rem; }
  </style>
</head>
<body>
  <header class="app-header">
    <div class="app-header-inner">
      <h1 class="app-title">シナダ社内管理システム</h1>
      <p class="app-sub">プロジェクト・ユニット・図面・工程</p>
    </div>
  </header>
  <nav class="app-nav" aria-label="メインメニュー">
    <div class="app-nav-inner">
      <a class="nav-link" href="{{ url_for('projects_list') }}">プロジェクト</a>
      <a class="nav-link" href="{{ url_for('units_list') }}">ユニット</a>
      <a class="nav-link" href="{{ url_for('drawings_list') }}">図面</a>
      <a class="nav-link" href="{{ url_for('masters_index') }}">マスター</a>
    </div>
  </nav>
  <nav class="app-subnav" aria-label="ユニット・図面">
    <div class="app-subnav-inner">
      <span class="subnav-label">ユニット</span>
      <a class="subnav-link" href="{{ url_for('units_list') }}">ユニット一覧</a>
      <a class="subnav-link" href="{{ url_for('drawings_list') }}">図面一覧</a>
    </div>
  </nav>
  <main class="app-main">
    {{ content|safe }}
  </main>
</body>
</html>
"""


def render_page(content_html: str, **ctx):
    return render_template_string(BASE_HTML, content=render_template_string(content_html, **ctx))


@app.route("/")
def index():
    return redirect(url_for("projects_list"))


@app.get("/uploads/<path:filename>")
def uploads(filename):
    return send_from_directory(UPLOAD_DIR, filename)


# --- マスター設定 ---


@app.get("/masters")
def masters_index():
    html = """
    <div class="page-header"><h2>マスター設定</h2></div>
    <div class="card">
      <ul class="plain">
        <li><a href="{{ url_for('master_companies_list') }}">会社マスター</a></li>
        <li><a href="{{ url_for('master_outsource_vendors_list') }}">外注先マスター</a>（協力会社作業で選択）</li>
        <li><a href="{{ url_for('master_internal_machines_list') }}">社内機械マスター</a>（社内作業で選択）</li>
        <li><a href="{{ url_for('master_internal_staff_list') }}">社内担当者マスター</a>（社内作業で選択）</li>
      </ul>
      <p class="small" style="margin-top:1rem;">プロジェクト登録時の会社は会社マスターから選択します。工程の社内／外注はそれぞれのマスターから選択してください。</p>
    </div>
    """
    return render_page(html)


@app.get("/masters/companies")
def master_companies_list():
    db = get_db()
    rows = db.execute("SELECT * FROM companies ORDER BY name").fetchall()
    html = """
    <div class="page-header">
      <h2>会社マスター</h2>
      <div class="page-actions"><a class="btn btn-primary" href="{{ url_for('master_company_new') }}">新規登録</a></div>
    </div>
    <div class="table-responsive">
    <table class="data-table">
      <tr><th>ID</th><th>会社名</th><th>登録日時</th><th class="col-actions">操作</th></tr>
      {% for r in rows %}
      <tr>
        <td>{{ r["id"] }}</td>
        <td><a href="{{ url_for('master_company_detail', company_id=r['id']) }}">{{ r["name"] }}</a></td>
        <td>{{ r["created_at"] }}</td>
        <td class="col-actions"><a class="btn btn-sm" href="{{ url_for('master_company_detail', company_id=r['id']) }}">詳細</a></td>
      </tr>
      {% endfor %}
    </table>
    </div>
    <p class="actions"><a class="btn" href="{{ url_for('masters_index') }}">マスター設定に戻る</a></p>
    """
    return render_page(html, rows=rows)


@app.route("/masters/companies/new", methods=["GET", "POST"])
def master_company_new():
    db = get_db()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if name:
            try:
                db.execute("INSERT INTO companies (name) VALUES (?)", (name,))
                db.commit()
            except sqlite3.IntegrityError:
                pass
        return redirect(url_for("master_companies_list"))

    html = """
    <div class="page-header"><h2>会社マスター — 新規登録</h2></div>
    <div class="card">
      <form method="post" class="form-card">
        <div class="form-grid">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="name">会社名</label>
            <input id="name" name="name" type="text" required>
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">登録</button>
          <a class="btn" href="{{ url_for('master_companies_list') }}">一覧に戻る</a>
        </div>
      </form>
    </div>
    """
    return render_page(html)


@app.route("/masters/companies/<int:company_id>", methods=["GET", "POST"])
def master_company_detail(company_id):
    db = get_db()
    row = db.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
    if not row:
        abort(404)

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "update":
            name = request.form.get("name", "").strip()
            if name:
                try:
                    db.execute("UPDATE companies SET name = ? WHERE id = ?", (name, company_id))
                    db.commit()
                except sqlite3.IntegrityError:
                    pass
        elif action == "delete":
            cnt = db.execute(
                "SELECT COUNT(*) FROM projects WHERE company_id = ?", (company_id,)
            ).fetchone()[0]
            if cnt == 0:
                db.execute("DELETE FROM companies WHERE id = ?", (company_id,))
                db.commit()
                return redirect(url_for("master_companies_list"))
        return redirect(url_for("master_company_detail", company_id=company_id))

    proj_count = db.execute(
        "SELECT COUNT(*) FROM projects WHERE company_id = ?", (company_id,)
    ).fetchone()[0]
    html = """
    <div class="page-header"><h2>会社マスター — 詳細</h2></div>
    <div class="card">
      <dl class="detail-dl">
        <dt>ID</dt><dd>{{ row["id"] }}</dd>
        <dt>紐づくプロジェクト</dt><dd>{{ proj_count }} 件</dd>
      </dl>
      <form method="post" class="form-card" style="margin-top:1rem;">
        <input type="hidden" name="action" value="update">
        <div class="field">
          <label for="name">会社名</label>
          <input id="name" name="name" type="text" value="{{ row['name'] }}" required>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">更新</button>
        </div>
      </form>
      <form method="post" class="form-card" style="margin-top:1rem;" onsubmit="return confirm('削除しますか？');">
        <input type="hidden" name="action" value="delete">
        <button type="submit" class="btn" {% if proj_count > 0 %}disabled title="プロジェクトで使用中のため削除不可"{% endif %}>削除</button>
      </form>
    </div>
    <p class="actions"><a class="btn" href="{{ url_for('master_companies_list') }}">一覧に戻る</a></p>
    """
    return render_page(html, row=row, proj_count=proj_count)


# --- 外注先マスター ---


@app.get("/masters/outsource-vendors")
def master_outsource_vendors_list():
    db = get_db()
    rows = db.execute("SELECT * FROM master_outsource_vendors ORDER BY name").fetchall()
    html = """
    <div class="page-header">
      <h2>外注先マスター</h2>
      <div class="page-actions"><a class="btn btn-primary" href="{{ url_for('master_outsource_vendor_new') }}">新規登録</a></div>
    </div>
    <div class="table-responsive">
    <table class="data-table">
      <tr><th>ID</th><th>外注先名</th><th>登録日時</th><th class="col-actions">操作</th></tr>
      {% for r in rows %}
      <tr>
        <td>{{ r["id"] }}</td>
        <td><a href="{{ url_for('master_outsource_vendor_detail', vendor_id=r['id']) }}">{{ r["name"] }}</a></td>
        <td>{{ r["created_at"] }}</td>
        <td class="col-actions"><a class="btn btn-sm" href="{{ url_for('master_outsource_vendor_detail', vendor_id=r['id']) }}">詳細</a></td>
      </tr>
      {% endfor %}
    </table>
    </div>
    <p class="actions"><a class="btn" href="{{ url_for('masters_index') }}">マスター設定に戻る</a></p>
    """
    return render_page(html, rows=rows)


@app.route("/masters/outsource-vendors/new", methods=["GET", "POST"])
def master_outsource_vendor_new():
    db = get_db()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if name:
            try:
                db.execute("INSERT INTO master_outsource_vendors (name) VALUES (?)", (name,))
                db.commit()
            except sqlite3.IntegrityError:
                pass
        return redirect(url_for("master_outsource_vendors_list"))

    html = """
    <div class="page-header"><h2>外注先マスター — 新規登録</h2></div>
    <div class="card">
      <form method="post" class="form-card">
        <div class="form-grid">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="name">外注先名</label>
            <input id="name" name="name" type="text" required>
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">登録</button>
          <a class="btn" href="{{ url_for('master_outsource_vendors_list') }}">一覧に戻る</a>
        </div>
      </form>
    </div>
    """
    return render_page(html)


@app.route("/masters/outsource-vendors/<int:vendor_id>", methods=["GET", "POST"])
def master_outsource_vendor_detail(vendor_id):
    db = get_db()
    row = db.execute("SELECT * FROM master_outsource_vendors WHERE id = ?", (vendor_id,)).fetchone()
    if not row:
        abort(404)

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "update":
            name = request.form.get("name", "").strip()
            if name:
                try:
                    db.execute("UPDATE master_outsource_vendors SET name = ? WHERE id = ?", (name, vendor_id))
                    db.commit()
                except sqlite3.IntegrityError:
                    pass
        elif action == "delete":
            cnt = db.execute(
                "SELECT COUNT(*) FROM drawing_process_steps WHERE outsource_vendor_id = ?", (vendor_id,)
            ).fetchone()[0]
            if cnt == 0:
                db.execute("DELETE FROM master_outsource_vendors WHERE id = ?", (vendor_id,))
                db.commit()
                return redirect(url_for("master_outsource_vendors_list"))
        return redirect(url_for("master_outsource_vendor_detail", vendor_id=vendor_id))

    use_count = db.execute(
        "SELECT COUNT(*) FROM drawing_process_steps WHERE outsource_vendor_id = ?", (vendor_id,)
    ).fetchone()[0]
    html = """
    <div class="page-header"><h2>外注先マスター — 詳細</h2></div>
    <div class="card">
      <dl class="detail-dl">
        <dt>ID</dt><dd>{{ row["id"] }}</dd>
        <dt>紐づく工程</dt><dd>{{ use_count }} 件</dd>
      </dl>
      <form method="post" class="form-card" style="margin-top:1rem;">
        <input type="hidden" name="action" value="update">
        <div class="field">
          <label for="name">外注先名</label>
          <input id="name" name="name" type="text" value="{{ row['name'] }}" required>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">更新</button>
        </div>
      </form>
      <form method="post" class="form-card" style="margin-top:1rem;" onsubmit="return confirm('削除しますか？');">
        <input type="hidden" name="action" value="delete">
        <button type="submit" class="btn" {% if use_count > 0 %}disabled title="工程で使用中のため削除不可"{% endif %}>削除</button>
      </form>
    </div>
    <p class="actions"><a class="btn" href="{{ url_for('master_outsource_vendors_list') }}">一覧に戻る</a></p>
    """
    return render_page(html, row=row, use_count=use_count)


# --- 社内機械マスター ---


@app.get("/masters/internal-machines")
def master_internal_machines_list():
    db = get_db()
    rows = db.execute("SELECT * FROM master_internal_machines ORDER BY name").fetchall()
    html = """
    <div class="page-header">
      <h2>社内機械マスター</h2>
      <div class="page-actions"><a class="btn btn-primary" href="{{ url_for('master_internal_machine_new') }}">新規登録</a></div>
    </div>
    <div class="table-responsive">
    <table class="data-table">
      <tr><th>ID</th><th>機械名</th><th>登録日時</th><th class="col-actions">操作</th></tr>
      {% for r in rows %}
      <tr>
        <td>{{ r["id"] }}</td>
        <td><a href="{{ url_for('master_internal_machine_detail', machine_id=r['id']) }}">{{ r["name"] }}</a></td>
        <td>{{ r["created_at"] }}</td>
        <td class="col-actions"><a class="btn btn-sm" href="{{ url_for('master_internal_machine_detail', machine_id=r['id']) }}">詳細</a></td>
      </tr>
      {% endfor %}
    </table>
    </div>
    <p class="actions"><a class="btn" href="{{ url_for('masters_index') }}">マスター設定に戻る</a></p>
    """
    return render_page(html, rows=rows)


@app.route("/masters/internal-machines/new", methods=["GET", "POST"])
def master_internal_machine_new():
    db = get_db()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if name:
            try:
                db.execute("INSERT INTO master_internal_machines (name) VALUES (?)", (name,))
                db.commit()
            except sqlite3.IntegrityError:
                pass
        return redirect(url_for("master_internal_machines_list"))

    html = """
    <div class="page-header"><h2>社内機械マスター — 新規登録</h2></div>
    <div class="card">
      <form method="post" class="form-card">
        <div class="form-grid">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="name">機械名</label>
            <input id="name" name="name" type="text" required>
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">登録</button>
          <a class="btn" href="{{ url_for('master_internal_machines_list') }}">一覧に戻る</a>
        </div>
      </form>
    </div>
    """
    return render_page(html)


@app.route("/masters/internal-machines/<int:machine_id>", methods=["GET", "POST"])
def master_internal_machine_detail(machine_id):
    db = get_db()
    row = db.execute("SELECT * FROM master_internal_machines WHERE id = ?", (machine_id,)).fetchone()
    if not row:
        abort(404)

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "update":
            name = request.form.get("name", "").strip()
            if name:
                try:
                    db.execute("UPDATE master_internal_machines SET name = ? WHERE id = ?", (name, machine_id))
                    db.commit()
                except sqlite3.IntegrityError:
                    pass
        elif action == "delete":
            cnt = db.execute(
                "SELECT COUNT(*) FROM drawing_process_steps WHERE internal_machine_id = ?", (machine_id,)
            ).fetchone()[0]
            if cnt == 0:
                db.execute("DELETE FROM master_internal_machines WHERE id = ?", (machine_id,))
                db.commit()
                return redirect(url_for("master_internal_machines_list"))
        return redirect(url_for("master_internal_machine_detail", machine_id=machine_id))

    use_count = db.execute(
        "SELECT COUNT(*) FROM drawing_process_steps WHERE internal_machine_id = ?", (machine_id,)
    ).fetchone()[0]
    html = """
    <div class="page-header"><h2>社内機械マスター — 詳細</h2></div>
    <div class="card">
      <dl class="detail-dl">
        <dt>ID</dt><dd>{{ row["id"] }}</dd>
        <dt>紐づく工程</dt><dd>{{ use_count }} 件</dd>
      </dl>
      <form method="post" class="form-card" style="margin-top:1rem;">
        <input type="hidden" name="action" value="update">
        <div class="field">
          <label for="name">機械名</label>
          <input id="name" name="name" type="text" value="{{ row['name'] }}" required>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">更新</button>
        </div>
      </form>
      <form method="post" class="form-card" style="margin-top:1rem;" onsubmit="return confirm('削除しますか？');">
        <input type="hidden" name="action" value="delete">
        <button type="submit" class="btn" {% if use_count > 0 %}disabled title="工程で使用中のため削除不可"{% endif %}>削除</button>
      </form>
    </div>
    <p class="actions"><a class="btn" href="{{ url_for('master_internal_machines_list') }}">一覧に戻る</a></p>
    """
    return render_page(html, row=row, use_count=use_count)


# --- 社内担当者マスター ---


@app.get("/masters/internal-staff")
def master_internal_staff_list():
    db = get_db()
    rows = db.execute("SELECT * FROM master_internal_staff ORDER BY name").fetchall()
    html = """
    <div class="page-header">
      <h2>社内担当者マスター</h2>
      <div class="page-actions"><a class="btn btn-primary" href="{{ url_for('master_internal_staff_new') }}">新規登録</a></div>
    </div>
    <div class="table-responsive">
    <table class="data-table">
      <tr><th>ID</th><th>担当者名</th><th>登録日時</th><th class="col-actions">操作</th></tr>
      {% for r in rows %}
      <tr>
        <td>{{ r["id"] }}</td>
        <td><a href="{{ url_for('master_internal_staff_detail', staff_id=r['id']) }}">{{ r["name"] }}</a></td>
        <td>{{ r["created_at"] }}</td>
        <td class="col-actions"><a class="btn btn-sm" href="{{ url_for('master_internal_staff_detail', staff_id=r['id']) }}">詳細</a></td>
      </tr>
      {% endfor %}
    </table>
    </div>
    <p class="actions"><a class="btn" href="{{ url_for('masters_index') }}">マスター設定に戻る</a></p>
    """
    return render_page(html, rows=rows)


@app.route("/masters/internal-staff/new", methods=["GET", "POST"])
def master_internal_staff_new():
    db = get_db()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if name:
            try:
                db.execute("INSERT INTO master_internal_staff (name) VALUES (?)", (name,))
                db.commit()
            except sqlite3.IntegrityError:
                pass
        return redirect(url_for("master_internal_staff_list"))

    html = """
    <div class="page-header"><h2>社内担当者マスター — 新規登録</h2></div>
    <div class="card">
      <form method="post" class="form-card">
        <div class="form-grid">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="name">担当者名</label>
            <input id="name" name="name" type="text" required>
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">登録</button>
          <a class="btn" href="{{ url_for('master_internal_staff_list') }}">一覧に戻る</a>
        </div>
      </form>
    </div>
    """
    return render_page(html)


@app.route("/masters/internal-staff/<int:staff_id>", methods=["GET", "POST"])
def master_internal_staff_detail(staff_id):
    db = get_db()
    row = db.execute("SELECT * FROM master_internal_staff WHERE id = ?", (staff_id,)).fetchone()
    if not row:
        abort(404)

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "update":
            name = request.form.get("name", "").strip()
            if name:
                try:
                    db.execute("UPDATE master_internal_staff SET name = ? WHERE id = ?", (name, staff_id))
                    db.commit()
                except sqlite3.IntegrityError:
                    pass
        elif action == "delete":
            cnt = db.execute(
                "SELECT COUNT(*) FROM drawing_process_steps WHERE internal_staff_id = ?", (staff_id,)
            ).fetchone()[0]
            if cnt == 0:
                db.execute("DELETE FROM master_internal_staff WHERE id = ?", (staff_id,))
                db.commit()
                return redirect(url_for("master_internal_staff_list"))
        return redirect(url_for("master_internal_staff_detail", staff_id=staff_id))

    use_count = db.execute(
        "SELECT COUNT(*) FROM drawing_process_steps WHERE internal_staff_id = ?", (staff_id,)
    ).fetchone()[0]
    html = """
    <div class="page-header"><h2>社内担当者マスター — 詳細</h2></div>
    <div class="card">
      <dl class="detail-dl">
        <dt>ID</dt><dd>{{ row["id"] }}</dd>
        <dt>紐づく工程</dt><dd>{{ use_count }} 件</dd>
      </dl>
      <form method="post" class="form-card" style="margin-top:1rem;">
        <input type="hidden" name="action" value="update">
        <div class="field">
          <label for="name">担当者名</label>
          <input id="name" name="name" type="text" value="{{ row['name'] }}" required>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">更新</button>
        </div>
      </form>
      <form method="post" class="form-card" style="margin-top:1rem;" onsubmit="return confirm('削除しますか？');">
        <input type="hidden" name="action" value="delete">
        <button type="submit" class="btn" {% if use_count > 0 %}disabled title="工程で使用中のため削除不可"{% endif %}>削除</button>
      </form>
    </div>
    <p class="actions"><a class="btn" href="{{ url_for('master_internal_staff_list') }}">一覧に戻る</a></p>
    """
    return render_page(html, row=row, use_count=use_count)


# --- プロジェクト ---


def _project_sort_params():
    sort = request.args.get("sort", "id")
    order = request.args.get("order", "desc")
    allowed = {"id", "company", "project_name", "due_date", "created_at"}
    if sort not in allowed:
        sort = "id"
    if order not in ("asc", "desc"):
        order = "desc"
    col = {
        "id": "p.id",
        "company": "c.name",
        "project_name": "p.project_name",
        "due_date": "p.due_date",
        "created_at": "p.created_at",
    }[sort]
    return sort, order, col


def _sort_link(base_sort, current_sort, current_order):
    if current_sort == base_sort:
        next_order = "asc" if current_order == "desc" else "desc"
    else:
        next_order = "asc"
    return url_for("projects_list", sort=base_sort, order=next_order)


@app.get("/projects")
def projects_list():
    db = get_db()
    sort, order, col_sql = _project_sort_params()
    order_sql = "ASC" if order == "asc" else "DESC"
    rows = db.execute(
        f"""
        SELECT p.*, c.name AS company_name
        FROM projects p
        JOIN companies c ON c.id = p.company_id
        ORDER BY {col_sql} {order_sql}
        """
    ).fetchall()
    html = """
    <div class="page-header">
      <h2>プロジェクト管理</h2>
      <div class="page-actions"><a class="btn btn-primary" href="{{ url_for('project_new') }}">新規登録</a></div>
    </div>
    <div class="table-responsive">
    <table class="data-table">
      <tr>
        <th>ID</th>
        <th><a href="{{ link_company }}">会社{% if sort_key == 'company' %} {% if order == 'asc' %}▲{% else %}▼{% endif %}{% endif %}</a></th>
        <th><a href="{{ link_pname }}">プロジェクト名{% if sort_key == 'project_name' %} {% if order == 'asc' %}▲{% else %}▼{% endif %}{% endif %}</a></th>
        <th><a href="{{ link_due }}">納期{% if sort_key == 'due_date' %} {% if order == 'asc' %}▲{% else %}▼{% endif %}{% endif %}</a></th>
        <th>金額</th>
        <th class="col-actions">操作</th>
      </tr>
      {% for r in rows %}
      <tr>
        <td>{{ r["id"] }}</td>
        <td>{{ r["company_name"] }}</td>
        <td>{{ r["project_name"] }}</td>
        <td>{{ r["due_date"] }}</td>
        <td>{{ r["order_amount"] if r["order_amount"] is not none else "—" }}</td>
        <td class="col-actions">
          <a class="btn btn-sm" href="{{ url_for('project_detail', project_id=r['id']) }}">詳細</a>
          <a class="btn btn-sm" href="{{ url_for('project_edit', project_id=r['id']) }}">編集</a>
          <form method="post" action="{{ url_for('project_delete', project_id=r['id']) }}" style="display:inline;" onsubmit="return confirm('当プロジェクトに紐づくユニット、図面がすべて削除されますがよろしいですか？');">
            <button type="submit" class="btn btn-sm" style="color:#b02a37;border-color:#d4a5aa;">削除</button>
          </form>
        </td>
      </tr>
      {% endfor %}
    </table>
    </div>
    """
    return render_page(
        html,
        rows=rows,
        sort_key=sort,
        order=order,
        link_company=_sort_link("company", sort, order),
        link_pname=_sort_link("project_name", sort, order),
        link_due=_sort_link("due_date", sort, order),
    )


@app.post("/projects/<int:project_id>/delete")
def project_delete(project_id):
    db = get_db()
    row = db.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        abort(404)
    delete_files_for_project(db, project_id)
    db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    db.commit()
    return redirect(url_for("projects_list"))


@app.route("/projects/new", methods=["GET", "POST"])
def project_new():
    db = get_db()
    companies = db.execute("SELECT id, name FROM companies ORDER BY name").fetchall()

    if request.method == "POST":
        company_id = request.form.get("company_id", "").strip()
        project_name = request.form.get("project_name", "").strip()
        due_date = request.form.get("due_date", "").strip()
        order_amount = _parse_int(request.form.get("order_amount"))
        if company_id and project_name and due_date and order_amount is not None:
            db.execute(
                """
                INSERT INTO projects (company_id, project_name, due_date, order_amount)
                VALUES (?, ?, ?, ?)
                """,
                (company_id, project_name, due_date, order_amount),
            )
            db.commit()
            return redirect(url_for("projects_list"))
        return redirect(url_for("project_new"))

    html = """
    <div class="page-header"><h2>プロジェクト管理 — 新規登録</h2></div>
    <div class="card">
      <p class="small">会社は<a href="{{ url_for('masters_index') }}">マスター設定</a>で事前登録してください。プロジェクト名はここで入力します。</p>
      <form method="post" class="form-card" style="margin-top:1rem;">
        <div class="form-grid cols-2">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="company_id">会社</label>
            <select id="company_id" name="company_id" required>
              <option value="">選択してください</option>
              {% for c in companies %}
              <option value="{{ c['id'] }}">{{ c["name"] }}</option>
              {% endfor %}
            </select>
          </div>
          <div class="field" style="grid-column: 1 / -1;">
            <label for="project_name">プロジェクト名</label>
            <input id="project_name" name="project_name" type="text" required>
          </div>
          <div class="field">
            <label for="due_date">納期</label>
            <input id="due_date" name="due_date" type="date" required>
          </div>
          <div class="field">
            <label for="order_amount">受注金額</label>
            <input id="order_amount" name="order_amount" type="number" min="0" step="1" required>
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">登録</button>
          <a class="btn" href="{{ url_for('projects_list') }}">一覧に戻る</a>
        </div>
      </form>
    </div>
    """
    return render_page(html, companies=companies)


@app.get("/projects/<int:project_id>")
def project_detail(project_id):
    db = get_db()
    row = db.execute(
        """
        SELECT p.*, c.name AS company_name
        FROM projects p
        JOIN companies c ON c.id = p.company_id
        WHERE p.id = ?
        """,
        (project_id,),
    ).fetchone()
    if not row:
        abort(404)

    units = db.execute(
        "SELECT * FROM units WHERE project_id = ? ORDER BY id DESC", (project_id,)
    ).fetchall()
    html = """
    <div class="page-header">
      <h2>プロジェクト詳細</h2>
      <div class="page-actions">
        <a class="btn btn-primary" href="{{ url_for('project_edit', project_id=row['id']) }}">編集</a>
        <a class="btn" href="{{ url_for('projects_list') }}">一覧に戻る</a>
      </div>
    </div>
    <div class="card">
      <dl class="detail-dl">
        <dt>ID</dt><dd>{{ row["id"] }}</dd>
        <dt>会社</dt><dd>{{ row["company_name"] }}</dd>
        <dt>プロジェクト名</dt><dd>{{ row["project_name"] }}</dd>
        <dt>納期</dt><dd>{{ row["due_date"] }}</dd>
        <dt>受注金額</dt><dd>{{ row["order_amount"] if row["order_amount"] is not none else "—" }}</dd>
        <dt>作成日時</dt><dd>{{ row["created_at"] }}</dd>
      </dl>
    </div>
    <div class="card">
      <h3>ユニット一覧</h3>
      <p class="page-actions" style="margin-bottom:0.75rem;"><a class="btn btn-primary btn-sm" href="{{ url_for('unit_new') }}?project_id={{ row['id'] }}">ユニットを追加</a></p>
      <div class="table-responsive">
      <table class="data-table">
        <tr><th>ID</th><th>ユニット名</th><th class="col-actions">操作</th></tr>
        {% for u in units %}
        <tr>
          <td>{{ u["id"] }}</td>
          <td>{{ u["name"] }}</td>
          <td class="col-actions">
            <a class="btn btn-sm" href="{{ url_for('unit_detail', unit_id=u['id']) }}">詳細</a>
            <a class="btn btn-sm" href="{{ url_for('unit_edit', unit_id=u['id']) }}">編集</a>
          </td>
        </tr>
        {% endfor %}
      </table>
      </div>
    </div>
    """
    return render_page(html, row=row, units=units)


@app.route("/projects/<int:project_id>/edit", methods=["GET", "POST"])
def project_edit(project_id):
    db = get_db()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        abort(404)

    companies = db.execute("SELECT id, name FROM companies ORDER BY name").fetchall()

    if request.method == "POST":
        company_id = request.form.get("company_id", "").strip()
        project_name = request.form.get("project_name", "").strip()
        due_date = request.form.get("due_date", "").strip()
        order_amount = _parse_int(request.form.get("order_amount"))
        if company_id and project_name and due_date and order_amount is not None:
            db.execute(
                """
                UPDATE projects SET company_id = ?, project_name = ?, due_date = ?, order_amount = ?
                WHERE id = ?
                """,
                (company_id, project_name, due_date, order_amount, project_id),
            )
            db.commit()
            return redirect(url_for("project_detail", project_id=project_id))

    html = """
    <div class="page-header">
      <h2>プロジェクト編集</h2>
      <div class="page-actions">
        <a class="btn" href="{{ url_for('project_detail', project_id=row['id']) }}">詳細へ戻る</a>
      </div>
    </div>
    <div class="card">
      <form method="post" class="form-card">
        <div class="form-grid cols-2">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="company_id">会社</label>
            <select id="company_id" name="company_id" required>
              {% for c in companies %}
              <option value="{{ c['id'] }}" {% if c['id'] == row['company_id'] %}selected{% endif %}>{{ c["name"] }}</option>
              {% endfor %}
            </select>
          </div>
          <div class="field" style="grid-column: 1 / -1;">
            <label for="project_name">プロジェクト名</label>
            <input id="project_name" name="project_name" type="text" value="{{ row['project_name'] }}" required>
          </div>
          <div class="field">
            <label for="due_date">納期</label>
            <input id="due_date" name="due_date" type="date" value="{{ row['due_date'] }}" required>
          </div>
          <div class="field">
            <label for="order_amount">受注金額</label>
            <input id="order_amount" name="order_amount" type="number" min="0" step="1" value="{{ row['order_amount'] if row['order_amount'] is not none else '' }}" required>
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">保存</button>
          <a class="btn" href="{{ url_for('projects_list') }}">一覧へ</a>
        </div>
      </form>
    </div>
    """
    return render_page(html, row=row, companies=companies)


# --- ユニット ---


@app.get("/units")
def units_list():
    db = get_db()
    project_filter = request.args.get("project_id", type=int)
    projects_filter = db.execute(
        """
        SELECT p.id, c.name AS company_name, p.project_name
        FROM projects p
        JOIN companies c ON c.id = p.company_id
        ORDER BY p.id DESC
        """
    ).fetchall()

    selected_project = None
    if project_filter:
        selected_project = db.execute(
            """
            SELECT p.id, c.name AS company_name, p.project_name, p.due_date, p.order_amount
            FROM projects p
            JOIN companies c ON c.id = p.company_id
            WHERE p.id = ?
            """,
            (project_filter,),
        ).fetchone()

    q = """
        SELECT u.*, c.name AS company_name, p.project_name, p.due_date AS project_due_date
        FROM units u
        JOIN projects p ON p.id = u.project_id
        JOIN companies c ON c.id = p.company_id
    """
    params = []
    if project_filter:
        q += " WHERE u.project_id = ?"
        params.append(project_filter)
    q += " ORDER BY u.id DESC"
    rows = db.execute(q, params).fetchall()

    unit_drawings = {}
    for u in rows:
        unit_drawings[u["id"]] = db.execute(
            """
            SELECT id, drawing_name, drawing_number FROM drawings
            WHERE unit_id = ? ORDER BY id DESC
            """,
            (u["id"],),
        ).fetchall()

    html = """
    <div class="page-header">
      <h2>ユニット管理</h2>
      <div class="page-actions"><a class="btn btn-primary" href="{{ url_for('unit_new') }}">新規登録</a></div>
    </div>
    <form method="get" class="filter-bar card" style="padding:0.75rem 1rem;margin-bottom:1rem;">
      <label for="pf" class="small" style="font-weight:600;">プロジェクトで絞込</label>
      <select id="pf" name="project_id" onchange="this.form.submit()">
        <option value="">（すべて）</option>
        {% for p in projects_filter %}
        <option value="{{ p['id'] }}" {% if project_filter == p['id'] %}selected{% endif %}>
          #{{ p["id"] }} {{ p["company_name"] }} / {{ p["project_name"] }}
        </option>
        {% endfor %}
      </select>
      <noscript><button type="submit" class="btn btn-sm">適用</button></noscript>
    </form>
    {% if selected_project %}
    <div class="card" style="padding:0.75rem 1rem;margin:-0.25rem 0 1rem;">
      <div class="small" style="font-weight:700;margin-bottom:0.25rem;">絞込中プロジェクト</div>
      <div><strong>#{{ selected_project["id"] }}</strong> {{ selected_project["company_name"] }} / {{ selected_project["project_name"] }}</div>
      <div class="small" style="margin-top:0.25rem;">
        納期：<strong>{{ selected_project["due_date"] or "—" }}</strong>　
        受注金額：<strong>{{ selected_project["order_amount"] if selected_project["order_amount"] is not none else "—" }}</strong>
      </div>
    </div>
    {% endif %}
    <div class="table-responsive">
    <table class="data-table">
      <tr>
        <th>ID</th><th>会社</th><th>プロジェクト</th><th>ユニット名</th><th>納期</th><th>図面（セット）</th><th>金額</th><th class="col-actions">操作</th>
      </tr>
      {% for r in rows %}
      <tr class="unit-row">
        <td>{{ r["id"] }}</td>
        <td>{{ r["company_name"] }}</td>
        <td>{{ r["project_name"] }} (#{{ r["project_id"] }})</td>
        <td>{{ r["name"] }}</td>
        <td>{{ r["project_due_date"] }}</td>
        <td>
          <ul class="drawing-mini-list">
            {% for dr in unit_drawings[r['id']] %}
            <li>
              <a href="{{ url_for('drawing_detail', drawing_id=dr['id']) }}">{{ dr["drawing_name"] }}</a>
              <span class="small">({{ dr["drawing_number"] }})</span>
            </li>
            {% else %}
            <li class="small">図面なし</li>
            {% endfor %}
          </ul>
        </td>
        <td>{{ r["order_amount"] if r["order_amount"] is not none else "—" }}</td>
        <td class="col-actions">
          <a class="btn btn-sm" href="{{ url_for('unit_detail', unit_id=r['id']) }}">詳細</a>
          <a class="btn btn-sm" href="{{ url_for('unit_edit', unit_id=r['id']) }}">編集</a>
          <form method="post" action="{{ url_for('unit_delete', unit_id=r['id']) }}" style="display:inline;" onsubmit="return confirm('当ユニットに紐づく図面がすべて削除されますがよろしいですか？');">
            <button type="submit" class="btn btn-sm" style="color:#b02a37;border-color:#d4a5aa;">削除</button>
          </form>
        </td>
      </tr>
      {% endfor %}
    </table>
    </div>
    """
    return render_page(
        html,
        rows=rows,
        unit_drawings=unit_drawings,
        projects_filter=projects_filter,
        project_filter=project_filter,
        selected_project=selected_project,
    )


@app.post("/units/<int:unit_id>/delete")
def unit_delete(unit_id):
    db = get_db()
    row = db.execute("SELECT id FROM units WHERE id = ?", (unit_id,)).fetchone()
    if not row:
        abort(404)
    delete_files_for_unit(db, unit_id)
    db.execute("DELETE FROM units WHERE id = ?", (unit_id,))
    db.commit()
    return redirect(url_for("units_list"))


@app.route("/units/new", methods=["GET", "POST"])
def unit_new():
    db = get_db()
    pre_project = request.args.get("project_id", type=int)

    if request.method == "POST":
        project_id = request.form.get("project_id", "").strip()
        name = request.form.get("name", "").strip()
        order_amount = _parse_int(request.form.get("order_amount"))
        if project_id and name and order_amount is not None:
            db.execute(
                "INSERT INTO units (project_id, name, order_amount) VALUES (?, ?, ?)",
                (project_id, name, order_amount),
            )
            db.commit()
            new_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            return redirect(url_for("unit_detail", unit_id=new_id))
        return redirect(url_for("unit_new"))

    projects_data = db.execute(
        """
        SELECT p.id, c.name AS company_name, p.project_name
        FROM projects p
        JOIN companies c ON c.id = p.company_id
        ORDER BY p.id DESC
        """
    ).fetchall()
    html = """
    <div class="page-header"><h2>ユニット管理 — 新規登録</h2></div>
    <div class="card">
      <form method="post" class="form-card">
        <div class="form-grid">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="project_id">プロジェクト</label>
            <select id="project_id" name="project_id" required>
              <option value="">選択してください</option>
              {% for p in projects_data %}
              <option value="{{ p['id'] }}" {% if pre_project and p['id'] == pre_project %}selected{% endif %}>
                #{{ p["id"] }} {{ p["company_name"] }} / {{ p["project_name"] }}
              </option>
              {% endfor %}
            </select>
          </div>
          <div class="field" style="grid-column: 1 / -1;">
            <label for="name">ユニット名</label>
            <input id="name" name="name" type="text" required>
          </div>
          <div class="field" style="grid-column: 1 / -1;">
            <label for="order_amount">受注金額</label>
            <input id="order_amount" name="order_amount" type="number" min="0" step="1" required>
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">登録</button>
          <a class="btn" href="{{ url_for('units_list') }}">一覧に戻る</a>
        </div>
      </form>
    </div>
    """
    return render_page(html, projects_data=projects_data, pre_project=pre_project)


@app.get("/units/<int:unit_id>")
def unit_detail(unit_id):
    db = get_db()
    row = db.execute(
        """
        SELECT u.*, c.name AS company_name, p.project_name, p.due_date AS project_due_date
        FROM units u
        JOIN projects p ON p.id = u.project_id
        JOIN companies c ON c.id = p.company_id
        WHERE u.id = ?
        """,
        (unit_id,),
    ).fetchone()
    if not row:
        abort(404)

    drawings = db.execute(
        "SELECT * FROM drawings WHERE unit_id = ? ORDER BY id DESC", (unit_id,)
    ).fetchall()
    html = """
    <div class="page-header">
      <h2>ユニット詳細</h2>
      <div class="page-actions">
        <a class="btn btn-primary" href="{{ url_for('unit_edit', unit_id=row['id']) }}">編集</a>
        <a class="btn" href="{{ url_for('units_list') }}">一覧に戻る</a>
      </div>
    </div>
    <div class="card">
      <dl class="detail-dl">
        <dt>ID</dt><dd>{{ row["id"] }}</dd>
        <dt>ユニット名</dt><dd>{{ row["name"] }}</dd>
        <dt>プロジェクト</dt><dd>{{ row["company_name"] }} / {{ row["project_name"] }} (#{{ row["project_id"] }})</dd>
        <dt>プロジェクト納期</dt><dd>{{ row["project_due_date"] }}</dd>
        <dt>受注金額</dt><dd>{{ row["order_amount"] if row["order_amount"] is not none else "—" }}</dd>
        <dt>作成日時</dt><dd>{{ row["created_at"] }}</dd>
      </dl>
    </div>
    <div class="card">
      <h3>図面一覧</h3>
      <p class="page-actions" style="margin-bottom:0.75rem;"><a class="btn btn-primary btn-sm" href="{{ url_for('drawing_new') }}?unit_id={{ row['id'] }}">図面を追加</a></p>
      <div class="table-responsive">
      <table class="data-table">
        <tr><th>ID</th><th>名前</th><th>図番</th><th class="col-actions">操作</th></tr>
        {% for d in drawings %}
        <tr>
          <td>{{ d["id"] }}</td>
          <td>{{ d["drawing_name"] }}</td>
          <td>{{ d["drawing_number"] }}</td>
          <td class="col-actions">
            <a class="btn btn-sm" href="{{ url_for('drawing_detail', drawing_id=d['id']) }}">詳細</a>
            <a class="btn btn-sm" href="{{ url_for('drawing_edit', drawing_id=d['id']) }}">編集</a>
          </td>
        </tr>
        {% endfor %}
      </table>
      </div>
    </div>
    """
    return render_page(html, row=row, drawings=drawings)


@app.route("/units/<int:unit_id>/edit", methods=["GET", "POST"])
def unit_edit(unit_id):
    db = get_db()
    row = db.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
    if not row:
        abort(404)

    projects_data = db.execute(
        """
        SELECT p.id, c.name AS company_name, p.project_name
        FROM projects p
        JOIN companies c ON c.id = p.company_id
        ORDER BY p.id DESC
        """
    ).fetchall()

    if request.method == "POST":
        project_id = request.form.get("project_id", "").strip()
        name = request.form.get("name", "").strip()
        order_amount = _parse_int(request.form.get("order_amount"))
        if project_id and name and order_amount is not None:
            db.execute(
                "UPDATE units SET project_id = ?, name = ?, order_amount = ? WHERE id = ?",
                (project_id, name, order_amount, unit_id),
            )
            db.commit()
            return redirect(url_for("unit_detail", unit_id=unit_id))

    html = """
    <div class="page-header">
      <h2>ユニット編集</h2>
      <div class="page-actions"><a class="btn" href="{{ url_for('unit_detail', unit_id=row['id']) }}">詳細へ戻る</a></div>
    </div>
    <div class="card">
      <form method="post" class="form-card">
        <div class="form-grid">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="project_id">プロジェクト</label>
            <select id="project_id" name="project_id" required>
              {% for p in projects_data %}
              <option value="{{ p['id'] }}" {% if p['id'] == row['project_id'] %}selected{% endif %}>
                #{{ p["id"] }} {{ p["company_name"] }} / {{ p["project_name"] }}
              </option>
              {% endfor %}
            </select>
          </div>
          <div class="field" style="grid-column: 1 / -1;">
            <label for="name">ユニット名</label>
            <input id="name" name="name" type="text" value="{{ row['name'] }}" required>
          </div>
          <div class="field" style="grid-column: 1 / -1;">
            <label for="order_amount">受注金額</label>
            <input id="order_amount" name="order_amount" type="number" min="0" step="1" value="{{ row['order_amount'] if row['order_amount'] is not none else '' }}" required>
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">保存</button>
          <a class="btn" href="{{ url_for('units_list') }}">一覧へ</a>
        </div>
      </form>
    </div>
    """
    return render_page(html, row=row, projects_data=projects_data)


# --- 図面 ---


@app.get("/drawings")
def drawings_list():
    db = get_db()
    drawing_rows = db.execute(
        """
        SELECT d.*, u.name AS unit_name, c.name AS company_name, p.project_name
        FROM drawings d
        JOIN units u ON u.id = d.unit_id
        JOIN projects p ON p.id = u.project_id
        JOIN companies c ON c.id = p.company_id
        ORDER BY d.id DESC
        """
    ).fetchall()

    rows_preview = [drawing_row_with_preview(r) for r in drawing_rows]
    html = """
    <div class="page-header">
      <h2>図面管理</h2>
      <div class="page-actions"><a class="btn btn-primary" href="{{ url_for('drawing_new') }}">新規登録</a></div>
    </div>
    <div class="table-responsive">
    <table class="data-table">
      <tr>
        <th>ID</th><th>会社</th><th>プロジェクト</th><th>ユニット</th><th>名前</th><th>図番</th>
        <th>プレビュー</th><th>納期</th><th class="col-actions">操作</th>
      </tr>
      {% for d in rows_preview %}
      <tr>
        <td>{{ d["id"] }}</td>
        <td>{{ d["company_name"] }}</td>
        <td>{{ d["project_name"] }}</td>
        <td>{{ d["unit_name"] }}</td>
        <td>{{ d["drawing_name"] }}</td>
        <td>{{ d["drawing_number"] }}</td>
        <td>
          {% if d["preview_type"] == "image" %}
            <img src="{{ url_for('uploads', filename=d['drawing_path']) }}" alt="" style="max-width: 100px; max-height: 70px; border-radius:4px;">
          {% elif d["preview_type"] == "pdf" %}
            <span class="small">PDF</span>
          {% elif d["drawing_path"] %}
            <span class="small">ファイル</span>
          {% else %}
            -
          {% endif %}
        </td>
        <td>{{ d["due_date"] or "-" }}</td>
        <td class="col-actions">
          <a class="btn btn-sm" href="{{ url_for('drawing_detail', drawing_id=d['id']) }}">詳細</a>
          <a class="btn btn-sm" href="{{ url_for('drawing_edit', drawing_id=d['id']) }}">編集</a>
        </td>
      </tr>
      {% endfor %}
    </table>
    </div>
    """
    return render_page(html, rows_preview=rows_preview)


@app.route("/drawings/new", methods=["GET", "POST"])
def drawing_new():
    db = get_db()
    pre_unit = request.args.get("unit_id", type=int)

    if request.method == "POST":
        unit_id = request.form.get("unit_id", "").strip()
        drawing_name = request.form.get("drawing_name", "").strip()
        drawing_number = request.form.get("drawing_number", "").strip()
        drawing_file = request.files.get("drawing_file")
        order_date = request.form.get("order_date", "").strip()
        due_date = request.form.get("due_date", "").strip()
        material_arrival_date = request.form.get("material_arrival_date", "").strip()
        vendor_company_name = request.form.get("vendor_company_name", "").strip()
        material_cost = request.form.get("material_cost", "").strip()
        saved_file_name = save_uploaded_drawing(drawing_file)

        if unit_id and drawing_name and drawing_number:
            db.execute(
                """
                INSERT INTO drawings (
                    unit_id, drawing_name, drawing_number, drawing_path, order_date, due_date,
                    material_arrival_date, vendor_company_name, material_cost
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    unit_id,
                    drawing_name,
                    drawing_number,
                    saved_file_name,
                    order_date or None,
                    due_date or None,
                    material_arrival_date or None,
                    vendor_company_name or None,
                    int(material_cost) if material_cost else None,
                ),
            )
            new_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            ensure_process_steps(db, new_id)
            db.commit()
            return redirect(url_for("drawing_detail", drawing_id=new_id))
        return redirect(url_for("drawing_new"))

    units_data = db.execute(
        """
        SELECT u.id, u.name, c.name AS company_name, p.project_name
        FROM units u
        JOIN projects p ON p.id = u.project_id
        JOIN companies c ON c.id = p.company_id
        ORDER BY u.id DESC
        """
    ).fetchall()
    html = """
    <div class="page-header"><h2>図面管理 — 新規登録</h2></div>
    <div class="card">
      <form method="post" enctype="multipart/form-data" class="form-card">
        <div class="form-grid cols-2">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="unit_id">ユニット</label>
            <select id="unit_id" name="unit_id" required>
              <option value="">選択してください</option>
              {% for u in units_data %}
              <option value="{{ u['id'] }}" {% if pre_unit and u['id'] == pre_unit %}selected{% endif %}>
                #{{ u["id"] }} {{ u["company_name"] }} / {{ u["project_name"] }} / {{ u["name"] }}
              </option>
              {% endfor %}
            </select>
          </div>
          <div class="field">
            <label for="drawing_name">名前</label>
            <input id="drawing_name" name="drawing_name" type="text" required>
          </div>
          <div class="field">
            <label for="drawing_number">図番</label>
            <input id="drawing_number" name="drawing_number" type="text" required>
          </div>
          <div class="field" style="grid-column: 1 / -1;">
            <label for="drawing_file">図面ファイル</label>
            <input id="drawing_file" name="drawing_file" type="file" accept=".pdf,.png,.jpg,.jpeg,.gif,.webp">
          </div>
          <div class="field">
            <label for="order_date">受注日</label>
            <input id="order_date" name="order_date" type="date">
          </div>
          <div class="field">
            <label for="due_date">納期</label>
            <input id="due_date" name="due_date" type="date">
          </div>
          <div class="field">
            <label for="material_arrival_date">材料入荷日</label>
            <input id="material_arrival_date" name="material_arrival_date" type="date">
          </div>
          <div class="field">
            <label for="vendor_company_name">材料会社名</label>
            <input id="vendor_company_name" name="vendor_company_name" type="text">
          </div>
          <div class="field">
            <label for="material_cost">材料金額</label>
            <input id="material_cost" name="material_cost" type="number" min="0">
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">登録</button>
          <a class="btn" href="{{ url_for('drawings_list') }}">一覧に戻る</a>
        </div>
      </form>
    </div>
    """
    return render_page(html, units_data=units_data, pre_unit=pre_unit)


@app.route("/drawings/<int:drawing_id>/edit", methods=["GET", "POST"])
def drawing_edit(drawing_id):
    db = get_db()
    row = db.execute("SELECT * FROM drawings WHERE id = ?", (drawing_id,)).fetchone()
    if not row:
        abort(404)

    units_data = db.execute(
        """
        SELECT u.id, u.name, c.name AS company_name, p.project_name
        FROM units u
        JOIN projects p ON p.id = u.project_id
        JOIN companies c ON c.id = p.company_id
        ORDER BY u.id DESC
        """
    ).fetchall()

    if request.method == "POST":
        unit_id = request.form.get("unit_id", "").strip()
        drawing_name = request.form.get("drawing_name", "").strip()
        drawing_number = request.form.get("drawing_number", "").strip()
        order_date = request.form.get("order_date", "").strip()
        due_date = request.form.get("due_date", "").strip()
        material_arrival_date = request.form.get("material_arrival_date", "").strip()
        vendor_company_name = request.form.get("vendor_company_name", "").strip()
        material_cost = request.form.get("material_cost", "").strip()
        drawing_file = request.files.get("drawing_file")

        if unit_id and drawing_name and drawing_number:
            current_path = row["drawing_path"]
            new_name = save_uploaded_drawing(drawing_file)
            if new_name:
                delete_uploaded_file(current_path)
                final_path = new_name
            else:
                final_path = current_path

            db.execute(
                """
                UPDATE drawings SET
                    unit_id = ?, drawing_name = ?, drawing_number = ?, drawing_path = ?,
                    order_date = ?, due_date = ?, material_arrival_date = ?,
                    vendor_company_name = ?, material_cost = ?
                WHERE id = ?
                """,
                (
                    unit_id,
                    drawing_name,
                    drawing_number,
                    final_path,
                    order_date or None,
                    due_date or None,
                    material_arrival_date or None,
                    vendor_company_name or None,
                    int(material_cost) if material_cost else None,
                    drawing_id,
                ),
            )
            db.commit()
            return redirect(url_for("drawing_detail", drawing_id=drawing_id))

    d = drawing_row_with_preview(row)
    od = row["order_date"] or ""
    dd = row["due_date"] or ""
    mad = row["material_arrival_date"] or ""
    mc = row["material_cost"]
    mc_val = str(mc) if mc is not None else ""

    html = """
    <div class="page-header">
      <h2>図面編集</h2>
      <div class="page-actions"><a class="btn" href="{{ url_for('drawing_detail', drawing_id=d['id']) }}">詳細へ戻る</a></div>
    </div>
    <div class="card">
      {% if d['drawing_path'] %}
      <p class="small">現在のファイル: <a href="{{ url_for('uploads', filename=d['drawing_path']) }}" target="_blank">{{ d['drawing_path'] }}</a>（新しいファイルを選ぶと差し替えます）</p>
      {% endif %}
      <form method="post" enctype="multipart/form-data" class="form-card" style="margin-top:0.75rem;">
        <div class="form-grid cols-2">
          <div class="field" style="grid-column: 1 / -1;">
            <label for="unit_id">ユニット</label>
            <select id="unit_id" name="unit_id" required>
              {% for u in units_data %}
              <option value="{{ u['id'] }}" {% if u['id'] == row['unit_id'] %}selected{% endif %}>
                #{{ u["id"] }} {{ u["company_name"] }} / {{ u["project_name"] }} / {{ u["name"] }}
              </option>
              {% endfor %}
            </select>
          </div>
          <div class="field">
            <label for="drawing_name">名前</label>
            <input id="drawing_name" name="drawing_name" type="text" value="{{ row['drawing_name'] }}" required>
          </div>
          <div class="field">
            <label for="drawing_number">図番</label>
            <input id="drawing_number" name="drawing_number" type="text" value="{{ row['drawing_number'] }}" required>
          </div>
          <div class="field" style="grid-column: 1 / -1;">
            <label for="drawing_file">図面ファイル（差し替え）</label>
            <input id="drawing_file" name="drawing_file" type="file" accept=".pdf,.png,.jpg,.jpeg,.gif,.webp">
          </div>
          <div class="field">
            <label for="order_date">受注日</label>
            <input id="order_date" name="order_date" type="date" value="{{ od }}">
          </div>
          <div class="field">
            <label for="due_date">納期</label>
            <input id="due_date" name="due_date" type="date" value="{{ dd }}">
          </div>
          <div class="field">
            <label for="material_arrival_date">材料入荷日</label>
            <input id="material_arrival_date" name="material_arrival_date" type="date" value="{{ mad }}">
          </div>
          <div class="field">
            <label for="vendor_company_name">材料会社名</label>
            <input id="vendor_company_name" name="vendor_company_name" type="text" value="{{ row['vendor_company_name'] or '' }}">
          </div>
          <div class="field">
            <label for="material_cost">材料金額</label>
            <input id="material_cost" name="material_cost" type="number" min="0" value="{{ mc_val }}">
          </div>
        </div>
        <div class="form-actions">
          <button type="submit" class="btn btn-primary">保存</button>
          <a class="btn" href="{{ url_for('drawings_list') }}">一覧へ</a>
        </div>
      </form>
    </div>
    """
    return render_page(html, row=row, d=d, od=od, dd=dd, mad=mad, mc_val=mc_val, units_data=units_data)


@app.post("/drawings/<int:drawing_id>/delete")
def drawing_delete(drawing_id):
    db = get_db()
    row = db.execute(
        "SELECT drawing_path, unit_id FROM drawings WHERE id = ?", (drawing_id,)
    ).fetchone()
    if not row:
        abort(404)
    delete_uploaded_file(row["drawing_path"])
    uid = row["unit_id"]
    db.execute("DELETE FROM drawings WHERE id = ?", (drawing_id,))
    db.commit()
    return redirect(url_for("unit_detail", unit_id=uid))


@app.post("/drawings/<int:drawing_id>/process/add")
def add_drawing_process_step(drawing_id):
    db = get_db()
    if not db.execute("SELECT id FROM drawings WHERE id = ?", (drawing_id,)).fetchone():
        abort(404)
    m = db.execute(
        "SELECT COALESCE(MAX(step_number), 0) FROM drawing_process_steps WHERE drawing_id = ?",
        (drawing_id,),
    ).fetchone()[0]
    new_sn = int(m) + 1
    db.execute(
        """
        INSERT INTO drawing_process_steps (drawing_id, step_number, work_type, is_completed)
        VALUES (?, ?, 'internal', 0)
        """,
        (drawing_id, new_sn),
    )
    db.commit()
    return redirect(url_for("drawing_detail", drawing_id=drawing_id))


@app.post("/drawings/<int:drawing_id>/process/<int:step_num>")
def save_drawing_process_step(drawing_id, step_num):
    if step_num < 1:
        abort(404)
    db = get_db()
    if not db.execute("SELECT id FROM drawings WHERE id = ?", (drawing_id,)).fetchone():
        abort(404)

    work_type = request.form.get("work_type", "internal")
    if work_type not in ("internal", "partner"):
        work_type = "internal"

    row = db.execute(
        "SELECT * FROM drawing_process_steps WHERE drawing_id = ? AND step_number = ?",
        (drawing_id, step_num),
    ).fetchone()
    if not row:
        db.execute(
            """
            INSERT OR IGNORE INTO drawing_process_steps
                (drawing_id, step_number, work_type, is_completed)
            VALUES (?, ?, 'internal', 0)
            """,
            (drawing_id, step_num),
        )
        row = db.execute(
            "SELECT * FROM drawing_process_steps WHERE drawing_id = ? AND step_number = ?",
            (drawing_id, step_num),
        ).fetchone()
    if not row:
        abort(404)

    def _r(key):
        try:
            return row[key]
        except (KeyError, IndexError):
            return None

    if work_type == "internal":
        imid = _parse_int(request.form.get("internal_machine_id"))
        isid = _parse_int(request.form.get("internal_staff_id"))
        machine_name = None
        internal_contact = None
        if imid:
            mr = db.execute("SELECT name FROM master_internal_machines WHERE id = ?", (imid,)).fetchone()
            if mr:
                machine_name = mr["name"]
            else:
                imid = None
        if isid:
            sr = db.execute("SELECT name FROM master_internal_staff WHERE id = ?", (isid,)).fetchone()
            if sr:
                internal_contact = sr["name"]
            else:
                isid = None
        internal_scheduled_at = request.form.get("internal_scheduled_at", "").strip() or None
        estimated_hours = _parse_float(request.form.get("estimated_hours"))
        actual_hours = _parse_float(request.form.get("actual_hours"))
        ovid = _r("outsource_vendor_id")
        partner_company = _r("partner_company")
        partner_contact = _r("partner_contact")
        partner_scheduled_at = _r("partner_scheduled_at")
        estimated_amount = _r("estimated_amount")
        invoice_amount = _r("invoice_amount")
    else:
        ovid = _parse_int(request.form.get("outsource_vendor_id"))
        partner_company = None
        if ovid:
            vr = db.execute("SELECT name FROM master_outsource_vendors WHERE id = ?", (ovid,)).fetchone()
            if vr:
                partner_company = vr["name"]
            else:
                ovid = None
        partner_contact = request.form.get("partner_contact", "").strip() or None
        partner_scheduled_at = request.form.get("partner_scheduled_at", "").strip() or None
        estimated_hours = _parse_float(request.form.get("estimated_hours"))
        estimated_amount = _parse_int(request.form.get("estimated_amount"))
        actual_hours = _parse_float(request.form.get("actual_hours"))
        invoice_amount = _parse_int(request.form.get("invoice_amount"))
        imid = _r("internal_machine_id")
        isid = _r("internal_staff_id")
        machine_name = _r("machine_name")
        internal_contact = _r("internal_contact")
        internal_scheduled_at = _r("internal_scheduled_at")

    mark_complete = request.form.get("mark_complete") == "1"

    was_completed = row["is_completed"]
    new_completed = was_completed
    if mark_complete and actual_hours is not None:
        if step_num > 1:
            prev = db.execute(
                "SELECT is_completed FROM drawing_process_steps WHERE drawing_id = ? AND step_number = ?",
                (drawing_id, step_num - 1),
            ).fetchone()
            if not prev or not prev["is_completed"]:
                return redirect(url_for("drawing_detail", drawing_id=drawing_id, err="prev"))
        new_completed = 1

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        """
        UPDATE drawing_process_steps SET
            work_type = ?, machine_name = ?, internal_contact = ?, internal_scheduled_at = ?,
            partner_company = ?, partner_contact = ?, partner_scheduled_at = ?,
            estimated_hours = ?, estimated_amount = ?, actual_hours = ?, invoice_amount = ?,
            is_completed = ?, updated_at = ?,
            internal_machine_id = ?, internal_staff_id = ?, outsource_vendor_id = ?
        WHERE drawing_id = ? AND step_number = ?
        """,
        (
            work_type,
            machine_name,
            internal_contact,
            internal_scheduled_at,
            partner_company,
            partner_contact,
            partner_scheduled_at,
            estimated_hours,
            estimated_amount,
            actual_hours,
            invoice_amount,
            new_completed,
            ts,
            imid,
            isid,
            ovid,
            drawing_id,
            step_num,
        ),
    )
    db.commit()
    return redirect(url_for("drawing_detail", drawing_id=drawing_id))


@app.route("/drawings/<int:drawing_id>", methods=["GET"])
def drawing_detail(drawing_id):
    db = get_db()
    row = db.execute(
        """
        SELECT d.*, u.id AS unit_id, u.name AS unit_name,
               c.name AS company_name, p.project_name, p.id AS project_id
        FROM drawings d
        JOIN units u ON u.id = d.unit_id
        JOIN projects p ON p.id = u.project_id
        JOIN companies c ON c.id = p.company_id
        WHERE d.id = ?
        """,
        (drawing_id,),
    ).fetchone()
    if not row:
        abort(404)

    err = request.args.get("err")
    ensure_process_steps(db, drawing_id)

    d = drawing_row_with_preview(row)
    steps_raw = db.execute(
        """
        SELECT * FROM drawing_process_steps
        WHERE drawing_id = ? ORDER BY step_number
        """,
        (drawing_id,),
    ).fetchall()
    by_num = {}
    steps = []
    for st in steps_raw:
        sd = {k: st[k] for k in st.keys()}
        wt = sd.get("work_type") or "internal"
        raw_i = st["internal_scheduled_at"]
        raw_p = st["partner_scheduled_at"]
        sd["summary_work_date"] = _fmt_short_schedule(raw_p if wt == "partner" else raw_i)
        sd["internal_scheduled_at"] = _fmt_datetime_local(raw_i)
        sd["partner_scheduled_at"] = _fmt_datetime_local(raw_p)
        by_num[sd["step_number"]] = sd
        steps.append(sd)
    for sd in steps:
        sn = sd["step_number"]
        prev = by_num.get(sn - 1)
        sd["prev_done"] = sn == 1 or (prev is not None and prev["is_completed"])
        _backfill_process_master_ids(db, sd)

    machines = db.execute("SELECT id, name FROM master_internal_machines ORDER BY name").fetchall()
    staff_rows = db.execute("SELECT id, name FROM master_internal_staff ORDER BY name").fetchall()
    vendors = db.execute("SELECT id, name FROM master_outsource_vendors ORDER BY name").fetchall()

    html = """
    <div class="page-header">
      <h2>図面詳細</h2>
      <div class="page-actions">
        <a class="btn btn-primary" href="{{ url_for('drawing_edit', drawing_id=d['id']) }}">編集</a>
        <form method="post" action="{{ url_for('drawing_delete', drawing_id=d['id']) }}" style="display:inline;" onsubmit="return confirm('この図面を削除しますか？関連する工程データも削除されます。');">
          <button type="submit" class="btn" style="color:#b02a37;border-color:#d4a5aa;">図面削除</button>
        </form>
        <a class="btn" href="{{ url_for('unit_detail', unit_id=d['unit_id']) }}">ユニットへ</a>
        <a class="btn" href="{{ url_for('drawings_list') }}">一覧に戻る</a>
      </div>
    </div>
    {% if err == 'prev' %}
    <p class="alert-msg">前工程を完了にしてから、完了にできます。</p>
    {% endif %}
    <p class="small" style="margin-bottom:0.75rem;">{{ d["company_name"] }} ／ {{ d["project_name"] }} ／ {{ d["unit_name"] }}</p>
    <div class="drawing-detail-grid">
      <div class="card drawing-col-left">
        <h3>図面</h3>
        <p><strong>名前</strong> {{ d["drawing_name"] }}</p>
        <p><strong>図番</strong> {{ d["drawing_number"] }}</p>
        {% if d["drawing_path"] %}
        <p class="small"><a href="{{ url_for('uploads', filename=d['drawing_path']) }}" target="_blank">ファイルを開く</a></p>
        {% endif %}
        {% if d["preview_type"] == "pdf" %}
        <div class="preview-pdf-landscape-wrap">
          <iframe class="preview-pdf-wide" src="{{ url_for('uploads', filename=d['drawing_path']) }}" title="PDF"></iframe>
        </div>
        <p class="small" style="margin-top:0.5rem;">横長の表示領域です。PDFビューアの機能で拡大・移動できます。</p>
        {% elif d["preview_type"] == "image" %}
        <div class="preview-box" style="margin-top:0.5rem;">
          <div class="preview-viewport" role="region" aria-label="図面プレビュー">
            <img class="preview-img" src="{{ url_for('uploads', filename=d['drawing_path']) }}" alt="">
          </div>
        </div>
        {% elif d["drawing_path"] %}
        <p class="small">プレビュー非対応形式です。</p>
        {% else %}
        <p class="small">未アップロード</p>
        {% endif %}
      </div>
      <div class="card drawing-col-right drawing-meta-panel">
        <h3>案件・材料</h3>
        <dl class="detail-dl">
          <dt>受注日</dt><dd>{{ d["order_date"] or "—" }}</dd>
          <dt>納期</dt><dd>{{ d["due_date"] or "—" }}</dd>
          <dt>材料入荷日</dt><dd>{{ d["material_arrival_date"] or "—" }}</dd>
          <dt>金額</dt><dd>{{ d["material_cost"] if d["material_cost"] is not none else "—" }}</dd>
          <dt>仕入先名</dt><dd>{{ d["vendor_company_name"] or "—" }}</dd>
        </dl>
        <h3 style="margin-top:1.25rem;">工程</h3>
        <p class="small">作業区分を選び、入力後「工程を保存」してください。社内・外注先・機械・担当者は<a href="{{ url_for('masters_index') }}">マスター設定</a>で登録した一覧から選択します。実工数を入れて保存すると完了確認が表示されます。完了は前工程完了後のみ可能です。</p>
        {% for st in steps %}
        {% set sn = st['step_number'] %}
        <details class="process-accordion {% if st['is_completed'] %}done{% endif %}">
          <summary class="process-summary">
            <span class="acc-icon" aria-hidden="true">+</span>
            <span class="acc-summary-main">
              <strong>工程{{ sn }}</strong>
              · {% if st['work_type'] == 'partner' %}協力会社{% else %}社内{% endif %}
              · {% if st['is_completed'] %}入力済{% else %}未入力{% endif %}
              · 作業日 {{ st['summary_work_date'] }}
            </span>
          </summary>
          <div class="process-accordion-body">
            {% if sn > 1 and not st['prev_done'] %}
            <p class="small" style="color:#b45309;">前工程を完了にしてから、完了登録できます。</p>
            {% endif %}
            <form method="post" action="{{ url_for('save_drawing_process_step', drawing_id=d['id'], step_num=sn) }}" class="process-step-form" data-step="{{ sn }}" data-was-completed="{{ 1 if st['is_completed'] else 0 }}">
              <div class="work-type-row">
                <label><input type="radio" name="work_type" value="internal" {% if st['work_type'] == 'internal' %}checked{% endif %}> 社内作業</label>
                <label><input type="radio" name="work_type" value="partner" {% if st['work_type'] == 'partner' %}checked{% endif %}> 協力会社作業</label>
              </div>
              <div class="fields-internal">
                <div class="field">
                  <label for="im-{{ sn }}">機械</label>
                  <select id="im-{{ sn }}" name="internal_machine_id">
                    <option value="">— 未選択 —</option>
                    {% for m in machines %}
                    <option value="{{ m['id'] }}" {% if st.get('internal_machine_id') == m['id'] %}selected{% endif %}>{{ m['name'] }}</option>
                    {% endfor %}
                  </select>
                </div>
                <div class="field">
                  <label for="is-{{ sn }}">担当者</label>
                  <select id="is-{{ sn }}" name="internal_staff_id">
                    <option value="">— 未選択 —</option>
                    {% for s in staff_rows %}
                    <option value="{{ s['id'] }}" {% if st.get('internal_staff_id') == s['id'] %}selected{% endif %}>{{ s['name'] }}</option>
                    {% endfor %}
                  </select>
                </div>
                <div class="field"><label>作業予定日時</label><input type="datetime-local" name="internal_scheduled_at" value="{{ st['internal_scheduled_at'] }}"></div>
                <div class="field"><label>見積もり工数 (h)</label><input type="number" step="0.1" min="0" name="estimated_hours" value="{{ st['estimated_hours'] if st['estimated_hours'] is not none else '' }}"></div>
                <div class="field"><label>実工数 (h)</label><input type="number" step="0.1" min="0" name="actual_hours" value="{{ st['actual_hours'] if st['actual_hours'] is not none else '' }}"></div>
              </div>
              <div class="fields-partner">
                <div class="field">
                  <label for="ov-{{ sn }}">外注先</label>
                  <select id="ov-{{ sn }}" name="outsource_vendor_id">
                    <option value="">— 未選択 —</option>
                    {% for v in vendors %}
                    <option value="{{ v['id'] }}" {% if st.get('outsource_vendor_id') == v['id'] %}selected{% endif %}>{{ v['name'] }}</option>
                    {% endfor %}
                  </select>
                </div>
                <div class="field"><label>担当者</label><input type="text" name="partner_contact" value="{{ st['partner_contact'] or '' }}"></div>
                <div class="field"><label>作業予定日時</label><input type="datetime-local" name="partner_scheduled_at" value="{{ st['partner_scheduled_at'] }}"></div>
                <div class="field"><label>見積もり工数 (h)</label><input type="number" step="0.1" min="0" name="estimated_hours" value="{{ st['estimated_hours'] if st['estimated_hours'] is not none else '' }}"></div>
                <div class="field"><label>見積金額</label><input type="number" min="0" name="estimated_amount" value="{{ st['estimated_amount'] if st['estimated_amount'] is not none else '' }}"></div>
                <div class="field"><label>実工数 (h)</label><input type="number" step="0.1" min="0" name="actual_hours" value="{{ st['actual_hours'] if st['actual_hours'] is not none else '' }}"></div>
                <div class="field"><label>請求金額</label><input type="number" min="0" name="invoice_amount" value="{{ st['invoice_amount'] if st['invoice_amount'] is not none else '' }}"></div>
              </div>
              <div class="form-actions" style="margin-top:0.5rem;">
                <button type="submit" class="btn btn-primary btn-sm">工程を保存</button>
              </div>
            </form>
          </div>
        </details>
        {% endfor %}
        <form method="post" action="{{ url_for('add_drawing_process_step', drawing_id=d['id']) }}" style="margin-top:0.75rem;">
          <button type="submit" class="btn btn-primary btn-sm">工程追加</button>
        </form>
      </div>
    </div>
    <script>
    (function() {
      function syncCard(form) {
        var wt = form.querySelector('input[name="work_type"]:checked');
        if (!wt) return;
        var v = wt.value;
        var fi = form.querySelector('.fields-internal');
        var fp = form.querySelector('.fields-partner');
        if (fi) {
          fi.style.display = (v === 'internal') ? 'block' : 'none';
          fi.querySelectorAll('input, select').forEach(function(el) { el.disabled = (v !== 'internal'); });
        }
        if (fp) {
          fp.style.display = (v === 'partner') ? 'block' : 'none';
          fp.querySelectorAll('input, select').forEach(function(el) { el.disabled = (v !== 'partner'); });
        }
      }
      document.querySelectorAll('details.process-accordion form.process-step-form').forEach(function(form) {
        form.querySelectorAll('input[name="work_type"]').forEach(function(r) {
          r.addEventListener('change', function() { syncCard(form); });
        });
        syncCard(form);
        form.addEventListener('submit', function(e) {
          syncCard(form);
          var was = parseInt(form.getAttribute('data-was-completed'), 10) === 1;
          if (was) return;
          var wtr = form.querySelector('input[name="work_type"]:checked');
          if (!wtr) return;
          var wt = wtr.value;
          var scope = wt === 'internal' ? form.querySelector('.fields-internal') : form.querySelector('.fields-partner');
          var ah = scope ? scope.querySelector('input[name="actual_hours"]') : null;
          if (!ah || !ah.value) return;
          if (!confirm('完了でよろしいでしょうか？')) {
            e.preventDefault();
            return;
          }
          var h = document.createElement('input');
          h.type = 'hidden';
          h.name = 'mark_complete';
          h.value = '1';
          form.appendChild(h);
        });
      });
    })();
    </script>
    """
    return render_page(
        html,
        d=d,
        steps=steps,
        err=err,
        machines=machines,
        staff_rows=staff_rows,
        vendors=vendors,
    )


if __name__ == "__main__":
    init_db()
    app.run(debug=True)
