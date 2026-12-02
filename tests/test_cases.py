from datetime import date

import pytest

FIX = __import__("pathlib").Path(__file__).resolve().parent / "fixtures" / "config"  # 測試專用設定
from casemgr import cases as C
from casemgr.config import load_config
from casemgr.db import connect
from casemgr.pricing import calculate_quote
from casemgr.quotes import save_quote_version

CFG = load_config(FIX)


@pytest.fixture
def conn():
    c = connect(":memory:")
    C.seed_tenants(c, CFG)
    return c


def tid(conn, code):
    return conn.execute("SELECT id FROM tenants WHERE code=?", (code,)).fetchone()["id"]


def test_company_normalization():
    assert C.normalize_company("沐光科技股份有限公司") == C.normalize_company(" 沐光科技 ")
    assert C.normalize_company("ＡＢＣ公司") == "abc"


def test_same_company_same_email_goes_to_same_case(conn):
    t = tid(conn, "nixi")
    a = C.find_or_create_case(conn, t, "沐光科技股份有限公司", "pm@muguang.example", date(2026, 10, 2), "業務B")
    b = C.find_or_create_case(conn, t, "沐光科技", "PM@muguang.example", date(2026, 10, 6), "業務B")
    assert a.created and not b.created and a.case_id == b.case_id


def test_same_company_other_email_needs_review(conn):
    t = tid(conn, "nixi")
    C.find_or_create_case(conn, t, "沐光科技", "pm@muguang.example", date(2026, 10, 2), "業務B")
    r = C.find_or_create_case(conn, t, "沐光科技", "boss@muguang.example", date(2026, 10, 6), "業務B")
    assert r.created and r.needs_review


def test_no_email_gets_temp_id_and_phone_todo(conn):
    t = tid(conn, "nixi")
    r = C.find_or_create_case(conn, t, "北岸大學校友總會", None, date(2026, 10, 10), "業務B")
    case = C.get_case(conn, t, r.case_id)
    assert case["case_no"].startswith("TMP-") and r.needs_review
    letter = C.render_followup_letter(conn, CFG, t, r.case_id)
    assert letter["phone_todo"] and not letter["can_send"]


def test_alias(conn):
    t = tid(conn, "muqi")
    C.add_alias(conn, t, "白日", "白日咖啡", "業務C")
    a = C.find_or_create_case(conn, t, "白日咖啡", "hi@baijitsu.example", date(2026, 10, 1), "業務C")
    b = C.find_or_create_case(conn, t, "白日", "hi@baijitsu.example", date(2026, 10, 3), "業務C")
    assert a.case_id == b.case_id


def test_tenant_isolation(conn):
    a = C.find_or_create_case(conn, tid(conn, "nixi"), "沐光科技", "pm@muguang.example", date(2026, 10, 2), "x")
    with pytest.raises(C.CaseError):
        C.get_case(conn, tid(conn, "muqi"), a.case_id)


def test_forwarded_duplicate_counted_once(conn):
    t = tid(conn, "nixi")
    r = C.find_or_create_case(conn, t, "青禾基金會", "a@qinghe.example", date(2026, 10, 1), "x")
    s1, d1 = C.register_source(conn, t, r.case_id, "客戶來信", date(2026, 10, 1), "活動約 150 人",
                               sender="a@qinghe.example", sent_at="2026-10-01T10:00")
    s2, d2 = C.register_source(conn, t, r.case_id, "客戶來信", date(2026, 10, 2), "  活動約 150 人 ",
                               sender="a@qinghe.example", sent_at="2026-10-01T10:00")
    assert not d1 and d2
    with pytest.raises(C.CaseError):
        C.add_candidate(conn, t, r.case_id, s2, "attendees", 150, date(2026, 10, 1))


def test_source_priority_and_conflict(conn):
    t = tid(conn, "nixi")
    r = C.find_or_create_case(conn, t, "沐光科技", "pm@muguang.example", date(2026, 10, 2), "x")
    note, _ = C.register_source(conn, t, r.case_id, "業務筆記", date(2026, 10, 8), "約350人", ref="M24")
    mail, _ = C.register_source(conn, t, r.case_id, "客戶來信", date(2026, 10, 6), "改為420人", ref="M26")
    C.add_candidate(conn, t, r.case_id, note, "attendees", 350, date(2026, 10, 8), "約 350 人", approximate=True)
    C.add_candidate(conn, t, r.case_id, mail, "attendees", 420, date(2026, 10, 6), "改為 420 人")
    v = {x.field.code: x for x in C.field_views(conn, CFG, t, r.case_id)}["attendees"]
    # 客戶來信優先於業務筆記，即使筆記日期較新；兩值都保留並標衝突
    assert v.status == "衝突" and v.suggested == 420 and len(v.candidates) == 2


def test_missing_items_and_false_zero_count_as_filled(conn):
    t = tid(conn, "lingyue")
    r = C.find_or_create_case(conn, t, "暖丘寵物", "cs@nuanqiu.example", date(2026, 10, 1), "x")
    C.confirm_field(conn, CFG, t, r.case_id, "include_outbound", False, "業務A")
    C.confirm_field(conn, CFG, t, r.case_id, "calls_per_hour", 0, "業務A")
    codes = {m["code"] for m in C.missing_items(conn, CFG, t, r.case_id)}
    assert "include_outbound" not in codes and "calls_per_hour" not in codes
    assert {"contact", "start_date", "budget", "service_hours", "contract_months"} <= codes


def test_confirm_rejects_bad_type(conn):
    t = tid(conn, "muqi")
    r = C.find_or_create_case(conn, t, "拾穗文創", "a@shisui.example", date(2026, 10, 1), "x")
    with pytest.raises(C.CaseError):
        C.confirm_field(conn, CFG, t, r.case_id, "material_grade", "超高", "業務C")


def _fill_event_case(conn, t, case_id):
    for f, v in {"contact": "王小姐", "start_date": "2026-11-01", "budget": 75000, "event_date": "2026-11-07",
                 "attendees": 150, "venue": "台北", "service_items": ["舞台"]}.items():
        C.confirm_field(conn, CFG, t, case_id, f, v, "業務B")


def test_stage_flow(conn):
    t = tid(conn, "nixi")
    r = C.find_or_create_case(conn, t, "青禾基金會", "a@qinghe.example", date(2026, 10, 1), "x")
    with pytest.raises(C.CaseError):
        C.advance_stage(conn, CFG, t, r.case_id, "提案", "業務B")       # 資料未齊
    _fill_event_case(conn, t, r.case_id)
    with pytest.raises(C.CaseError):
        C.advance_stage(conn, CFG, t, r.case_id, "範圍確認", "業務B")   # 不可跳階
    C.advance_stage(conn, CFG, t, r.case_id, "提案", "業務B")
    q = calculate_quote([("all", "成本", 50550)], "0.12", "0.30", "0.18")
    save_quote_version(conn, CFG, t, r.case_id, q, date(2026, 10, 10), "業務B")
    with pytest.raises(C.CaseError):
        C.advance_stage(conn, CFG, t, r.case_id, "範圍確認", "業務B")   # 報價未核准寄出
    with pytest.raises(C.CaseError):
        C.advance_stage(conn, CFG, t, r.case_id, C.LOST, "業務B")       # 未成交需原因
    C.advance_stage(conn, CFG, t, r.case_id, C.LOST, "業務B", "客戶預算凍結")
    kinds = [e["kind"] for e in conn.execute("SELECT kind FROM events WHERE case_id=?", (r.case_id,))]
    assert kinds.count("階段異動") == 2 and "建立報價版本" in kinds


def test_new_quote_version_voids_previous(conn):
    t = tid(conn, "nixi")
    r = C.find_or_create_case(conn, t, "拓岳建設", "a@tuoyue.example", date(2026, 10, 1), "x")
    _fill_event_case(conn, t, r.case_id)
    C.advance_stage(conn, CFG, t, r.case_id, "提案", "業務B")
    q = calculate_quote([("all", "成本", 50550)], "0.12", "0.30", "0.18")
    save_quote_version(conn, CFG, t, r.case_id, q, date(2026, 10, 10), "業務B")
    save_quote_version(conn, CFG, t, r.case_id, q, date(2026, 10, 11), "業務B")
    st = [x["status"] for x in conn.execute("SELECT status FROM quotes WHERE case_id=? ORDER BY version", (r.case_id,))]
    assert st == ["作廢", "待送核"]


def test_followup_due_date(conn):
    t = tid(conn, "nixi")
    r = C.find_or_create_case(conn, t, "青禾基金會", "a@qinghe.example", date(2026, 10, 1), "x")
    assert C.record_followup(conn, CFG, t, r.case_id, date(2026, 10, 9), "業務B") == date(2026, 10, 13)


def test_confirm_suggested_skips_conflicts_and_logs_each_field(conn):
    t = tid(conn, "nixi")
    r = C.find_or_create_case(conn, t, "沐光科技", "pm@muguang.example", date(2026, 10, 2), "x")
    note, _ = C.register_source(conn, t, r.case_id, "業務筆記", date(2026, 10, 8), "約350人", ref="M24")
    mail, _ = C.register_source(conn, t, r.case_id, "客戶來信", date(2026, 10, 6), "改為420人", ref="M26")
    C.add_candidate(conn, t, r.case_id, note, "attendees", 350, date(2026, 10, 8), "約 350 人", approximate=True)
    C.add_candidate(conn, t, r.case_id, mail, "attendees", 420, date(2026, 10, 6), "改為 420 人")
    C.add_candidate(conn, t, r.case_id, mail, "contact", "王小明", date(2026, 10, 6), "我是王小明")
    views = {v.field.code: v for v in C.field_views(conn, CFG, t, r.case_id)}
    picks = {code: views[code].suggested_candidate_id for code in ("attendees", "contact", "venue")}
    done, skipped = C.confirm_suggested(conn, CFG, t, r.case_id, picks, "業務B")
    after = {v.field.code: v for v in C.field_views(conn, CFG, t, r.case_id)}
    assert after["contact"].status == "已確認" and after["contact"].confirmed == "王小明"
    assert after["venue"].status == "缺漏"
    assert after["attendees"].status == "衝突"            # 衝突不會被總表帶過
    assert len(done) == 1
    assert len(skipped) == 2 and any("衝突" in x for x in skipped)
    logged = conn.execute("SELECT COUNT(*) FROM events WHERE case_id=? AND kind='確認需求欄位' AND actor='業務B'",
                          (r.case_id,)).fetchone()[0]
    assert logged == 1                                     # 每欄各一筆紀錄


def test_confirm_suggested_refuses_changed_suggestion(conn):
    t = tid(conn, "nixi")
    r = C.find_or_create_case(conn, t, "沐光科技", "pm@muguang.example", date(2026, 10, 2), "x")
    note, _ = C.register_source(conn, t, r.case_id, "業務筆記", date(2026, 10, 8), "窗口王小明", ref="M24")
    cid = C.add_candidate(conn, t, r.case_id, note, "contact", "王小明", date(2026, 10, 8), "窗口王小明")
    mail, _ = C.register_source(conn, t, r.case_id, "客戶來信", date(2026, 10, 9), "我是王大明", ref="M30")
    C.add_candidate(conn, t, r.case_id, mail, "contact", "王大明", date(2026, 10, 9), "我是王大明")
    done, skipped = C.confirm_suggested(conn, CFG, t, r.case_id, {"contact": cid}, "業務B")
    assert not done and skipped
