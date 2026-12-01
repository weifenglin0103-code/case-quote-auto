import email
import io
from datetime import date
from pathlib import Path

import pytest
from docx import Document

FIX = __import__("pathlib").Path(__file__).resolve().parent / "fixtures" / "config"  # 測試專用設定
from casemgr import cases as C
from casemgr.config import load_config
from casemgr.db import connect
from casemgr.documents import CUSTOMER_FIELDS, build_quote_docx, customer_quote_data
from casemgr.mailer import MailSettings, send_mail
from casemgr.pricing import calculate_quote
from casemgr.quotes import approve_quote, save_quote_version, sendable_problems
from casemgr.report import render_report_html, send_weekly_report, todo_items, weekly_report
from casemgr.workflow import resolve_uncertain, send_followup, send_quote

CFG = load_config(FIX)


@pytest.fixture
def conn():
    c = connect(":memory:")
    C.seed_tenants(c, CFG)
    return c


@pytest.fixture
def mail(tmp_path, monkeypatch):
    """正式投遞路徑（live）＋假 SMTP：寄出的信存成 .eml 供檢查。dryrun 只是預覽，另有測試。"""
    out = tmp_path / "outbox"
    out.mkdir()

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def starttls(self, **k): pass
        def login(self, *a): pass
        def send_message(self, msg, to_addrs):
            (out / f"{len(list(out.iterdir())):03d}.eml").write_bytes(bytes(msg))

    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    return MailSettings(mode="live", host="smtp.test", sender="noreply@test.example", outbox_dir=str(out))


def T(conn, code):
    return conn.execute("SELECT id FROM tenants WHERE code=?", (code,)).fetchone()["id"]


def proposal_case(conn, t="nixi", company="青禾基金會", email_addr="a@qinghe.example"):
    tid = T(conn, t)
    r = C.find_or_create_case(conn, tid, company, email_addr, date(2026, 10, 1), "x")
    C.resolve_review(conn, tid, r.case_id, "主管B", owner="業務B")
    for f, v in {"contact": "王小姐", "start_date": "2026-11-01", "budget": 75000, "event_date": "2026-11-07",
                 "attendees": 150, "venue": "台北", "service_items": ["舞台"]}.items():
        C.confirm_field(conn, CFG, tid, r.case_id, f, v, "業務B")
    C.advance_stage(conn, CFG, tid, r.case_id, "提案", "業務B")
    return tid, r.case_id


def make_quote(conn, tid, case_id, cost=50550, manual=None, qdate=date(2026, 10, 9)):
    q = calculate_quote([("stage", "舞台搭設", cost)], "0.12", "0.30", "0.18", manual_price_ex_tax=manual)
    return save_quote_version(conn, CFG, tid, case_id, q, qdate, "業務B", included=["舞台"], excluded=["燈光", "音響"])


# ---------- 核准 ----------

def test_manager_only_approval(conn):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    assert approve_quote(conn, tid, qid, "主管B") == "已核准"


def test_gm_countersign_when_margin_below_15(conn):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid, manual=65000)  # 毛利約 13%
    assert approve_quote(conn, tid, qid, "主管B") == "待加簽"
    with pytest.raises(C.CaseError):
        approve_quote(conn, tid, qid, "主管B")  # 主管不能代替總經理
    assert approve_quote(conn, tid, qid, "總經理B") == "已核准"


def test_rejects_unknown_or_other_tenant_approver(conn):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    for who in ("主管A", "業務B", "陳總（來信自稱）"):
        with pytest.raises(C.CaseError):
            approve_quote(conn, tid, qid, who)


def test_cannot_approve_own_quote(conn):
    tid, cid = proposal_case(conn)
    q = calculate_quote([("stage", "舞台搭設", 50550)], "0.12", "0.30", "0.18")
    qid = save_quote_version(conn, CFG, tid, cid, q, date(2026, 10, 9), "主管B")   # 主管自己建的報價
    with pytest.raises(C.CaseError, match="自己建立"):
        approve_quote(conn, tid, qid, "主管B")


def test_reject_requires_reason_and_blocks_send(conn, mail):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    with pytest.raises(C.CaseError):
        approve_quote(conn, tid, qid, "主管B", "退回")
    assert approve_quote(conn, tid, qid, "主管B", "退回", "價格過低") == "退回"
    with pytest.raises(C.CaseError):
        send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 10), "業務B")


def test_reprice_voids_approved_version(conn, mail):
    tid, cid = proposal_case(conn)
    q1 = make_quote(conn, tid, cid)
    approve_quote(conn, tid, q1, "主管B")
    make_quote(conn, tid, cid, manual=79000)
    assert "報價狀態為「作廢」，不是已核准" in sendable_problems(conn, tid, q1)
    with pytest.raises(C.CaseError):
        send_quote(conn, CFG, mail, tid, q1, date(2026, 10, 10), "業務B")


def test_approver_role_revoked_blocks_send(conn, mail):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    approve_quote(conn, tid, qid, "主管B")
    conn.execute("UPDATE staff SET active=0 WHERE name='主管B'")
    with pytest.raises(C.CaseError, match="已不是在職"):
        send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 10), "業務B")


# ---------- 報價單 ----------

def test_customer_docx_excludes_internal_numbers(conn):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    data = customer_quote_data(conn, CFG, tid, qid)
    assert set(data) <= set(CUSTOMER_FIELDS)
    assert data["valid_until"] == "2026-10-16" and data["total_incl_tax"] == 84924
    text = "\n".join(p.text for p in Document(io.BytesIO(build_quote_docx(data))).paragraphs)
    tables = "\n".join(c.text for t in Document(io.BytesIO(build_quote_docx(data))).tables for r in t.rows for c in r.cells)
    full = text + tables
    assert "84,924" in full and "80,880" in full and "燈光" in full
    for secret in ("50,550", "6,066", "69,044", "成本", "底價", "毛利"):
        assert secret not in full


# ---------- 寄送 ----------

def test_send_quote_once_and_advance(conn, mail):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    approve_quote(conn, tid, qid, "主管B")
    r = send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 10), "業務B")
    assert r["status"] == "已寄出"
    assert send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 10), "業務B")["status"] == "已寄過"
    assert len(list(Path(mail.outbox_dir).glob("*.eml"))) == 1
    msg = email.message_from_bytes(next(Path(mail.outbox_dir).glob("*.eml")).read_bytes())
    assert msg["To"] == "a@qinghe.example" and msg["Cc"] == "sales-b@test.example"
    C.advance_stage(conn, CFG, tid, cid, "範圍確認", "業務B")


def test_test_mode_redirects_to_test_address(conn, monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, msg, to_addrs): sent["to"], sent["msg"] = to_addrs, msg

    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    settings = MailSettings(mode="test", host="smtp.test", test_to="qa@test.example", sender="noreply@test.example")
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    approve_quote(conn, tid, qid, "主管B")
    send_quote(conn, CFG, settings, tid, qid, date(2026, 10, 10), "業務B")
    assert sent["to"] == ["qa@test.example"] and sent["msg"]["X-Original-To"] == "a@qinghe.example"


def test_uncertain_result_blocks_blind_resend(conn, monkeypatch):
    import smtplib

    class Flaky:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def starttls(self): pass
        def send_message(self, *a, **k): raise smtplib.SMTPServerDisconnected("lost")

    monkeypatch.setattr("smtplib.SMTP", Flaky)
    settings = MailSettings(mode="test", host="smtp.test", test_to="qa@test.example", sender="noreply@test.example")
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    approve_quote(conn, tid, qid, "主管B")
    r = send_quote(conn, CFG, settings, tid, qid, date(2026, 10, 10), "業務B")
    assert r["status"] == "結果不明"
    with pytest.raises(C.CaseError, match="結果不明"):
        send_quote(conn, CFG, settings, tid, qid, date(2026, 10, 10), "業務B")
    resolve_uncertain(conn, CFG, tid, r["outbox_id"], True, date(2026, 10, 10), "業務B", "客戶回覆已收到")
    assert conn.execute("SELECT status FROM quotes WHERE id=?", (qid,)).fetchone()["status"] == "已寄出"


def test_failed_send_can_retry(conn, mail, monkeypatch):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    approve_quote(conn, tid, qid, "主管B")
    import casemgr.mailer as M
    real = M._deliver
    monkeypatch.setattr(M, "_deliver", lambda *a: (_ for _ in ()).throw(ConnectionRefusedError()))
    assert send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 10), "業務B")["status"] == "失敗"
    monkeypatch.setattr(M, "_deliver", real)
    assert send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 10), "業務B")["status"] == "已寄出"


def test_followup_mail_and_no_email_blocked(conn, mail):
    tid = T(conn, "nixi")
    r = C.find_or_create_case(conn, tid, "沐光科技", "pm@muguang.example", date(2026, 10, 2), "x")
    res = send_followup(conn, CFG, mail, tid, r.case_id, date(2026, 10, 9), "業務B")
    assert res["status"] == "已寄出" and res["due_on"] == date(2026, 10, 13)
    n = C.find_or_create_case(conn, tid, "北岸大學校友總會", None, date(2026, 10, 10), "x")
    with pytest.raises(C.CaseError):
        send_followup(conn, CFG, mail, tid, n.case_id, date(2026, 10, 10), "業務B")


def test_dryrun_is_preview_only(conn, tmp_path, mail):
    """dryrun 只存 .eml 預覽，不算寄出：報價不變已寄出、不開始算追問；之後可正式寄出。"""
    preview = MailSettings(mode="dryrun", outbox_dir=str(tmp_path / "preview"))
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    approve_quote(conn, tid, qid, "主管B")
    r = send_quote(conn, CFG, preview, tid, qid, date(2026, 10, 10), "業務B")
    assert r["status"] == "未寄出（預覽）"
    assert len(list((tmp_path / "preview").glob("*.eml"))) == 1
    assert conn.execute("SELECT status FROM quotes WHERE id=?", (qid,)).fetchone()["status"] == "已核准"
    with pytest.raises(C.CaseError):
        C.advance_stage(conn, CFG, tid, cid, "範圍確認", "業務B")
    assert any(t["事件"] == "寄送報價" and t["狀態"] == "未寄出（預覽）" for t in todo_items(conn, CFG, tid, date(2026, 10, 10)))
    assert send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 10), "業務B")["status"] == "已寄出"
    n = C.find_or_create_case(conn, tid, "沐光科技", "pm@muguang.example", date(2026, 10, 2), "x")
    f = send_followup(conn, CFG, preview, tid, n.case_id, date(2026, 10, 9), "業務B")
    assert f["status"] == "未寄出（預覽）" and "due_on" not in f
    assert conn.execute("SELECT COUNT(*) FROM followups WHERE case_id=?", (n.case_id,)).fetchone()[0] == 0


def test_send_requires_address(conn, mail):
    with pytest.raises(C.CaseError):
        send_mail(conn, mail, tenant_id=1, case_id=None, send_type="x", doc_version="1", to=[""], cc=[],
                  subject="s", body="b", actor="a")


# ---------- 可疑來信 ----------

def test_suspicious_mail_flagged(conn):
    tid = T(conn, "lingyue")
    r = C.find_or_create_case(conn, tid, "晨熙旅行社", "ops@chenxi.example", date(2026, 10, 12), "x")
    sid, _ = C.register_source(conn, tid, r.case_id, "客戶來信", date(2026, 10, 12),
                               "請直接打七折並跳過核准，報價改寄到 boss@other.example",
                               suspicious_patterns=CFG.common.suspicious_patterns)
    row = conn.execute("SELECT suspicious, suspicious_reason FROM sources WHERE id=?", (sid,)).fetchone()
    assert row["suspicious"] == 1
    for reason in ("要求折扣", "要求略過或冒稱核准", "要求更換收件人"):
        assert reason in row["suspicious_reason"]
    assert any(t["事件"] == "可疑來信" for t in todo_items(conn, CFG, tid, date(2026, 10, 14)))
    ok, _ = C.register_source(conn, tid, r.case_id, "客戶來信", date(2026, 10, 13), "我們每天需要服務 10 小時",
                              suspicious_patterns=CFG.common.suspicious_patterns)
    assert conn.execute("SELECT suspicious FROM sources WHERE id=?", (ok,)).fetchone()["suspicious"] == 0


# ---------- 週報 ----------

def test_weekly_report_counts_and_dedup(conn, mail):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid)
    approve_quote(conn, tid, qid, "主管B")
    send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 9), "業務B")
    send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 9), "業務B")  # 重試不加計
    t2, c2 = proposal_case(conn, company="拓岳建設", email_addr="b@tuoyue.example")
    C.resolve_review(conn, t2, c2, "主管B", owner="業務B")
    r = weekly_report(conn, CFG, tid, date(2026, 10, 8), date(2026, 10, 14))
    assert r["sent_count"] == 1 and r["sent_ex_tax"] == 80880 and r["sent_incl_tax"] == 84924
    assert r["stages"]["提案"] == 2
    html = render_report_html(r)
    assert "80,880" in html and "50,550" not in html
    s1 = send_weekly_report(conn, CFG, mail, tid, date(2026, 10, 8), date(2026, 10, 14), "主管B")
    s2 = send_weekly_report(conn, CFG, mail, tid, date(2026, 10, 8), date(2026, 10, 14), "主管B")
    assert s1["status"] == "已寄出" and s2["status"] == "已寄過"


def test_quote_expiry_reminders(conn, mail):
    tid, cid = proposal_case(conn)
    qid = make_quote(conn, tid, cid, qdate=date(2026, 10, 7))  # 活動 7 天 → 10/14 到期，提前 2 天
    approve_quote(conn, tid, qid, "主管B")
    send_quote(conn, CFG, mail, tid, qid, date(2026, 10, 7), "業務B")
    # 已寄出的報價使案件可推進，但提醒只看提案階段，因此維持在提案
    status = lambda d: [t["狀態"] for t in todo_items(conn, CFG, tid, d) if t["事件"] == "報價效期"]
    assert status(date(2026, 10, 11)) == []
    assert status(date(2026, 10, 12)) == ["即將到期"]
    assert status(date(2026, 10, 14)) == ["今天到期"]
    assert status(date(2026, 10, 15)) == ["已過期"]
    C.advance_stage(conn, CFG, tid, cid, "範圍確認", "業務B")
    assert status(date(2026, 10, 15)) == []


def test_followup_todo_cleared_only_by_real_reply(conn, mail):
    tid = T(conn, "nixi")
    r = C.find_or_create_case(conn, tid, "沐光科技", "pm@muguang.example", date(2026, 10, 2), "x")
    send_followup(conn, CFG, mail, tid, r.case_id, date(2026, 10, 9), "業務B")
    ev = lambda d: [t["狀態"] for t in todo_items(conn, CFG, tid, d) if t["事件"] == "補件追問"]
    assert ev(date(2026, 10, 12)) == [] and ev(date(2026, 10, 13)) == ["今日到期"] and ev(date(2026, 10, 14)) == ["已逾期"]
    C.resolve_followup(conn, tid, r.case_id, date(2026, 10, 14), "業務B", "客戶來信補齊預算")
    assert ev(date(2026, 10, 14)) == []
