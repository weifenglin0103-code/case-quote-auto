"""報價版本：保存試算結果與所需核准角色，並依序由業務主管核准、總經理加簽。寄送於下一步驟實作。

狀態流程：待送核 →（業務主管核准）→ 已核准，或需加簽時 → 待加簽 →（總經理核准）→ 已核准。
任一關退回 → 退回（需另建新版本重新送核）。新版本會作廢舊的未寄出版本。"""
from __future__ import annotations

import json
from datetime import date

from .cases import CaseError, get_case, get_tenant, log_event
from .config import Config
from .pricing import QuoteResult, required_approvals


def save_quote_version(conn, cfg: Config, tenant_id: int, case_id: int, q: QuoteResult,
                       quote_date: date, actor: str) -> int:
    case = get_case(conn, tenant_id, case_id)
    if case["stage"] not in ("提案", "範圍確認", "議價"):
        raise CaseError("需求確認並進入提案階段後才能建立報價版本")
    get_tenant(conn, tenant_id)
    roles = required_approvals(q.margin, q.total_incl_tax,
                               cfg.common.gm_margin_below, cfg.common.gm_total_incl_tax_at_least)
    ver = conn.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM quotes WHERE case_id=?",
                       (case_id,)).fetchone()["v"]
    # 新版本產生時，舊的未寄出版本作廢，需重新送核
    conn.execute("UPDATE quotes SET status='作廢' WHERE case_id=? AND status IN ('待送核','待加簽','已核准')",
                 (case_id,))
    items = [{"code": i.code, "label": i.label, "amount": int(i.amount)} for i in q.items]
    cur = conn.execute(
        "INSERT INTO quotes (case_id, version, quote_date, cost, mgmt_fee, suggested_ex_tax, floor_ex_tax,"
        " price_ex_tax, total_incl_tax, margin, items, required_roles, created_by)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (case_id, ver, quote_date.isoformat(), int(q.cost), int(q.mgmt_fee), int(q.suggested_ex_tax),
         int(q.floor_ex_tax), int(q.price_ex_tax), int(q.total_incl_tax), str(q.margin),
         json.dumps(items, ensure_ascii=False), json.dumps(roles, ensure_ascii=False), actor),
    )
    log_event(conn, tenant_id, case_id, "建立報價版本", actor, version=ver, price_ex_tax=int(q.price_ex_tax),
              manual_price=q.manual_price, required_roles=roles)
    conn.commit()
    return cur.lastrowid


# ---------- 核准與加簽 ----------

PENDING = ("待送核", "待加簽")
DECISIONS = ("核准", "退回")


def get_quote(conn, tenant_id: int, quote_id: int):
    row = conn.execute("SELECT q.*, c.tenant_id, c.case_no FROM quotes q JOIN cases c ON c.id=q.case_id"
                       " WHERE q.id=? AND c.tenant_id=?", (quote_id, tenant_id)).fetchone()
    if row is None:
        raise CaseError("找不到報價版本")
    return row


def approvals_of(conn, tenant_id: int, quote_id: int) -> list[dict]:
    get_quote(conn, tenant_id, quote_id)
    return [dict(r) for r in conn.execute(
        "SELECT a.role, s.name AS staff, a.decision, a.note, a.at FROM quote_approvals a"
        " JOIN staff s ON s.id=a.staff_id WHERE a.quote_id=? ORDER BY a.id", (quote_id,))]


def next_role(conn, quote) -> str | None:
    """尚待簽核的下一個角色；已全部核准或非待簽狀態時回傳 None。"""
    if quote["status"] not in PENDING:
        return None
    done = {r["role"] for r in conn.execute(
        "SELECT role FROM quote_approvals WHERE quote_id=? AND decision='核准'", (quote["id"],))}
    return next((r for r in json.loads(quote["required_roles"]) if r not in done), None)


def decide_quote(conn, tenant_id: int, quote_id: int, staff_id: int, decision: str, note: str = "") -> str:
    """由登入人員簽核報價，回傳新狀態。身分以人員名單 staff_id 為準。"""
    if decision not in DECISIONS:
        raise CaseError("簽核結果只能是核准或退回")
    quote = get_quote(conn, tenant_id, quote_id)
    staff = conn.execute("SELECT * FROM staff WHERE id=? AND tenant_id=? AND active=1",
                         (staff_id, tenant_id)).fetchone()
    if staff is None:
        raise CaseError("簽核人不在此公司的人員名單中")
    if quote["status"] not in PENDING:
        raise CaseError(f"此報價狀態為「{quote['status']}」，不可簽核")
    role = next_role(conn, quote)
    if role is None:
        raise CaseError("此報價已無待簽核關卡")
    if staff["role"] != role:
        raise CaseError(f"目前關卡需由「{role}」簽核，你的角色是「{staff['role']}」")
    if staff["name"] == quote["created_by"]:
        raise CaseError("不可簽核自己建立的報價")
    if conn.execute("SELECT 1 FROM quote_approvals WHERE quote_id=? AND staff_id=?",
                    (quote_id, staff_id)).fetchone():
        raise CaseError("同一人不可重複簽核同一份報價")
    note = (note or "").strip()
    if decision == "退回" and not note:
        raise CaseError("退回需填寫原因")

    conn.execute("INSERT INTO quote_approvals (quote_id, role, staff_id, decision, note) VALUES (?,?,?,?,?)",
                 (quote_id, role, staff_id, decision, note or None))
    if decision == "退回":
        new_status = "退回"
    else:
        new_status = "已核准" if next_role(conn, quote) is None else "待加簽"
    # 以原狀態為條件更新，避免兩人同時簽核造成狀態錯亂
    cur = conn.execute("UPDATE quotes SET status=? WHERE id=? AND status=?", (new_status, quote_id, quote["status"]))
    if cur.rowcount != 1:
        conn.rollback()
        raise CaseError("報價狀態已被變更，請重新整理後再試")
    log_event(conn, tenant_id, quote["case_id"], f"報價{decision}", staff["name"], version=quote["version"],
              role=role, status=new_status, note=note)
    conn.commit()
    return new_status


def pending_for(conn, tenant_id: int, staff_id: int) -> list[dict]:
    """列出此人目前可以簽核的報價（同公司、輪到其角色、非自己建立、尚未簽過）。"""
    staff = conn.execute("SELECT * FROM staff WHERE id=? AND tenant_id=? AND active=1",
                         (staff_id, tenant_id)).fetchone()
    if staff is None:
        return []
    rows = conn.execute("SELECT q.*, c.case_no, c.company_name FROM quotes q JOIN cases c ON c.id=q.case_id"
                        " WHERE c.tenant_id=? AND q.status IN ('待送核','待加簽') ORDER BY q.id", (tenant_id,))
    out = []
    for q in rows:
        if next_role(conn, q) != staff["role"] or q["created_by"] == staff["name"]:
            continue
        if conn.execute("SELECT 1 FROM quote_approvals WHERE quote_id=? AND staff_id=?",
                        (q["id"], staff_id)).fetchone():
            continue
        out.append(dict(q))
    return out
