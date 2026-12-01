"""簡易 PIN 登入：人員 PIN 以 PBKDF2-SHA256 加鹽雜湊存在 staff.pin_hash，不存明碼。
核准角色只認登入後的人員名單身分，不認畫面自選或來信宣稱的身分。"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from typing import Optional

from .cases import CaseError, log_event

_ALGO = "pbkdf2_sha256"
_ITER = 200_000
MIN_PIN_LEN = 4
MAX_FAILS = 5            # 連續輸錯幾次就暫停登入
LOCK_MINUTES = 15


def hash_pin(pin: str, *, iterations: int = _ITER) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt), iterations).hex()
    return f"{_ALGO}${iterations}${salt}${h}"


def verify_pin(pin: str, stored: Optional[str]) -> bool:
    if not stored or not pin:
        return False
    try:
        algo, it, salt, h = stored.split("$")
        if algo != _ALGO:
            return False
        calc = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt), int(it)).hex()
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(calc, h)


def set_pin(conn: sqlite3.Connection, tenant_id: int, name: str, pin: str, actor: str = "系統") -> None:
    pin = (pin or "").strip()
    if len(pin) < MIN_PIN_LEN or not pin.isdigit():
        raise CaseError(f"PIN 需為至少 {MIN_PIN_LEN} 位數字")
    cur = conn.execute("UPDATE staff SET pin_hash=? WHERE tenant_id=? AND name=?",
                       (hash_pin(pin), tenant_id, name))
    if cur.rowcount == 0:
        raise CaseError(f"人員名單中找不到「{name}」")
    log_event(conn, tenant_id, None, "設定PIN", actor, staff=name)
    conn.commit()


def recent_failures(conn: sqlite3.Connection, tenant_id: int, name: str) -> int:
    """最近 LOCK_MINUTES 分鐘內、上次登入成功之後的連續失敗次數。"""
    rows = conn.execute("SELECT kind FROM events WHERE tenant_id=? AND actor=? AND kind IN ('登入成功','登入失敗')"
                        " AND at >= datetime('now', ?) ORDER BY id DESC",
                        (tenant_id, name, f"-{LOCK_MINUTES} minutes")).fetchall()
    n = 0
    for r in rows:
        if r["kind"] == "登入成功":
            break
        n += 1
    return n


def is_locked(conn: sqlite3.Connection, tenant_id: int, name: str) -> bool:
    return recent_failures(conn, tenant_id, name) >= MAX_FAILS


def authenticate(conn: sqlite3.Connection, tenant_id: int, name: str, pin: str) -> Optional[dict]:
    """成功回傳 {id, tenant_id, name, role}；失敗回傳 None（不區分帳號不存在或 PIN 錯誤）。
    連續輸錯 MAX_FAILS 次後暫停登入 LOCK_MINUTES 分鐘（期間輸入正確 PIN 也不放行）。"""
    if is_locked(conn, tenant_id, name):
        log_event(conn, tenant_id, None, "登入鎖定中", name)
        conn.commit()
        return None
    row = conn.execute("SELECT id, tenant_id, name, role, pin_hash FROM staff"
                       " WHERE tenant_id=? AND name=? AND active=1", (tenant_id, name)).fetchone()
    ok = verify_pin(pin, row["pin_hash"] if row else None)
    log_event(conn, tenant_id, None, "登入成功" if ok else "登入失敗", name)
    conn.commit()
    if not ok:
        return None
    return {"id": row["id"], "tenant_id": row["tenant_id"], "name": row["name"], "role": row["role"]}


def apply_pin_hashes(conn: sqlite3.Connection, hashes: dict) -> int:
    """雲端部署用：從 Streamlit secrets 的 [pins] 讀 PIN 雜湊（鍵為「試用公司代碼.姓名」），寫入人員名單。
    只接受 hash_pin 產生的雜湊格式，不接受明碼。回傳套用筆數。"""
    n = 0
    for key, h in (hashes or {}).items():
        code, _, name = str(key).partition(".")
        if not name or not str(h).startswith(_ALGO + "$"):
            continue
        n += conn.execute("UPDATE staff SET pin_hash=? WHERE name=? AND tenant_id=(SELECT id FROM tenants WHERE code=?)",
                          (str(h), name, code)).rowcount
    conn.commit()
    return n


def verify_admin(pin: str, admin_hash: Optional[str]) -> bool:
    """系統管理者（千早數位，負責設定檔與備份）的 PIN；雜湊放在環境變數或 secrets 的 CASEMGR_ADMIN_PIN_HASH。"""
    return verify_pin(pin, admin_hash)
