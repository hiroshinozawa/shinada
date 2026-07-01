PRAGMA foreign_keys = ON;



CREATE TABLE IF NOT EXISTS companies (

    id INTEGER PRIMARY KEY AUTOINCREMENT,

    name TEXT NOT NULL UNIQUE,

    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP

);



CREATE TABLE IF NOT EXISTS projects (

    id INTEGER PRIMARY KEY AUTOINCREMENT,

    company_id INTEGER NOT NULL,

    project_name TEXT NOT NULL,

    due_date TEXT NOT NULL,

    order_amount INTEGER,

    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,

    FOREIGN KEY (company_id) REFERENCES companies(id)

);



CREATE TABLE IF NOT EXISTS units (

    id INTEGER PRIMARY KEY AUTOINCREMENT,

    project_id INTEGER NOT NULL,

    name TEXT NOT NULL,

    order_amount INTEGER,

    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,

    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE

);



CREATE TABLE IF NOT EXISTS drawings (

    id INTEGER PRIMARY KEY AUTOINCREMENT,

    unit_id INTEGER NOT NULL,

    drawing_name TEXT NOT NULL,

    drawing_number TEXT NOT NULL,

    drawing_path TEXT,

    order_date TEXT,

    due_date TEXT,

    material_arrival_date TEXT,

    vendor_company_name TEXT,

    material_cost INTEGER,

    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,

    FOREIGN KEY (unit_id) REFERENCES units(id) ON DELETE CASCADE

);



-- 工程で参照するマスター（先に定義）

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



-- 工程（図面ごと。初期は1〜6、追加で7以降も可）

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

    internal_machine_id INTEGER REFERENCES master_internal_machines(id) ON DELETE SET NULL,

    internal_staff_id INTEGER REFERENCES master_internal_staff(id) ON DELETE SET NULL,

    outsource_vendor_id INTEGER REFERENCES master_outsource_vendors(id) ON DELETE SET NULL,

    UNIQUE (drawing_id, step_number),

    FOREIGN KEY (drawing_id) REFERENCES drawings(id) ON DELETE CASCADE

);


