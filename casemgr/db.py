"""SQLite 資料庫：租戶、客戶、案件、來源證據、需求候選與確認值、報價版本、追問與異動事件。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id INTEGER PRIMARY KEY,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    industry TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    pin_hash TEXT,                 -- pbkdf2_sha256$迭代$salt$hash；未設定者無法登入
    UNIQUE (tenant_id, name)
);
CREATE TABLE IF NOT EXISTS company_aliases (
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    alias_norm TEXT NOT NULL,
    company_norm TEXT NOT NULL,
    PRIMARY KEY (tenant_id, alias_norm)
);
CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    case_no TEXT NOT NULL,
    company_name TEXT NOT NULL,
    company_norm TEXT NOT NULL,
    contact_email TEXT,            -- 登記信箱（歸案鍵之一）
    owner TEXT,                    -- 負責業務
    stage TEXT NOT NULL DEFAULT '可行性評估',
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_note TEXT,
    first_contact_on TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (tenant_id, case_no)
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    case_id INTEGER REFERENCES cases(id),
    kind TEXT NOT NULL,            -- 客戶來信 / 錄音逐字稿 / 業務筆記
    ref TEXT,                      -- 原檔名或附錄編號，例如 M24
    received_on TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    duplicate_of INTEGER REFERENCES sources(id),
    body TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_sources_fp ON sources(tenant_id, fingerprint);
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id),
    source_id INTEGER NOT NULL REFERENCES sources(id),
    field TEXT NOT NULL,
    value TEXT NOT NULL,           -- JSON 編碼
    quote TEXT,                    -- 原句
    said_on TEXT NOT NULL,
    approximate INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS requirements (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id),
    field TEXT NOT NULL,
    value TEXT NOT NULL,           -- JSON 編碼
    candidate_id INTEGER REFERENCES candidates(id),
    confirmed_by TEXT NOT NULL,
    reason TEXT,
    version INTEGER NOT NULL,
    confirmed_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS quotes (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id),
    version INTEGER NOT NULL,
    quote_date TEXT NOT NULL,
    cost INTEGER NOT NULL,
    mgmt_fee INTEGER NOT NULL,
    suggested_ex_tax INTEGER NOT NULL,
    floor_ex_tax INTEGER NOT NULL,
    price_ex_tax INTEGER NOT NULL,
    total_incl_tax INTEGER NOT NULL,
    margin TEXT NOT NULL,
    items TEXT NOT NULL,           -- JSON
    required_roles TEXT NOT NULL,  -- JSON
    status TEXT NOT NULL DEFAULT '待送核',  -- 待送核 / 待加簽 / 已核准 / 退回 / 已寄出 / 作廢
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (case_id, version)
);
CREATE TABLE IF NOT EXISTS quote_approvals (
    id INTEGER PRIMARY KEY,
    quote_id INTEGER NOT NULL REFERENCES quotes(id),
    role TEXT NOT NULL,            -- 以哪個角色簽核：業務主管 / 總經理
    staff_id INTEGER NOT NULL REFERENCES staff(id),
    decision TEXT NOT NULL,        -- 核准 / 退回
    note TEXT,
    at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_quote_approvals_q ON quote_approvals(quote_id);
CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id),
    sent_on TEXT NOT NULL,
    due_on TEXT NOT NULL,
    missing_fields TEXT NOT NULL,  -- JSON
    resolved_on TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    case_id INTEGER REFERENCES cases(id),
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail TEXT,                   -- JSON
    at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(path: str | Path = "data/casemgr.db") -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """替第一步驟建立的舊資料庫補上新欄位。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(staff)")}
    if "pin_hash" not in cols:
        conn.execute("ALTER TABLE staff ADD COLUMN pin_hash TEXT")
        conn.commit()
