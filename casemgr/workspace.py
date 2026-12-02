"""Employee portal and case management workspace."""
import json
import os
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

from casemgr import auth as A
from casemgr import cases as C
from casemgr import login_page
from casemgr.config import CONFIG_DIR, load_config, pending_items
from casemgr.pricing import PricingError, budget_position, calculate_quote, required_approvals
from casemgr.backup import make_backup
from casemgr.costing import case_items, case_scope, confirmed_values, item_descriptions
from casemgr.history import FIELDS as HIST_FIELDS, import_history, load_mapping, mark_anomaly_fixed, read_sheet, save_mapping
from casemgr.extraction import import_candidates
from casemgr.ingest import assign_source, ingest_file, ingest_zip, unassigned_sources
from casemgr.xlsx_config import validate_and_save, validate_and_save_tenants
from casemgr.documents import build_quote_docx, customer_quote_data
from casemgr.mailer import PREVIEW, MailSettings
from casemgr.quotes import (approve_quote, approver_role_for, pending_for, pending_role, save_quote_version,
                            sendable_problems)
from casemgr.report import render_report_html, send_weekly_report, todo_items, weekly_report
from casemgr.runtime import app_config, get_conn, secret
from casemgr.ui import page_heading
from casemgr.workflow import resolve_uncertain, send_followup, send_quote

CFG = app_config()
conn = get_conn()
MAIL = MailSettings.from_env()

# ---------- 登入：身分與所屬公司只認帳號 ----------
_codes = [t["code"] for t in CFG.tenants]
tenants = sorted([dict(r) for r in conn.execute("SELECT * FROM tenants") if r["code"] in _codes],
                 key=lambda r: _codes.index(r["code"]))
ADMIN_HASH = secret("CASEMGR_ADMIN_PASSWORD_HASH")
# 所有功能都要登入：只看得到自己公司的資料，所有操作都記在登入者名下（建立者、確認者、核准者）
me = A.current_user(conn, st.session_state.get("user"))
tenant = next((t for t in tenants if me and t["id"] == me["tenant_id"]), None)
if tenant is None:
    if "user" in st.session_state:   # 登入已失效（停用、離職）：清掉畫面上殘留的資料
        for k in list(st.session_state):
            del st.session_state[k]
    login_page.render(conn, tenants)
    st.stop()
TID = tenant["id"]
ACTOR = me["name"]
n_mine = len(pending_for(conn, TID, me["name"]))
PENDING = pending_items(CFG)

WORKSPACE = {
    "案件與報價": {
        "案件總覽": ("dashboard", "掌握案件進度、待補資料與需要人工核對的案件。"),
        "新增來源": ("add_notes", "登錄新詢價，或將來信、逐字稿與業務筆記歸入既有案件。"),
        "需求確認與補件": ("fact_check", "確認需求依據、處理資料衝突，並向客戶追補缺漏。"),
        "報價試算": ("calculate", "依已確認的需求試算成本、售價與應送核的報價。"),
        "核准與寄送": ("outgoing_mail", "處理待簽核的報價版本、寄送正式報價與核對寄送紀錄。"),
    },
    "追蹤與報表": {
        "待辦與期限": ("event_upcoming", "檢查需補件、待核准、即將到期及逾期的工作。"),
        "主管週報": ("bar_chart", "檢視指定期間的案件與報價摘要，並下載或寄給主管。"),
    },
    "資料與設定": {
        "素材匯入": ("upload_file", "批次匯入來信與訪談素材，並處理待確認的來源。"),
        "歷史匯入": ("history", "匯入既有案件追蹤表，保留歷史報價及寄送資料。"),
        "設定管理": ("settings", "查閱產業規則、待提供事項與系統設定。"),
        "異動紀錄": ("receipt_long", "查閱目前公司的操作紀錄。"),
    },
}


def open_page(name):
    st.session_state["workspace_page"] = name


page = st.session_state.get("workspace_page", "案件總覽")
with st.sidebar:
    st.title("千早數位")
    st.caption("案件與報價管理")
    with st.container(border=True):
        st.markdown(f"**{tenant['name']}**")
        st.caption(f"{me['name']} · {me['role']}")
    for section, pages in WORKSPACE.items():
        st.caption(section)
        for name, (icon, _) in pages.items():
            label = f"{name} · {n_mine}" if name == "核准與寄送" and n_mine else name
            st.button(label, key=f"nav_{name}", icon=f":material/{icon}:", width="stretch",
                      type="primary" if page == name else "tertiary", on_click=open_page, args=(name,),
                      help=f"{n_mine} 份報價等候你簽核" if label != name else None)
    with st.expander("工作環境"):
        today = st.date_input("工作基準日", value=CFG.common.base_date or date.today(),
                              help="可切換日期以回看當日的期限與週報。")
        mail_label = {"dryrun": "僅預覽（保存成 .eml）", "test": f"測試（改寄 {MAIL.test_to}）",
                      "live": "正式寄送"}.get(MAIL.mode, MAIL.mode)
        st.caption(f"寄信模式 · {mail_label}")
    if st.button("登出", icon=":material/logout:", type="tertiary"):
        C.log_event(conn, TID, None, "登出", me["name"])
        conn.commit()
        for key in list(st.session_state):
            del st.session_state[key]
        st.rerun()

section = next(group for group, pages in WORKSPACE.items() if page in pages)
page_heading(page, WORKSPACE[section][page][1], section)


def case_picker(key):
    rows = [dict(r) for r in conn.execute("SELECT * FROM cases WHERE tenant_id=? ORDER BY id DESC", (TID,))]
    if not rows:
        st.info("此公司尚無案件，請先到「新增來源」建立。")
        st.button("登錄一筆新詢價", on_click=open_page, args=("新增來源",), type="primary")
        st.stop()
    ids = [r["id"] for r in rows]
    last = st.session_state.get("picked_case_id")
    case = st.selectbox("案件", rows, key=key, index=ids.index(last) if last in ids else 0,
                        format_func=lambda r: f"{r['case_no']}　{r['company_name']}　[{r['stage']}]")
    st.session_state["picked_case_id"] = case["id"]   # 換頁時保留同一個案件
    return case


# ---------- 案件總覽 ----------
if page == "案件總覽":
    rows = conn.execute("SELECT * FROM cases WHERE tenant_id=? ORDER BY id DESC", (TID,)).fetchall()
    data = []
    for r in rows:
        miss = C.missing_items(conn, CFG, TID, r["id"])
        status, _ = C.lead_status(conn, CFG, TID, r["id"])
        data.append({"案號": r["case_no"], "客戶": r["company_name"], "登記信箱": r["contact_email"] or "（無）",
                     "負責業務": r["owner"] or "", "階段": r["stage"], "資料完整度": status,
                     "待補": sum(m["status"] == "待補" for m in miss),
                     "待確認": sum(m["status"] == "待確認" for m in miss),
                     "人工核對": r["review_note"] or ("" if not r["needs_review"] else "待核對")})
    review = [r for r in rows if r["needs_review"]]
    for column, (label, value) in zip(st.columns(4), [
        ("案件總數", len(rows)),
        ("待補資料", sum(row["待補"] > 0 for row in data)),
        ("待人工核對", len(review)),
        ("待我簽核", n_mine),
    ]):
        column.metric(label, value, border=True)
    header, action = st.columns([3, 1], vertical_alignment="center")
    header.subheader("案件清單")
    action.button("登錄新詢價", icon=":material/add:", type="primary", width="stretch",
                  on_click=open_page, args=("新增來源",))
    if data:
        search, stage_picker = st.columns([2, 1])
        query = search.text_input("搜尋案件", placeholder="客戶名稱、案號、業務或信箱").strip().casefold()
        stage = stage_picker.selectbox("案件階段", sorted({row["階段"] for row in data}),
                                      index=None, placeholder="全部階段")
        visible = [
            row for row in data
            if (stage is None or row["階段"] == stage)
            and any(query in str(row[field]).casefold() for field in ("案號", "客戶", "負責業務", "登記信箱"))
        ]
        if visible:
            st.dataframe(pd.DataFrame(visible), width="stretch", hide_index=True)
        else:
            st.info("沒有符合條件的案件。")
    else:
        st.info("目前還沒有案件。登錄第一筆詢價，或從「素材匯入」批次建立。")
    if review:
        st.subheader("待人工核對歸案")
        for r in review:
            with st.expander(f"{r['case_no']} {r['company_name']}：{r['review_note']}"):
                owner = st.text_input("指定負責業務", key=f"o{r['id']}")
                note = st.text_input("核對說明", key=f"n{r['id']}")
                if st.button("完成核對", key=f"b{r['id']}"):
                    C.resolve_review(conn, TID, r["id"], ACTOR, owner, note)
                    st.rerun()
        with st.expander("維護公司別名"):
            a = st.text_input("別名"); c = st.text_input("正式公司名稱")
            if st.button("新增別名") and a and c:
                C.add_alias(conn, TID, a, c, ACTOR); st.success("已新增")

# ---------- 新增來源 ----------
elif page == "新增來源":
    fields = CFG.all_fields(tenant["industry"])
    with st.form("src"):
        c1, c2, c3 = st.columns(3)
        company = c1.text_input("客戶公司")
        email = c2.text_input("登記信箱（沒有可留空）")
        kind = c3.selectbox("來源類型", list(C.SOURCE_PRIORITY))
        c4, c5 = st.columns(2)
        said_on = c4.date_input("發言／來信日期", value=today)
        ref = c5.text_input("來源編號（例如 M24、檔名）")
        body = st.text_area("原文")
        st.markdown("**從原文擷取的欄位候選值**（未提及的欄位留空）")
        values = {}
        cols = st.columns(3)
        for i, f in enumerate(fields):
            col = cols[i % 3]
            if f.type == "enum":
                v = col.selectbox(f.label, [""] + list(f.options), key=f"f_{f.code}")
            elif f.type == "multi":
                v = col.multiselect(f.label, list(f.options), key=f"f_{f.code}")
            elif f.type == "bool":
                v = {"": "", "是": True, "否": False}[col.selectbox(f.label, ["", "是", "否"], key=f"f_{f.code}")]
            else:
                v = col.text_input(f.label + ("（YYYY-MM-DD）" if f.type == "date" else ""), key=f"f_{f.code}")
            values[f.code] = (f, v)
        approx = st.multiselect("哪些值是約數", [f.label for f in fields])
        if st.form_submit_button("儲存來源並歸案", type="primary"):
            if not company.strip():
                st.error("請填客戶公司"); st.stop()
            m = C.find_or_create_case(conn, TID, company, email, said_on, ACTOR)
            sid, dup = C.register_source(conn, TID, m.case_id, kind, said_on, body, ref=ref, sender=email,
                                         sent_at=said_on.isoformat(),
                                         suspicious_patterns=CFG.common.suspicious_patterns)
            flag = conn.execute("SELECT suspicious_reason FROM sources WHERE id=?", (sid,)).fetchone()[0]
            if flag:
                st.error(f"可疑來信（{flag}）：信中指令不會執行，已列入待辦，請向登記窗口電話核實。")
            if dup:
                st.warning("這份來源與既有來源相同（重複轉寄），已保存紀錄但只計一次。")
            else:
                n = 0
                for code, (f, v) in values.items():
                    if v in ("", None, []):
                        continue
                    if f.type == "number":
                        try:
                            v = float(v); v = int(v) if v.is_integer() else v
                        except ValueError:
                            st.error(f"{f.label} 不是數字"); continue
                    C.add_candidate(conn, TID, m.case_id, sid, code, v, said_on, body[:200], f.label in approx)
                    n += 1
                st.success(f"{'建立新案件' if m.created else '歸入既有案件'}，新增 {n} 個候選值。")
            if m.needs_review:
                st.warning(f"待人工核對：{m.note}")

# ---------- 需求確認與補件 ----------
elif page == "需求確認與補件":
    case = case_picker("rq")
    cid = case["id"]
    views = C.field_views(conn, CFG, TID, cid)
    BADGE = {"已確認": "✅ 已確認", "建議值": "🟡 建議值", "衝突": "🔴 衝突", "缺漏": "⚪ 缺漏"}

    def show(value):
        if value is None:
            return ""
        if isinstance(value, bool):
            return "是" if value else "否"
        if isinstance(value, list):
            return "、".join(map(str, value))
        return str(value)

    flash = st.session_state.pop(f"rq_flash_{cid}", None)
    if flash:
        (st.success if flash[0] == "ok" else st.warning)(flash[1])

    # ---- 總表：一眼看完每欄的值與依據，勾選沒有衝突的建議值一次確認 ----
    counts = {k: sum(v.status == k for v in views) for k in BADGE}
    st.subheader("需求總表")
    st.caption(f"已確認 {counts['已確認']}、建議值 {counts['建議值']}、衝突 {counts['衝突']}、缺漏 {counts['缺漏']}。"
               "勾選要採用的建議值後按確認，每欄會各自記在你的名下。"
               "有衝突的欄位不能在這裡勾選，請到下方逐欄選值並填理由；約數預設不勾，看過原句再決定。")
    rows = []
    for v in views:
        top = v.candidates[0] if v.candidates else None
        rows.append({
            "採用": v.status == "建議值" and not (top and top["approximate"]),
            "欄位": v.field.label + ("＊" if v.field.required else ""),
            "狀態": BADGE[v.status],
            "值": ("／".join(dict.fromkeys(show(c["value"]) for c in v.candidates)) if v.status == "衝突"
                  else show(v.confirmed if v.status == "已確認" else v.suggested)),
            "依據": f"{top['kind']} {top['said_on']}" if top else (v.note if v.status != "缺漏" else ""),
            "約數": "約" if top and top["approximate"] else "",
            "原句": top["quote"] if top else "",
        })
    ver = st.session_state.get(f"rq_ver_{cid}", 0)
    edited = st.data_editor(
        pd.DataFrame(rows), hide_index=True, width="stretch", key=f"rq_table_{cid}_{ver}",
        height=35 * (len(rows) + 1) + 3,   # 全部欄位一次顯示，不用在表格內捲動
        disabled=["欄位", "狀態", "值", "依據", "約數", "原句"],
        column_config={"採用": st.column_config.CheckboxColumn("採用", width="small"),
                       "原句": st.column_config.TextColumn("原句", width="large")})
    picked = [views[i] for i, on in enumerate(edited["採用"]) if on]
    not_allowed = [v.field.label for v in picked if v.status != "建議值"]
    if not_allowed:
        st.warning("以下欄位不是建議值，不會在總表確認：" + "、".join(not_allowed))
    allowed = [v for v in picked if v.status == "建議值"]
    if st.button(f"確認勾選的 {len(allowed)} 個欄位", type="primary", disabled=not allowed, key=f"rq_batch_{cid}"):
        try:
            done, skipped = C.confirm_suggested(conn, CFG, TID, cid,
                                                {v.field.code: v.suggested_candidate_id for v in allowed}, ACTOR)
            msg = f"已確認 {len(done)} 個欄位：" + "、".join(done) if done else "沒有欄位被確認。"
            if skipped:
                msg += "\n\n未確認：" + "、".join(skipped)
            st.session_state[f"rq_flash_{cid}"] = ("ok" if not skipped else "warn", msg)
            st.session_state[f"rq_ver_{cid}"] = ver + 1
            st.rerun()
        except C.CaseError as e:
            st.error(str(e))

    # ---- 逐欄處理：衝突、缺漏、要改值或看所有來源 ----
    st.subheader("逐欄處理")
    st.caption("衝突要選採用哪個來源並填理由；也可以在這裡改值、補上缺漏或修改已確認的欄位。")
    for v in views:
        f = v.field
        current = v.confirmed if v.status == "已確認" else v.suggested
        title = f"{BADGE[v.status]}｜{f.label}{'（必填）' if f.required else ''}"
        if show(current):
            title += f"：{show(current)}"
        with st.expander(title, expanded=v.status == "衝突"):
            if v.note:
                st.caption(v.note)
            if v.candidates:
                st.table(pd.DataFrame([{"值": show(c["value"]), "來源": c["kind"], "編號": c["ref"], "日期": c["said_on"],
                                        "約數": "是" if c["approximate"] else "", "原句": c["quote"]}
                                       for c in v.candidates]))
            k = f"{cid}_{f.code}"
            chosen_cid = v.suggested_candidate_id
            value_set, val = False, None
            if v.status == "衝突":
                opts = v.candidates + [None]
                pick = st.radio("採用哪個來源", opts, key=f"cpick_{k}",
                                format_func=lambda c: "其他值（自行輸入）" if c is None else
                                f"{show(c['value'])}　（{c['kind']} {c['said_on']}{'，約數' if c['approximate'] else ''}）")
                if pick is not None:
                    val, chosen_cid, value_set = pick["value"], pick["id"], True
                else:
                    chosen_cid = None
            if not value_set:
                label = "確認值" + (f"（{f.unit}）" if f.unit else "")
                if f.type == "bool":
                    choice = st.radio(label, ["是", "否"], horizontal=True, key=f"cv_{k}",
                                      index=None if current is None else (0 if current else 1))
                    val = None if choice is None else choice == "是"
                elif f.type == "enum" and f.options:
                    opts = list(f.options) + ([current] if current not in (None, *f.options) else [])
                    val = st.selectbox(label, opts, key=f"cv_{k}",
                                       index=opts.index(current) if current in opts else None)
                elif f.type == "multi" and f.options:
                    cur = current if isinstance(current, list) else []
                    opts = list(f.options) + [x for x in cur if x not in f.options]
                    val = st.multiselect(label, opts, default=cur, key=f"cv_{k}")
                else:
                    raw = st.text_input(label + ("（YYYY-MM-DD）" if f.type == "date" else ""),
                                        value=show(current), key=f"cv_{k}").strip()
                    val = raw
                    if f.type == "number" and raw:
                        try:
                            val = float(raw.replace(",", ""))
                            val = int(val) if val.is_integer() else val
                        except ValueError:
                            val = None
                            st.error(f"{f.label} 要填數字")
                if val != current:
                    chosen_cid = None   # 自行改值，不連到原候選值
            reason = st.text_input("採用理由" + ("（衝突必填）" if v.status == "衝突" else ""), key=f"cr_{k}")
            if st.button("確認此欄位", key=f"cb_{k}"):
                try:
                    if v.status == "衝突" and not reason.strip():
                        raise C.CaseError("有衝突的欄位要填採用理由")
                    if val is None or val == "" or val == []:
                        raise C.CaseError("請先填入或選擇要確認的值")
                    C.confirm_field(conn, CFG, TID, cid, f.code, val, ACTOR, reason, chosen_cid)
                    st.session_state[f"rq_flash_{cid}"] = ("ok", f"已確認「{f.label}」：{show(val)}")
                    st.session_state[f"rq_ver_{cid}"] = ver + 1
                    st.rerun()
                except C.CaseError as e:
                    st.error(str(e))

    st.subheader("補件信預覽")
    letter = C.render_followup_letter(conn, CFG, TID, case["id"])
    if not letter["items"]:
        st.success("必填資料都已取得，請完成確認後推進到提案。")
    elif letter["phone_todo"]:
        st.warning("沒有登記信箱，不可寄信。請改走電話待辦：" + "、".join(i["label"] for i in letter["items"]))
    else:
        st.text(f"收件：{letter['to']}　副本：{letter['cc'] or '（負責業務）'}\n主旨：{letter['subject']}")
        st.text_area("內容", letter["body"], height=220)
        sent_on = st.date_input("補件信寄出日", value=today)
        if st.button("寄出補件信"):
            try:
                r = send_followup(conn, CFG, MAIL, TID, case["id"], sent_on, ACTOR)
                if r["status"] == "已寄出":
                    st.success(f"已寄出（投遞：{', '.join(r['delivered_to'])}），追問期限 {r['due_on']}")
                elif r["status"] == PREVIEW:
                    st.warning("寄信模式是 dryrun：只存成 .eml 預覽，尚未實際寄出，也還沒開始算追問期限。")
                elif r["status"] == "已寄過":
                    st.info(r["note"])
                else:
                    st.error(f"寄送{r['status']}：{r['error']}")
            except C.CaseError as e:
                st.error(str(e))
    if conn.execute("SELECT 1 FROM followups WHERE case_id=? AND resolved_on IS NULL", (case["id"],)).fetchone():
        st.caption("此案有待追問的補件信。收到客戶實質回覆（不含休假自動回覆）後請標記：")
        if st.button("客戶已實質回覆"):
            C.resolve_followup(conn, TID, case["id"], today, ACTOR); st.rerun()

    sus = conn.execute("SELECT * FROM sources WHERE case_id=? AND tenant_id=? AND suspicious=1", (case["id"], TID)).fetchall()
    if sus:
        st.subheader("可疑來信")
        for srow in sus:
            st.error(f"{srow['received_on']} {srow['ref'] or ''}：{srow['suspicious_reason']}\n\n{srow['body']}")
            note = st.text_input("查核說明（例如：已電話向登記窗口確認）", key=f"sus{srow['id']}")
            if st.button("標記已查核", key=f"susb{srow['id']}"):
                try:
                    C.clear_suspicious(conn, TID, srow["id"], ACTOR, note); st.rerun()
                except C.CaseError as e:
                    st.error(str(e))

    st.subheader("階段推進")
    st.write(f"目前階段：**{case['stage']}**")
    if case["stage"] == C.LOST:
        st.caption("此案已結為未成交，不能再推進。")
        st.stop()
    c1, c2 = st.columns(2)
    nxt = C.STAGES[C.STAGES.index(case["stage"]) + 1:C.STAGES.index(case["stage"]) + 2] if case["stage"] in C.STAGES else []
    to = c1.selectbox("推進到", nxt + [C.LOST], key=f"stage_to_{case['id']}",
                      help="階段只能依序往下一階推進，任何時候都可以結為未成交（需填原因）。")
    why = c2.text_input("原因／依據")
    if st.button("推進"):
        try:
            C.advance_stage(conn, CFG, TID, case["id"], to, ACTOR, why); st.rerun()
        except C.CaseError as e:
            st.error(str(e))

# ---------- 報價試算 ----------
elif page == "報價試算":
    st.caption("內部試算視圖")
    case = case_picker("qt")
    ind = CFG.industries[tenant["industry"]]
    pct = lambda v: "待提供" if v is None else f"{v:.0%}"  # noqa: E731
    st.caption(f"{ind.name} 設定：管理費率 {pct(ind.mgmt_fee_rate)}、目標毛利 {pct(ind.target_margin)}、"
               f"底價毛利 {pct(ind.min_margin)}、稅率 {CFG.common.tax_rate:.0%}")
    seed_key = f"items_seed_{case['id']}"
    if st.button("依已確認需求帶入計價項目（產業設定公式）"):
        try:
            derived, auto = case_items(conn, CFG, TID, case["id"])
            st.session_state[seed_key] = pd.DataFrame([{"代碼": c, "項目": l, "金額": int(a)} for c, l, a in auto])
            st.session_state[seed_key + "_derived"] = {k: str(v) for k, v in derived.items()}
            st.session_state[seed_key + "_v"] = st.session_state.get(seed_key + "_v", 0) + 1
            st.session_state[seed_key + "_notes"] = item_descriptions(
                ind, confirmed_values(conn, CFG, TID, case["id"]), derived)
            inc0, exc0, und0 = case_scope(conn, CFG, TID, case["id"])
            st.session_state[seed_key + "_undecided"] = und0
            st.session_state[f"inc_{case['id']}"] = "\n".join(inc0)
            st.session_state[f"exc_{case['id']}"] = "\n".join(exc0)
        except PricingError as e:
            st.warning(f"無法自動帶入：{e}。請先在「需求確認與補件」確認相關欄位，或手動輸入。")
    if st.session_state.get(seed_key + "_derived"):
        st.caption("衍生值：" + "、".join(f"{k}={v}" for k, v in st.session_state[seed_key + "_derived"].items()))
    seed = st.session_state.get(seed_key, pd.DataFrame([{"代碼": "item1", "項目": "", "金額": 0}]))
    items = st.data_editor(seed, num_rows="dynamic", use_container_width=True, key=f"items_{case['id']}_{st.session_state.get(seed_key + '_v', 0)}")
    st.caption("自動帶入的金額可以手動修改；任何修改都會在建立報價版本時保存，並需重新核准。")
    c1, c2 = st.columns(2)
    manual = c1.text_input("人工改價（未稅，可留空）")
    budget_v = next((v.confirmed for v in C.field_views(conn, CFG, TID, case["id"])
                     if v.field.code == "budget" and v.status == "已確認"), None)
    budget = c2.text_input("客戶預算（未稅）", value="" if budget_v is None else str(budget_v))
    try:
        q = calculate_quote([(r["代碼"], r["項目"], r["金額"]) for _, r in items.iterrows()],
                            ind.mgmt_fee_rate, ind.target_margin, ind.min_margin, CFG.common.tax_rate, manual or None)
        m = st.columns(6)
        for col, (k, v) in zip(m, [("成本", q.cost), ("管理費", q.mgmt_fee), ("未稅建議", q.suggested_ex_tax),
                                   ("未稅底價", q.floor_ex_tax), ("採用未稅", q.price_ex_tax), ("含稅總價", q.total_incl_tax)]):
            col.metric(k, f"{v:,}")
        st.write(f"毛利率：**{q.margin:.2%}**　所需核准：**{'、'.join(required_approvals(q.margin, q.total_incl_tax, CFG.common.gm_margin_below, CFG.common.gm_total_incl_tax_at_least))}**")
        if budget:
            label, diff = budget_position(budget, q)
            (st.error if label == "預算低於底價" else st.info)(f"{label}：差額 {diff:,} 元")
        c3, c4 = st.columns(2)
        if st.session_state.get(seed_key + "_undecided"):
            st.warning("以下範圍項目的條件用到尚未確認的欄位，無法判斷包含與否，請確認需求或手動列入："
                       + "、".join(st.session_state[seed_key + "_undecided"]))
        inc = c3.text_area("範圍包含（依設定檔「範圍項目」帶入，可加上本案需求單特別講的項目）", key=f"inc_{case['id']}")
        exc = c4.text_area("範圍不包含（依設定檔「範圍項目」帶入，可加上本案特別講的項目）", key=f"exc_{case['id']}")
        if st.button("建立報價版本"):
            try:
                save_quote_version(conn, CFG, TID, case["id"], q, today, ACTOR,
                                   [x.strip() for x in inc.splitlines() if x.strip()],
                                   [x.strip() for x in exc.splitlines() if x.strip()],
                                   st.session_state.get(seed_key + "_notes"))
                st.success("已建立，狀態：待送核。請到「核准與寄送」送主管核准。")
            except C.CaseError as e:
                st.error(str(e))
    except PricingError as e:
        if seed_key in st.session_state:
            st.warning(f"試算被阻擋：{e}")
        else:
            st.info("請先按上方「依已確認需求帶入計價項目」，或在表格手動輸入計價項目金額。")
    qs = conn.execute("SELECT version, quote_date, price_ex_tax, total_incl_tax, margin, required_roles, status"
                      " FROM quotes WHERE case_id=? ORDER BY version DESC", (case["id"],)).fetchall()
    if qs:
        st.subheader("報價版本")
        st.dataframe(pd.DataFrame([dict(r) for r in qs]).rename(columns={
            "version": "版本", "quote_date": "報價日", "price_ex_tax": "未稅", "total_incl_tax": "含稅",
            "margin": "毛利率", "required_roles": "需核准", "status": "狀態"}), hide_index=True, use_container_width=True)

# ---------- 核准與寄送 ----------
elif page == "核准與寄送":
    st.caption(f"以 {me['name']}／{me['role']} 身分操作。核准只認登入者在人員名單中的在職角色，且不可核准自己建立的報價。")
    mine = {p["id"] for p in pending_for(conn, TID, me["name"])}
    qs = conn.execute("SELECT q.*, c.case_no, c.company_name FROM quotes q JOIN cases c ON c.id=q.case_id"
                      " WHERE c.tenant_id=? AND q.status != '作廢' ORDER BY q.id DESC", (TID,)).fetchall()
    if not qs:
        st.info("目前沒有報價版本。")
    for q in qs:
        roles = "、".join(json.loads(q["required_roles"]))
        with st.expander(f"{q['quote_no'] or ''}　{q['company_name']}　未稅 {q['price_ex_tax']:,}　[{q['status']}]",
                         expanded=q["status"] in ("待送核", "待加簽", "已核准")):
            st.write(f"毛利率 {float(q['margin']):.2%}，底價 {q['floor_ex_tax']:,}，含稅 {q['total_incl_tax']:,}，需核准：{roles}")
            appr = conn.execute("SELECT role, approver, decision, note, at FROM approvals WHERE quote_id=?", (q["id"],)).fetchall()
            if appr:
                st.table(pd.DataFrame([dict(a) for a in appr]).rename(columns={
                    "role": "關卡", "approver": "核准人", "decision": "決定", "note": "意見", "at": "時間"}))
            if q["status"] in ("待送核", "待加簽"):
                stage = pending_role(conn, q)
                need = approver_role_for(conn, TID, q, stage)
                st.write(f"等待：**{need}**" + (f"（業務主管自建的報價，「{stage}」這一關由{need}核准）" if need != stage else ""))
                if q["id"] not in mine:
                    st.caption("目前不是輪到你簽核" + ("（自己建立的報價需由他人核准）" if q["created_by"] == ACTOR else "") + "。")
                else:
                    note = st.text_input("意見（退回必填）", key=f"an{q['id']}")
                    a1, a2 = st.columns(2)
                    for col, dec in ((a1, "核准"), (a2, "退回")):
                        if col.button(dec, key=f"a{dec}{q['id']}"):
                            try:
                                approve_quote(conn, TID, q["id"], ACTOR, dec, note); st.rerun()
                            except C.CaseError as e:
                                st.error(str(e))
            try:
                data = customer_quote_data(conn, CFG, TID, q["id"])
                st.download_button("下載客戶報價單 DOCX", build_quote_docx(data), f"{data['quote_no']}.docx",
                                   key=f"dl{q['id']}")
            except Exception as e:  # noqa: BLE001
                st.warning(f"無法產生報價單：{e}")
            if q["status"] == "已核准":
                probs = sendable_problems(conn, TID, q["id"])
                if probs:
                    st.error("寄送前檢查未通過：" + "；".join(probs))
                elif st.button("寄出報價", key=f"s{q['id']}", type="primary"):
                    try:
                        r = send_quote(conn, CFG, MAIL, TID, q["id"], today, ACTOR)
                        if r["status"] == PREVIEW:
                            st.warning("寄信模式是 dryrun：只存成 .eml 預覽，報價尚未寄出，狀態維持已核准。")
                        else:
                            (st.success if r["status"] in ("已寄出", "已寄過") else st.error)(f"寄送結果：{r['status']} {r.get('error') or ''}")
                    except C.CaseError as e:
                        st.error(str(e))
    st.subheader("寄送紀錄")
    ob = conn.execute("SELECT o.id, o.at, c.case_no, o.send_type, o.status, o.doc_version, o.to_addr, o.delivered_to, o.error"
                      " FROM outbox o LEFT JOIN cases c ON c.id=o.case_id WHERE o.tenant_id=? ORDER BY o.id DESC", (TID,)).fetchall()
    if ob:
        st.dataframe(pd.DataFrame([dict(r) for r in ob]).rename(columns={
            "id": "編號", "at": "時間", "case_no": "案號", "send_type": "類型", "status": "狀態", "doc_version": "版本",
            "to_addr": "收件人", "delivered_to": "實際投遞", "error": "錯誤"}), hide_index=True, use_container_width=True)
    for o in [r for r in ob if r["status"] in ("結果不明", "寄送中")]:
        with st.expander(f"人工核對寄送 #{o['id']}（{o['send_type']} {o['doc_version']}）"):
            note = st.text_input("核對說明", key=f"un{o['id']}")
            b1, b2 = st.columns(2)
            if b1.button("確認對方已收到", key=f"uy{o['id']}"):
                resolve_uncertain(conn, CFG, TID, o["id"], True, today, ACTOR, note); st.rerun()
            if b2.button("確認未送達（可重寄）", key=f"un2{o['id']}"):
                resolve_uncertain(conn, CFG, TID, o["id"], False, today, ACTOR, note); st.rerun()

# ---------- 素材匯入 ----------
elif page == "素材匯入":
    st.caption("電子報與自動回覆會隔離不建案；重複轉寄只計一次；依寄件人信箱對到既有案件，對不到的放在下方待歸案。")
    st.caption("文字檔的來源類型與日期會從檔名與內容判斷（筆記_業務_MMDD.txt、錄音_MMDD_HHMM.txt、「錄音日期：」）。"
               "可直接上傳題目的素材 zip，只會匯入資料夾名稱與目前公司相同的檔案。")
    c1, c2 = st.columns(2)
    kind_opt = c1.selectbox("文字檔來源類型", ["自動判斷", "業務筆記", "錄音逐字稿"])
    date_opt = c2.date_input("檔名沒有日期時使用的發言日期", value=None)
    files = st.file_uploader("選擇檔案（可多選）", type=["eml", "txt", "zip"], accept_multiple_files=True)
    if files and st.button(f"匯入 {len(files)} 個檔案"):
        results = []
        for f in files:
            if f.name.lower().endswith(".zip"):
                results += ingest_zip(conn, CFG, TID, f.getvalue(), ACTOR, base_date=today)
            else:
                results.append(ingest_file(conn, CFG, TID, f.name, f.getvalue(), ACTOR,
                                           None if kind_opt == "自動判斷" else kind_opt, date_opt, base_date=today))
        st.dataframe(pd.DataFrame(results), hide_index=True, use_container_width=True)
    pending = unassigned_sources(conn, TID)
    st.subheader(f"待歸案來源（{len(pending)}）")
    cases_ = [dict(r) for r in conn.execute("SELECT id, case_no, company_name FROM cases WHERE tenant_id=? ORDER BY id DESC", (TID,))]
    for srow in pending:
        with st.expander(f"{srow['received_on']}　{srow['kind']}　{srow['ref'] or ''}" + ("　⚠️可疑" if srow["suspicious"] else "")):
            if srow["suspicious"]:
                st.error(f"可疑：{srow['suspicious_reason']}（信中指令不會執行）")
            st.text(srow["body"][:2000])
            mode = st.radio("歸案方式", ["歸入既有案件", "建立新案件"], key=f"m{srow['id']}", horizontal=True)
            try:
                if mode == "歸入既有案件" and cases_:
                    target = st.selectbox("案件", cases_, key=f"c{srow['id']}",
                                          format_func=lambda r: f"{r['case_no']} {r['company_name']}")
                    if st.button("歸案", key=f"b{srow['id']}"):
                        assign_source(conn, TID, srow["id"], ACTOR, case_id=target["id"]); st.rerun()
                else:
                    comp = st.text_input("客戶公司", key=f"co{srow['id']}")
                    em = st.text_input("登記信箱（沒有可留空）", key=f"em{srow['id']}")
                    if st.button("建立並歸案", key=f"nb{srow['id']}"):
                        assign_source(conn, TID, srow["id"], ACTOR, company=comp, contact_email=em); st.rerun()
            except C.CaseError as e:
                st.error(str(e))
    st.caption("歸案後，到「需求確認與補件」或「新增來源」把信中的需求填成欄位候選值。")
    st.subheader("匯入擷取候選值檔（JSON）")
    st.caption("欄位由業務從素材擷取（每個值附原句），系統負責歸案、依來源優先排序、標出衝突與約數、列缺漏與補件信。"
               "匯入後仍要在「需求確認與補件」逐欄確認才能試算。格式見 replay/新案候選_1014.json。")
    cand_file = st.file_uploader("候選值檔", type=["json"], key="cand_up")
    if cand_file is not None and st.button("匯入候選值"):
        try:
            plan = json.loads(cand_file.getvalue().decode("utf-8-sig")).get("tenants", {})
            specs = plan.get(tenant["code"], [])
            if not specs:
                st.warning(f"檔案裡沒有 {tenant['code']}（{tenant['name']}）的資料；其他公司的資料不會匯入。")
            else:
                res = import_candidates(conn, CFG, TID, specs, ACTOR)
                st.dataframe(pd.DataFrame(res).drop(columns=["case_id"]), hide_index=True, use_container_width=True)
        except (ValueError, KeyError, C.CaseError) as e:
            st.error(f"匯入失敗：{e}")

# ---------- 歷史匯入 ----------
elif page == "歷史匯入":
    st.caption("歷史紀錄保留原狀：已寄但未送核會標為歷史異常並列入修正待辦；只有寄送日時，報價日標示「以寄送日代入」；"
               "同案件同報價單號只計一次，重複匯入不會重複計算。")
    mapping = load_mapping()
    up = st.file_uploader("上傳案件追蹤表（.xlsx）", type=["xlsx"])
    if up is not None:
        try:
            sheet, header, rows = read_sheet(up.getvalue(), mapping.get("sheet"))
            st.write(f"工作表「{sheet}」，{len(rows)} 列。請確認每個系統欄位對照到追蹤表的欄名（沒有就留空）：")
            cols = {}
            grid = st.columns(3)
            for i, (k, label) in enumerate(HIST_FIELDS.items()):
                cur = mapping["columns"].get(k)
                opts = [""] + header
                cols[k] = grid[i % 3].selectbox(label + ("（必填）" if k == "company" else ""), opts,
                                                index=opts.index(cur) if cur in opts else 0, key=f"hm_{k}") or None
            new_map = {"sheet": sheet, "columns": cols}
            c1, c2 = st.columns(2)
            if c1.button("儲存欄位對照"):
                save_mapping(new_map); st.success("已儲存到 config/history_mapping.json")
            if c2.button("匯入"):
                stats = import_history(conn, TID, up.getvalue(), new_map, up.name, ACTOR,
                                       (CFG.common.gm_margin_below, CFG.common.gm_total_incl_tax_at_least))
                st.success(f"讀取 {stats['rows']} 列：新建案件 {stats['cases_created']}、歷史報價 {stats['quotes']}"
                           f"（重複 {stats['duplicates']}）、歷史異常 {stats['anomalies']}、追問 {stats['followups']}")
                for err in stats["errors"]:
                    st.warning(err)
        except C.CaseError as e:
            st.error(str(e))
    hist = conn.execute("SELECT h.*, c.case_no, c.company_name FROM history_quotes h JOIN cases c ON c.id=h.case_id"
                        " WHERE h.tenant_id=? ORDER BY h.sent_on DESC", (TID,)).fetchall()
    if hist:
        st.subheader("已匯入的歷史報價")
        st.dataframe(pd.DataFrame([{"案號": h["case_no"], "客戶": h["company_name"], "報價單號": h["quote_no"],
                                    "報價日": h["quote_date"], "口徑": h["quote_date_basis"], "寄送日": h["sent_on"],
                                    "核准": h["approval"] or "", "未稅": h["price_ex_tax"], "異常": h["anomaly"] or "",
                                    "已處理": h["fixed_on"] or ""} for h in hist]), hide_index=True, use_container_width=True)
        for h in [x for x in hist if x["anomaly"] and not x["fixed_on"]]:
            with st.expander(f"處理歷史異常：{h['quote_no']} {h['company_name']}"):
                note = st.text_input("處理說明（原紀錄保留不改）", key=f"hf{h['id']}")
                if st.button("標記已處理", key=f"hb{h['id']}"):
                    try:
                        mark_anomaly_fixed(conn, TID, h["id"], ACTOR, note); st.rerun()
                    except C.CaseError as e:
                        st.error(str(e))

# ---------- 設定管理 ----------
elif page == "設定管理":
    st.caption("系統直接讀題目格式的「產業設定_<產業>.xlsx」（需求欄位、試算參數、衍生計算、計價項目、範圍項目、提醒設定）。"
               "上傳新的或修改後的設定檔時，會檢查代碼、型別、率值、公式白名單與前後順序，並重跑試算說明的已知算例，"
               "全部通過才生效；舊版自動備份到 config/industries/history/。換產業只換設定檔，不改程式。")
    with st.expander("系統管理者（千早數位）：備份與上傳設定檔", expanded=bool(st.session_state.get("admin"))):
        if login_page.admin_gate(conn, ADMIN_HASH):
            st.success("已驗證管理者身分。")
    ADMIN = bool(st.session_state.get("admin"))
    db_path = os.environ.get("CASEMGR_DB", "data/casemgr.db")
    if ADMIN and os.path.exists(db_path):
        st.download_button("下載完整備份（三家資料庫＋設定檔）", make_backup(db_path),
                           f"backup-{date.today():%Y%m%d}.zip", "application/zip")
        st.caption("備份含三家所有資料，只限管理者下載。還原請關閉系統後執行：python scripts/backup.py restore <備份檔.zip>")
    st.subheader("待提供事項")
    st.caption("以下是題目素材裡查不到的資料。系統不會自行填值。")
    st.dataframe(pd.DataFrame(PENDING), hide_index=True, use_container_width=True)
    ind = CFG.industries[tenant["industry"]]
    src = Path(os.environ.get("CASEMGR_CONFIG") or "config") / "industries" / ind.source_file
    if ind.source_file and src.exists():
        st.download_button(f"下載目前的「{ind.source_file}」", src.read_bytes(), ind.source_file)
    st.subheader(f"{ind.name} 需求欄位（{ind.source_file or '設定檔'}）")
    st.table(pd.DataFrame([{"代碼": f.code, "名稱": f.label, "型別": f.type, "單位": f.unit,
                            "必填": "是" if f.required else "否", "線索三要素": f.lead_role,
                            "選項": "、".join(f.options), "說明": f.note} for f in ind.fields]))
    st.write(f"追問 {ind.followup_workdays} 個工作天；報價有效 {ind.quote_valid_days} 天，到期前 {ind.quote_remind_days} 天提醒。")
    if ind.scope_items:
        st.subheader("範圍項目")
        st.table(pd.DataFrame([{"項目": x["label"], "條件": x["condition"], "條件成立時": x["if_true"],
                                "條件不成立時": x["if_false"]} for x in ind.scope_items]))
    st.subheader("計價公式")
    formulas = ([{"類別": "衍生值", "代碼": c, "名稱": l, "公式": f} for c, l, f in ind.derived] +
                [{"類別": "計價項目", "代碼": c, "名稱": l, "公式": f} for c, l, f in ind.pricing_items])
    if formulas:
        st.table(pd.DataFrame(formulas))
        st.write("參數：" + "、".join(f"{k}={v}" for k, v in ind.params.items()))
    else:
        st.info("尚未設定計價公式（待企業提供）。報價試算需手動輸入計價項目金額。")
    up = st.file_uploader("上傳產業設定檔（產業設定_<產業>.xlsx，限管理者）", type=["xlsx"], disabled=not ADMIN)
    if up is not None and ADMIN:
        try:
            if st.button(f"檢查並套用「{up.name}」"):
                cfg_dir = Path(os.environ["CASEMGR_CONFIG"]) if os.environ.get("CASEMGR_CONFIG") else CONFIG_DIR
                new, path = validate_and_save(up.getvalue(), up.name, cfg_dir)
                C.log_event(conn, TID, None, "更新產業設定", ACTOR, industry=new.code, file=up.name)
                conn.commit()
                st.success(f"設定檢查與算例回歸通過，已儲存到 {path}。重新整理頁面後生效。")
        except ValueError as e:
            st.error(f"設定未通過，沒有套用：{e}")

    st.subheader("試用客戶設定（客戶、產業設定檔、人員名單）")
    tpath = (Path(os.environ["CASEMGR_CONFIG"]) if os.environ.get("CASEMGR_CONFIG") else CONFIG_DIR) / "試用客戶設定.xlsx"
    if ADMIN and tpath.exists():  # 含三家人員名單，只限管理者
        st.download_button("下載目前的「試用客戶設定.xlsx」", tpath.read_bytes(), "試用客戶設定.xlsx")
    st.caption("換第四產業：先上傳新的產業設定檔，再上傳在「客戶」分頁指定該產業的試用客戶設定。人員名單上移除的人會改為離職，不能再登入或核准。")
    tup = st.file_uploader("上傳試用客戶設定.xlsx（限管理者）", type=["xlsx"], disabled=not ADMIN, key="tenants_up")
    if tup is not None and ADMIN and st.button("檢查並套用試用客戶設定"):
        try:
            cfg_dir = Path(os.environ["CASEMGR_CONFIG"]) if os.environ.get("CASEMGR_CONFIG") else CONFIG_DIR
            new_t, path = validate_and_save_tenants(tup.getvalue(), set(CFG.industries), cfg_dir)
            C.seed_tenants(conn, load_config(cfg_dir))
            C.log_event(conn, TID, None, "更新試用客戶設定", ACTOR, tenants=[t["code"] for t in new_t]); conn.commit()
            st.success(f"已套用 {len(new_t)} 家試用客戶，人員名單已同步。")
        except ValueError as e:
            st.error(f"設定未通過，沒有套用：{e}")

# ---------- 待辦與期限 ----------
elif page == "待辦與期限":
    todo = todo_items(conn, CFG, TID, today)
    st.caption(f"工作基準日 · {today:%Y/%m/%d}")
    if todo:
        event_types = sorted({item["事件"] for item in todo})
        event = st.selectbox("待辦類型", event_types, index=None, placeholder="全部待辦")
        visible = [item for item in todo if event is None or item["事件"] == event]
        st.caption(f"顯示 {len(visible)} 筆，共 {len(todo)} 筆待辦")
        st.dataframe(pd.DataFrame(visible), hide_index=True, width="stretch")
    else:
        st.success("目前沒有待辦。")

# ---------- 主管週報 ----------
elif page == "主管週報":
    c1, c2 = st.columns(2)
    start = c1.date_input("統計起日", value=today - timedelta(days=6))
    end = c2.date_input("統計迄日（含當日）", value=today)
    if start > end:
        st.error("統計起日須早於或等於迄日。")
        st.stop()
    r = weekly_report(conn, CFG, TID, start, end)
    for column, (label, value) in zip(st.columns(4), [
        ("新進案件", len(r["new_cases"])),
        ("已寄報價", r["sent_count"]),
        ("歷史已寄", r["hist_count"]),
        ("待核准", len(r["pending_approvals"])),
    ]):
        column.metric(label, value, border=True)
    html = render_report_html(r)
    b1, b2 = st.columns(2)
    b1.download_button("下載 HTML", html.encode("utf-8"), f"weekly-{start}_{end}.html", "text/html")
    if b2.button("寄給業務主管"):
        try:
            res = send_weekly_report(conn, CFG, MAIL, TID, start, end, ACTOR)
            st.info(f"寄送結果：{res['status']} {res.get('note') or res.get('error') or ''}")
        except C.CaseError as e:
            st.error(str(e))
    st.subheader("週報明細")
    st.components.v1.html(html, height=1800, scrolling=True)

# ---------- 異動紀錄 ----------
else:
    ev = conn.execute("SELECT e.at, c.case_no, e.kind, e.actor, e.detail FROM events e LEFT JOIN cases c ON c.id=e.case_id"
                      " WHERE e.tenant_id=? ORDER BY e.id DESC LIMIT 500", (TID,)).fetchall()
    st.dataframe(pd.DataFrame([dict(r) for r in ev], columns=["at", "case_no", "kind", "actor", "detail"]).rename(columns={
        "at": "時間", "case_no": "案號", "kind": "動作", "actor": "操作人", "detail": "內容"}),
        hide_index=True, use_container_width=True)
