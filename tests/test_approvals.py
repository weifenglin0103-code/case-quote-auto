"""報價核准與總經理加簽、PIN 登入。"""
import json
from datetime import date

import pytest

from casemgr import auth as A
from casemgr import cases as C
from casemgr import quotes as Q
from casemgr.config import load_config
from casemgr.db import connect
from casemgr.pricing import calculate_quote
from test_cases import _fill_event_case

CFG = load_config()


@pytest.fixture
def conn():
    c = connect(":memory:")
    C.seed_tenants(c, CFG)
    return c


def tid(conn, code):
    return conn.execute("SELECT id FROM tenants WHERE code=?", (code,)).fetchone()["id"]


def sid(conn, t, name):
    return conn.execute("SELECT id FROM staff WHERE tenant_id=? AND name=?", (t, name)).fetchone()["id"]


def make_quote(conn, t, manual=None, company="青禾基金會", by="業務B"):
    r = C.find_or_create_case(conn, t, company, f"a@{abs(hash(company))}.example", date(2026, 10, 1), "x")
    _fill_event_case(conn, t, r.case_id)
    C.advance_stage(conn, CFG, t, r.case_id, "提案", "業務B")
    q = calculate_quote([("all", "成本", 50550)], "0.12", "0.30", "0.18", manual_price_ex_tax=manual)
    return Q.save_quote_version(conn, CFG, t, r.case_id, q, date(2026, 10, 10), by), r.case_id


def status(conn, qid):
    return conn.execute("SELECT status FROM quotes WHERE id=?", (qid,)).fetchone()["status"]


# ---------- 核准流程 ----------

def test_manager_only_path(conn):
    t = tid(conn, "nixi")
    qid, _ = make_quote(conn, t)
    assert json.loads(conn.execute("SELECT required_roles FROM quotes WHERE id=?", (qid,)).fetchone()[0]) == ["業務主管"]
    assert Q.decide_quote(conn, t, qid, sid(conn, t, "主管B"), "核准") == "已核准"
    assert [a["staff"] for a in Q.approvals_of(conn, t, qid)] == ["主管B"]


def test_manager_then_gm_path(conn):
    t = tid(conn, "nixi")
    qid, _ = make_quote(conn, t, manual=58000)   # 低毛利，需總經理加簽
    assert "總經理" in json.loads(conn.execute("SELECT required_roles FROM quotes WHERE id=?", (qid,)).fetchone()[0])
    with pytest.raises(C.CaseError, match="業務主管"):
        Q.decide_quote(conn, t, qid, sid(conn, t, "總經理B"), "核准")       # 不可跳關
    assert Q.decide_quote(conn, t, qid, sid(conn, t, "主管B"), "核准") == "待加簽"
    with pytest.raises(C.CaseError):
        Q.decide_quote(conn, t, qid, sid(conn, t, "主管B"), "核准")         # 主管不可代簽加簽
    assert Q.decide_quote(conn, t, qid, sid(conn, t, "總經理B"), "核准") == "已核准"
    with pytest.raises(C.CaseError, match="不可簽核"):
        Q.decide_quote(conn, t, qid, sid(conn, t, "總經理B"), "核准")       # 已核准不可再簽
    kinds = [e["kind"] for e in conn.execute("SELECT kind FROM events WHERE case_id=(SELECT case_id FROM quotes WHERE id=?)", (qid,))]
    assert kinds.count("報價核准") == 2


def test_wrong_role_rejected(conn):
    t = tid(conn, "nixi")
    qid, _ = make_quote(conn, t, by="主管B")
    with pytest.raises(C.CaseError, match="業務主管"):
        Q.decide_quote(conn, t, qid, sid(conn, t, "業務B"), "核准")
    assert status(conn, qid) == "待送核"


def test_cannot_approve_own_quote(conn):
    t = tid(conn, "nixi")
    qid, _ = make_quote(conn, t, by="主管B")
    with pytest.raises(C.CaseError, match="自己"):
        Q.decide_quote(conn, t, qid, sid(conn, t, "主管B"), "核准")


def test_cross_tenant_rejected(conn):
    t, other = tid(conn, "nixi"), tid(conn, "muqi")
    qid, _ = make_quote(conn, t)
    with pytest.raises(C.CaseError, match="人員名單"):
        Q.decide_quote(conn, t, qid, sid(conn, other, "主管C"), "核准")      # 他公司主管
    with pytest.raises(C.CaseError, match="找不到報價"):
        Q.decide_quote(conn, other, qid, sid(conn, other, "主管C"), "核准")  # 以他公司身分查不到
    assert Q.pending_for(conn, other, sid(conn, other, "主管C")) == []


def test_inactive_staff_rejected(conn):
    t = tid(conn, "nixi")
    qid, _ = make_quote(conn, t)
    conn.execute("UPDATE staff SET active=0 WHERE tenant_id=? AND name='主管B'", (t,))
    with pytest.raises(C.CaseError, match="人員名單"):
        Q.decide_quote(conn, t, qid, sid(conn, t, "主管B"), "核准")


def test_reject_requires_reason_and_new_version_resubmits(conn):
    t = tid(conn, "nixi")
    qid, case_id = make_quote(conn, t)
    mgr = sid(conn, t, "主管B")
    with pytest.raises(C.CaseError, match="原因"):
        Q.decide_quote(conn, t, qid, mgr, "退回", "  ")
    assert Q.decide_quote(conn, t, qid, mgr, "退回", "管理費率需再確認") == "退回"
    assert Q.pending_for(conn, t, mgr) == []
    q = calculate_quote([("all", "成本", 50550)], "0.12", "0.30", "0.18")
    qid2 = Q.save_quote_version(conn, CFG, t, case_id, q, date(2026, 10, 11), "業務B")
    assert status(conn, qid) == "退回" and status(conn, qid2) == "待送核"
    assert [p["id"] for p in Q.pending_for(conn, t, mgr)] == [qid2]


def test_new_version_voids_approved_unsent(conn):
    t = tid(conn, "nixi")
    qid, case_id = make_quote(conn, t)
    Q.decide_quote(conn, t, qid, sid(conn, t, "主管B"), "核准")
    q = calculate_quote([("all", "成本", 50550)], "0.12", "0.30", "0.18")
    qid2 = Q.save_quote_version(conn, CFG, t, case_id, q, date(2026, 10, 11), "業務B")
    assert status(conn, qid) == "作廢"
    with pytest.raises(C.CaseError, match="作廢"):
        Q.decide_quote(conn, t, qid, sid(conn, t, "總經理B"), "核准")
    assert Q.approvals_of(conn, t, qid2) == []


def test_pending_for_lists_by_role(conn):
    t = tid(conn, "nixi")
    q1, _ = make_quote(conn, t, company="甲公司")
    q2, _ = make_quote(conn, t, manual=58000, company="乙公司")
    mgr, gm = sid(conn, t, "主管B"), sid(conn, t, "總經理B")
    assert {p["id"] for p in Q.pending_for(conn, t, mgr)} == {q1, q2}
    assert Q.pending_for(conn, t, gm) == []
    Q.decide_quote(conn, t, q2, mgr, "核准")
    assert [p["id"] for p in Q.pending_for(conn, t, mgr)] == [q1]
    assert [p["id"] for p in Q.pending_for(conn, t, gm)] == [q2]


def test_invalid_decision(conn):
    t = tid(conn, "nixi")
    qid, _ = make_quote(conn, t)
    with pytest.raises(C.CaseError):
        Q.decide_quote(conn, t, qid, sid(conn, t, "主管B"), "同意")


# ---------- PIN 登入 ----------

def test_pin_hash_roundtrip():
    h = A.hash_pin("2468", iterations=1000)
    assert "2468" not in h and A.verify_pin("2468", h)
    assert not A.verify_pin("2469", h) and not A.verify_pin("2468", None) and not A.verify_pin("2468", "garbage")


def test_authenticate(conn):
    t = tid(conn, "nixi")
    assert A.authenticate(conn, t, "主管B", "1234") is None        # 尚未設定 PIN
    with pytest.raises(C.CaseError):
        A.set_pin(conn, t, "主管B", "12")                           # 太短
    with pytest.raises(C.CaseError):
        A.set_pin(conn, t, "不存在", "1234")
    A.set_pin(conn, t, "主管B", "1234")
    u = A.authenticate(conn, t, "主管B", "1234")
    assert u["name"] == "主管B" and u["role"] == "業務主管"
    assert A.authenticate(conn, t, "主管B", "0000") is None
    assert A.authenticate(conn, tid(conn, "muqi"), "主管B", "1234") is None   # 他公司登入不到
    kinds = [e["kind"] for e in conn.execute("SELECT kind FROM events WHERE tenant_id=?", (t,))]
    assert "登入成功" in kinds and "登入失敗" in kinds
