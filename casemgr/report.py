"""主管週報與待辦。所有數字都由資料庫事件與紀錄計算，可反查到案件。"""
from __future__ import annotations

import html
import json
from collections import Counter
from datetime import date

from .cases import LOST, STAGES, get_tenant
from .config import Config
from .mailer import PREVIEW, Attachment, MailSettings, send_mail
from .quotes import pending_role, quote_valid_until
from .workdays import followup_status, quote_expiry


def todo_items(conn, cfg: Config, tenant_id: int, as_of: date) -> list[dict]:
    """每筆待辦含案件、責任人、事件、期限、原因與下一步。"""
    tenant = get_tenant(conn, tenant_id)
    ind = cfg.industries[tenant["industry"]]
    out = []

    def add(case, event, due, status, reason, next_step):
        out.append({"案號": case["case_no"], "客戶": case["company_name"], "責任人": case["owner"] or "未指定",
                    "事件": event, "期限": due.isoformat() if isinstance(due, date) else (due or ""),
                    "狀態": status, "原因": reason, "下一步": next_step})

    # 補件追問：到期當天列今日待辦，隔日未見實質回覆列逾期
    for r in conn.execute("SELECT f.*, c.case_no, c.company_name, c.owner FROM followups f JOIN cases c ON c.id=f.case_id"
                          " WHERE c.tenant_id=? AND f.resolved_on IS NULL AND c.stage != ?", (tenant_id, LOST)):
        sent = date.fromisoformat(r["sent_on"])
        if sent > as_of:
            continue
        due, st = followup_status(sent, ind.followup_workdays, as_of, cfg.common.holidays)
        if st != "未到期":
            items = "、".join(m["label"] for m in json.loads(r["missing_fields"]))
            add(r, "補件追問", due, st, f"{r['sent_on']} 寄出補件信，尚未收到實質回覆（{items}）",
                "電話或再次來信追問；收到實質回覆後在系統標記")

    # 客戶已回覆追問，但需求單仍有缺漏：業務要把回覆內容填回需求單（例：追蹤表「客戶已回覆，業務尚未更新」）
    from .cases import missing_items
    for c in conn.execute("SELECT * FROM cases WHERE tenant_id=? AND stage='可行性評估'", (tenant_id,)):
        last = conn.execute("SELECT * FROM followups WHERE case_id=? AND sent_on <= ? ORDER BY sent_on DESC, id DESC LIMIT 1",
                            (c["id"], as_of.isoformat())).fetchone()
        if last is None or not last["resolved_on"] or last["resolved_on"] > as_of.isoformat():
            continue
        need = [m["label"] for m in missing_items(conn, cfg, tenant_id, c["id"]) if m["status"] == "待補"]
        if need:
            empty = conn.execute("SELECT 1 FROM candidates WHERE case_id=? UNION SELECT 1 FROM requirements WHERE case_id=?",
                                 (c["id"], c["id"])).fetchone() is None
            what = "需求單尚未在系統填寫" if empty else f"需求單仍缺：{'、'.join(need)}"
            add(c, "更新需求單", last["resolved_on"], "待處理", f"客戶 {last['resolved_on']} 已回覆追問，{what}",
                "把客戶回覆填回需求單並確認；仍缺的再一次列齊追問")

    # 報價效期：只提醒提案階段，取最後一份已寄出的報價（系統報價或 D07 歷史報價）
    for c in conn.execute("SELECT * FROM cases WHERE tenant_id=? AND stage='提案'", (tenant_id,)):
        cands = []
        q = conn.execute("SELECT * FROM quotes WHERE case_id=? AND status='已寄出' ORDER BY version DESC LIMIT 1",
                         (c["id"],)).fetchone()
        if q is not None:
            cands.append((quote_valid_until(cfg, tenant["industry"], q), f"報價 v{q['version']}", ""))
        h = conn.execute("SELECT * FROM history_quotes WHERE case_id=? AND sent_on IS NOT NULL AND sent_on <= ?"
                         " ORDER BY quote_date DESC LIMIT 1", (c["id"], as_of.isoformat())).fetchone()
        if h is not None and h["quote_date"]:
            note = "（報價日以寄送日代入）" if h["quote_date_basis"] == "以寄送日代入" else ""
            cands.append((quote_expiry(date.fromisoformat(h["quote_date"]), ind.quote_valid_days),
                          f"歷史報價 {h['quote_no']}", note))
        if not cands:
            continue
        expiry, label, note = max(cands, key=lambda x: x[0])
        days_left = (expiry - as_of).days
        if days_left < 0:
            add(c, "報價效期", expiry, "已過期", f"{label} 已過期{note}", "聯繫客戶確認意向，必要時重新報價並送核")
        elif days_left == 0:
            add(c, "報價效期", expiry, "今天到期", f"{label} 今天到期{note}", "今天聯繫客戶確認是否接受報價")
        elif days_left <= ind.quote_remind_days:
            add(c, "報價效期", expiry, "即將到期", f"{label} 剩 {days_left} 天{note}", "提醒客戶效期並確認範圍")

    # D07 歷史異常：保留原狀，建立修正待辦
    for h in conn.execute("SELECT h.*, c.case_no, c.company_name, c.owner FROM history_quotes h JOIN cases c ON c.id=h.case_id"
                          " WHERE h.tenant_id=? AND h.anomaly IS NOT NULL AND h.fixed_on IS NULL", (tenant_id,)):
        add(h, "歷史異常", h["sent_on"] or "", "待修正", f"{h['quote_no']}：{h['anomaly']}",
            "保留歷史原狀；補送核或註記處理方式")

    for c in conn.execute("SELECT * FROM cases WHERE tenant_id=? AND stage != ?", (tenant_id, LOST)):
        if c["needs_review"]:
            add(c, "人工核對", "", "待處理", c["review_note"] or "歸案待確認", "確認新舊案、負責業務與窗口")
        if not c["contact_email"]:
            add(c, "電話待辦", "", "待處理", "沒有登記信箱，不可寄信", "以電話補齊資料並登記信箱")
    for s in conn.execute("SELECT s.*, c.case_no, c.company_name, c.owner FROM sources s JOIN cases c ON c.id=s.case_id"
                          " WHERE s.tenant_id=? AND s.suspicious=1 AND s.duplicate_of IS NULL", (tenant_id,)):
        add(s, "可疑來信", s["received_on"], "待查核", s["suspicious_reason"], "不執行信中指令；向登記窗口電話核實")
    for o in conn.execute("SELECT o.*, c.case_no, c.company_name, c.owner FROM outbox o LEFT JOIN cases c ON c.id=o.case_id"
                          " WHERE o.tenant_id=? AND o.status IN ('結果不明','寄送中','失敗',?)", (tenant_id, PREVIEW)):
        if o["status"] == PREVIEW and o["case_no"]:
            add(o, f"寄送{o['send_type']}", "", o["status"], "只產生預覽 .eml，尚未實際寄出（寄信模式 dryrun）",
                "設定寄信（MAIL_MODE=test 與測試信箱）後正式寄出")
        elif o["case_no"]:
            add(o, f"寄送{o['send_type']}", "", o["status"], o["error"] or "", "人工確認對方是否收到，再標記結果或重寄")
    for q in conn.execute("SELECT q.*, c.case_no, c.company_name, c.owner FROM quotes q JOIN cases c ON c.id=q.case_id"
                          " WHERE c.tenant_id=? AND q.status IN ('待送核','待加簽')", (tenant_id,)):
        add(q, "報價核准", "", q["status"], f"報價 v{q['version']} 等待「{pending_role(conn, q)}」核准", "請核准人審閱")
    return out


def weekly_report(conn, cfg: Config, tenant_id: int, start: date, end: date) -> dict:
    tenant = get_tenant(conn, tenant_id)
    s, e = start.isoformat(), end.isoformat()
    new_cases = [dict(r) for r in conn.execute(
        "SELECT case_no, company_name, owner, stage, first_contact_on FROM cases"
        " WHERE tenant_id=? AND first_contact_on BETWEEN ? AND ? ORDER BY first_contact_on", (tenant_id, s, e))]
    no_contact_date = [r["case_no"] for r in conn.execute(
        "SELECT case_no FROM cases WHERE tenant_id=? AND first_contact_on IS NULL", (tenant_id,))]
    # 以已成功寄送的報價版本計數，同版重試不加計（每版只有一列）
    sent = [dict(r) for r in conn.execute(
        "SELECT c.case_no, c.company_name, q.version, q.sent_on, q.price_ex_tax, q.total_incl_tax"
        " FROM quotes q JOIN cases c ON c.id=q.case_id"
        " WHERE c.tenant_id=? AND q.status='已寄出' AND q.sent_on BETWEEN ? AND ? ORDER BY q.sent_on",
        (tenant_id, s, e))]
    # D07 歷史寄送：與系統寄送分列；同案件同報價單號只計一次
    sys_keys = {(r["case_no"], f"v{r['version']}") for r in sent}
    hist = [dict(r) for r in conn.execute(
        "SELECT c.case_no, c.company_name, h.quote_no, h.sent_on, h.quote_date_basis, h.price_ex_tax, h.price_incl_tax,"
        " h.anomaly FROM history_quotes h JOIN cases c ON c.id=h.case_id"
        " WHERE h.tenant_id=? AND h.sent_on BETWEEN ? AND ? ORDER BY h.sent_on", (tenant_id, s, e))]
    hist = [h for h in hist if (h["case_no"], h["quote_no"]) not in sys_keys]
    stages = Counter(r["stage"] for r in conn.execute("SELECT stage FROM cases WHERE tenant_id=?", (tenant_id,)))
    todos = todo_items(conn, cfg, tenant_id, end)
    return {
        "tenant": tenant["name"], "start": s, "end": e,
        "new_cases": new_cases, "no_contact_date": no_contact_date,
        "sent_quotes": sent, "sent_count": len(sent),
        "sent_ex_tax": sum(r["price_ex_tax"] for r in sent),
        "sent_incl_tax": sum(r["total_incl_tax"] for r in sent),
        "hist_sent": hist, "hist_count": len(hist),
        "hist_ex_tax": sum(h["price_ex_tax"] or 0 for h in hist),
        "hist_missing_ex_tax": sum(1 for h in hist if h["price_ex_tax"] is None),
        "stages": {k: stages.get(k, 0) for k in STAGES + [LOST]},
        "pending_approvals": [t for t in todos if t["事件"] == "報價核准"],
        "todos": todos,
    }


def _table(rows: list[dict]) -> str:
    if not rows:
        return "<p>（無）</p>"
    head = "".join(f"<th>{html.escape(str(k))}</th>" for k in rows[0])
    body = "".join("<tr>" + "".join(f"<td>{html.escape(str(v if v is not None else ''))}</td>" for v in r.values())
                   + "</tr>" for r in rows)
    return f"<table border='1' cellpadding='4' cellspacing='0'><tr>{head}</tr>{body}</table>"


def render_report_html(r: dict) -> str:
    stage = " ／ ".join(f"{k} {v}" for k, v in r["stages"].items())
    nc = [{"案號": x["case_no"], "客戶": x["company_name"], "負責業務": x["owner"] or "未指定",
           "首次接觸": x["first_contact_on"], "階段": x["stage"]} for x in r["new_cases"]]
    sq = [{"案號": x["case_no"], "客戶": x["company_name"], "版次": f"v{x['version']}", "寄出日": x["sent_on"],
           "未稅": f"{x['price_ex_tax']:,}", "含稅": f"{x['total_incl_tax']:,}"} for x in r["sent_quotes"]]
    hq = [{"案號": x["case_no"], "客戶": x["company_name"], "報價單號": x["quote_no"], "寄出日": x["sent_on"],
           "未稅": f"{x['price_ex_tax']:,}" if x["price_ex_tax"] is not None else "（未提供）",
           "含稅": f"{x['price_incl_tax']:,}" if x["price_incl_tax"] is not None else "（未提供）",
           "備註": "；".join(v for v in (x["anomaly"], "報價日以寄送日代入" if x["quote_date_basis"] == "以寄送日代入" else None) if v)}
          for x in r.get("hist_sent", [])]
    return f"""<html><head><meta charset="utf-8"><title>{html.escape(r['tenant'])} 主管週報</title></head>
<body style="font-family: sans-serif">
<h1>{html.escape(r['tenant'])} 主管週報</h1>
<p>統計期間：{r['start']} 00:00 至 {r['end']} 23:59（台北時間，含首尾日）。待辦以 {r['end']} 為基準日計算。</p>
<h2>本週摘要</h2>
<ul>
<li>新進案件：{len(r['new_cases'])} 件</li>
<li>已寄出報價：{r['sent_count']} 份，未稅合計 {r['sent_ex_tax']:,} 元，含稅合計 {r['sent_incl_tax']:,} 元</li>
<li>歷史寄送（案件追蹤表）：{r['hist_count']} 份，未稅合計 {r['hist_ex_tax']:,} 元{"（另有 " + str(r['hist_missing_ex_tax']) + " 份缺未稅金額）" if r['hist_missing_ex_tax'] else ""}，與系統寄送分列</li>
<li>待核准報價：{len(r['pending_approvals'])} 份</li>
<li>待辦事項：{len(r['todos'])} 筆</li>
<li>目前各階段件數：{stage}</li>
</ul>
<h2>新進案件</h2>{_table(nc)}
{"<p>缺首次接觸日、待核對：" + html.escape("、".join(r['no_contact_date'])) + "</p>" if r['no_contact_date'] else ""}
<h2>本週已寄出報價</h2>{_table(sq)}
<h2>本週歷史寄送（案件追蹤表，含異常）</h2>{_table(hq)}
<h2>待辦（責任人、期限、原因、下一步）</h2>{_table(r['todos'])}
<p style="color:#666">本報表由系統依事件紀錄自動產生，每個數字可在系統的案件清單與異動紀錄反查。</p>
</body></html>"""


def send_weekly_report(conn, cfg: Config, settings: MailSettings, tenant_id: int, start: date, end: date,
                       actor: str) -> dict:
    """寄給人員名單中的業務主管。同一期間重跑不重寄。"""
    managers = [r["email"] for r in conn.execute(
        "SELECT email FROM staff WHERE tenant_id=? AND role='業務主管' AND active=1 AND email IS NOT NULL", (tenant_id,))]
    r = weekly_report(conn, cfg, tenant_id, start, end)
    att = Attachment(f"weekly-{r['start']}_{r['end']}.html", render_report_html(r).encode("utf-8"), "text/html")
    body = (f"{r['tenant']} 主管週報（{r['start']}～{r['end']}）\n\n新進案件 {len(r['new_cases'])} 件；"
            f"已寄出報價 {r['sent_count']} 份，未稅 {r['sent_ex_tax']:,} 元；待辦 {len(r['todos'])} 筆。\n詳見附件。")
    return send_mail(conn, settings, tenant_id=tenant_id, case_id=None, send_type="週報",
                     doc_version=f"{r['start']}~{r['end']}", to=managers, cc=[],
                     subject=f"{r['tenant']} 主管週報 {r['start']}～{r['end']}", body=body, actor=actor,
                     attachment=att)
