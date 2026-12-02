"""案件服務：歸案（R02）、來源去重、需求候選與來源優先（R03）、缺漏檢查（R05）、
階段推進與異動事件、追問期限（R06）。所有查詢都帶租戶，避免跨公司讀取。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from .config import Config, FieldDef
from .workdays import add_workdays

SOURCE_PRIORITY = {"客戶來信": 3, "錄音逐字稿": 2, "業務筆記": 1}
STAGES = ["可行性評估", "提案", "範圍確認", "議價", "簽約"]
LOST = "未成交"
_SUFFIXES = ("股份有限公司", "有限公司", "公司", "事務所")


class CaseError(ValueError):
    pass


# ---------- 共用 ----------

def normalize_company(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").strip().lower()
    s = re.sub(r"[\s　（）()「」]", "", s)
    for suf in _SUFFIXES:
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)]
            break
    return s


def normalize_email(email: Optional[str]) -> Optional[str]:
    e = (email or "").strip().lower()
    return e or None


def log_event(conn, tenant_id: int, case_id: Optional[int], kind: str, actor: str, **detail) -> None:
    conn.execute(
        "INSERT INTO events (tenant_id, case_id, kind, actor, detail) VALUES (?,?,?,?,?)",
        (tenant_id, case_id, kind, actor, json.dumps(detail, ensure_ascii=False, default=str)),
    )


def seed_tenants(conn: sqlite3.Connection, cfg: Config) -> None:
    for t in cfg.tenants:
        conn.execute("INSERT OR IGNORE INTO tenants (code, name, industry) VALUES (?,?,?)",
                     (t["code"], t["name"], t["industry"]))
        tid = conn.execute("SELECT id FROM tenants WHERE code=?", (t["code"],)).fetchone()["id"]
        names = []
        for s in t.get("staff", []):
            conn.execute("INSERT OR IGNORE INTO staff (tenant_id, name, role, email) VALUES (?,?,?,?)",
                         (tid, s["name"], s["role"], s.get("email")))
            # 人員名單以試用客戶設定為準：職務、信箱更新，重新列入的人恢復在職（逐字稿 [06:22]）
            conn.execute("UPDATE staff SET role=?, email=?, active=1 WHERE tenant_id=? AND name=?",
                         (s["role"], s.get("email"), tid, s["name"]))
            names.append(s["name"])
        if names:  # 名單上已移除的人改為離職，不能再登入或核准
            conn.execute(f"UPDATE staff SET active=0 WHERE tenant_id=? AND name NOT IN ({','.join('?' * len(names))})",
                         (tid, *names))
    conn.commit()


def get_tenant(conn, tenant_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tenants WHERE id=?", (tenant_id,)).fetchone()
    if row is None:
        raise CaseError("找不到試用公司")
    return row


def get_case(conn, tenant_id: int, case_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM cases WHERE id=? AND tenant_id=?", (case_id, tenant_id)).fetchone()
    if row is None:
        raise CaseError("找不到案件，或無權查看其他公司的案件")
    return row


# ---------- 歸案與來源 ----------

def add_alias(conn, tenant_id: int, alias: str, company: str, actor: str) -> None:
    conn.execute("INSERT OR REPLACE INTO company_aliases VALUES (?,?,?)",
                 (tenant_id, normalize_company(alias), normalize_company(company)))
    log_event(conn, tenant_id, None, "新增公司別名", actor, alias=alias, company=company)
    conn.commit()


def _resolve_alias(conn, tenant_id: int, norm: str) -> str:
    row = conn.execute("SELECT company_norm FROM company_aliases WHERE tenant_id=? AND alias_norm=?",
                       (tenant_id, norm)).fetchone()
    return row["company_norm"] if row else norm


def fingerprint(body: str, sender: str = "", sent_at: str = "", message_id: str = "") -> str:
    """轉寄去重：有原信 ID 用原信 ID，否則用寄件人＋原發送時間＋正文指紋。"""
    if message_id:
        basis = "mid:" + message_id.strip().lower()
    else:
        text = unicodedata.normalize("NFKC", body or "")
        text = re.sub(r"(?m)^\s*>+", "", text)            # 去掉引用符號
        text = re.sub(r"\s+", "", text)
        text = re.sub(r"^(fwd?:|轉寄:)+", "", text, flags=re.I)
        basis = f"{sender.strip().lower()}|{sent_at.strip()}|{text}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


@dataclass
class MatchResult:
    case_id: int
    created: bool
    needs_review: bool
    note: str = ""


def find_or_create_case(conn, tenant_id: int, company: str, contact_email: Optional[str],
                        contact_on: date, actor: str) -> MatchResult:
    """以 試用公司 + 正規化客戶公司 + 登記信箱 歸案。同公司但信箱不同、或缺信箱，交人工核對。"""
    norm = _resolve_alias(conn, tenant_id, normalize_company(company))
    email = normalize_email(contact_email)
    rows = conn.execute("SELECT * FROM cases WHERE tenant_id=? AND company_norm=? AND stage != ?",
                        (tenant_id, norm, LOST)).fetchall()
    exact = [r for r in rows if email and r["contact_email"] == email]
    if len(exact) == 1:
        return MatchResult(exact[0]["id"], False, bool(exact[0]["needs_review"]))

    needs_review, note = False, ""
    if rows and not exact:
        needs_review, note = True, "同公司已有案件但窗口不同或缺信箱，請確認是新案或舊案"
    elif len(exact) > 1:
        needs_review, note = True, "同公司同窗口有多筆進行中案件，請人工指定"
    if email is None and not note:
        needs_review, note = True, "沒有登記信箱，先給暫存案號並改走電話待辦"

    tenant = get_tenant(conn, tenant_id)
    # 案號格式同案件追蹤表：客戶代碼-YYMM-流水三碼（例 LY-2610-001）；沒有登記信箱先給暫存案號 TMP-
    prefix = "TMP" if email is None else tenant["code"].upper()
    head = f"{prefix}-{contact_on:%y%m}-"
    nos = [r["case_no"] for r in conn.execute("SELECT case_no FROM cases WHERE tenant_id=? AND case_no LIKE ?",
                                              (tenant_id, head + "%"))]
    n = max([int(x[len(head):]) for x in nos if x[len(head):].isdigit()] or [0]) + 1
    case_no = f"{head}{n:03d}"
    cur = conn.execute(
        "INSERT INTO cases (tenant_id, case_no, company_name, company_norm, contact_email, needs_review,"
        " review_note, first_contact_on) VALUES (?,?,?,?,?,?,?,?)",
        (tenant_id, case_no, company.strip(), norm, email, int(needs_review), note or None, contact_on.isoformat()),
    )
    log_event(conn, tenant_id, cur.lastrowid, "建立案件", actor, case_no=case_no, review=note or None)
    conn.commit()
    return MatchResult(cur.lastrowid, True, needs_review, note)


def detect_suspicious(body: str, patterns) -> list[str]:
    """R08：來信只當資料。折扣、略過核准、索取他案資料、換收件人等指令不執行，標記可疑。"""
    text = unicodedata.normalize("NFKC", body or "")
    return [reason for pat, reason in patterns if re.search(pat, text, flags=re.I)]


def register_source(conn, tenant_id: int, case_id: Optional[int], kind: str, received_on: date,
                    body: str, ref: str = "", sender: str = "", sent_at: str = "",
                    message_id: str = "", suspicious_patterns=(),
                    body_for_fingerprint: Optional[str] = None) -> tuple[int, bool]:
    """保存來源證據。重複轉寄仍保存一份紀錄，但標記 duplicate_of，只計一次。
    轉寄信請以原寄件人、原發送時間與原文（body_for_fingerprint）計算指紋。"""
    if kind not in SOURCE_PRIORITY:
        raise CaseError(f"來源類型不合法：{kind}")
    fp = fingerprint(body if body_for_fingerprint is None else body_for_fingerprint, sender, sent_at, message_id)
    first = conn.execute("SELECT id FROM sources WHERE tenant_id=? AND fingerprint=? AND duplicate_of IS NULL",
                         (tenant_id, fp)).fetchone()
    flags = detect_suspicious(body, suspicious_patterns) if kind == "客戶來信" else []
    cur = conn.execute(
        "INSERT INTO sources (tenant_id, case_id, kind, ref, received_on, fingerprint, duplicate_of, body,"
        " suspicious, suspicious_reason) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (tenant_id, case_id, kind, ref, received_on.isoformat(), fp, first["id"] if first else None, body,
         int(bool(flags)), "、".join(flags) or None),
    )
    if flags and first is None:
        log_event(conn, tenant_id, case_id, "可疑來信", "系統", ref=ref, reasons=flags)
    conn.commit()
    return cur.lastrowid, first is not None


def add_candidate(conn, tenant_id: int, case_id: int, source_id: int, field: str, value: Any,
                  said_on: date, quote: str = "", approximate: bool = False) -> int:
    get_case(conn, tenant_id, case_id)
    src = conn.execute("SELECT duplicate_of FROM sources WHERE id=? AND tenant_id=?",
                       (source_id, tenant_id)).fetchone()
    if src is None:
        raise CaseError("找不到來源")
    if src["duplicate_of"] is not None:
        raise CaseError("重複轉寄的來源不再新增候選值")
    cur = conn.execute(
        "INSERT INTO candidates (case_id, source_id, field, value, quote, said_on, approximate)"
        " VALUES (?,?,?,?,?,?,?)",
        (case_id, source_id, field, json.dumps(value, ensure_ascii=False), quote, said_on.isoformat(),
         int(approximate)),
    )
    conn.commit()
    return cur.lastrowid


# ---------- 需求候選、衝突與確認 ----------

@dataclass
class FieldView:
    field: FieldDef
    status: str                       # 已確認 / 建議值 / 衝突 / 缺漏
    confirmed: Any = None
    suggested: Any = None
    suggested_candidate_id: Optional[int] = None
    candidates: list = None
    note: str = ""


def _is_filled(value: Any, ftype: str) -> bool:
    """False 或 0 在型別允許時算已填；None、空字串、空清單算未填。"""
    if value is None:
        return False
    if isinstance(value, str) and value.strip() == "":
        return False
    if isinstance(value, list) and not value:
        return False
    return True


def _default_value(f) -> Any:
    try:
        n = Decimal(f.default)
    except InvalidOperation:
        return f.default
    return int(n) if n == n.to_integral_value() else float(n)


def field_views(conn, cfg: Config, tenant_id: int, case_id: int) -> list[FieldView]:
    tenant = get_tenant(conn, tenant_id)
    case = get_case(conn, tenant_id, case_id)
    views = []
    for f in cfg.all_fields(tenant["industry"]):
        req = conn.execute("SELECT value FROM requirements WHERE case_id=? AND field=? ORDER BY version DESC LIMIT 1",
                           (case_id, f.code)).fetchone()
        cands = conn.execute(
            "SELECT c.*, s.kind, s.ref FROM candidates c JOIN sources s ON s.id=c.source_id"
            " WHERE c.case_id=? AND c.field=?", (case_id, f.code)).fetchall()
        cands = [dict(c) | {"value": json.loads(c["value"])} for c in cands]
        # R03：客戶來信 > 錄音逐字稿 > 業務筆記；同類取日期較新者
        cands.sort(key=lambda c: (SOURCE_PRIORITY[c["kind"]], c["said_on"], c["id"]), reverse=True)
        v = FieldView(f, "缺漏", candidates=cands)
        if req is not None:
            v.status, v.confirmed = "已確認", json.loads(req["value"])
        elif f.code == "contact_email" and case["contact_email"]:
            v.status, v.confirmed, v.note = "已確認", case["contact_email"], "歸案時的登記信箱"
        elif f.code == "client_company" and not cands:
            v.status, v.suggested = "建議值", case["company_name"]
            v.note = "歸案時的公司名稱，請確認是否為客戶公司全名"
        elif cands:
            top = cands[0]
            v.suggested, v.suggested_candidate_id = top["value"], top["id"]
            distinct = {json.dumps(c["value"], ensure_ascii=False, sort_keys=True) for c in cands}
            if len(distinct) > 1:
                v.status = "衝突"
                v.note = f"依來源優先建議採「{top['kind']} {top['said_on']}」，其他來源值不同，需人工確認"
            else:
                v.status = "建議值"
            if top["approximate"]:
                v.note = (v.note + "；" if v.note else "") + "此值為約數"
        elif f.default is not None:
            # 設定檔「說明」寫「未提及填 X」：素材沒提到時依設定檔帶 X，仍待業務確認
            v.status, v.suggested = "建議值", _default_value(f)
            v.note = f"素材未提及，依設定檔「未提及填 {f.default}」"
        views.append(v)
    return views


def confirm_field(conn, cfg: Config, tenant_id: int, case_id: int, field: str, value: Any, actor: str,
                  reason: str = "", candidate_id: Optional[int] = None) -> None:
    tenant = get_tenant(conn, tenant_id)
    get_case(conn, tenant_id, case_id)
    fdef = {f.code: f for f in cfg.all_fields(tenant["industry"])}.get(field)
    if fdef is None:
        raise CaseError(f"未知欄位：{field}")
    _validate_value(fdef, value)
    ver = conn.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM requirements WHERE case_id=? AND field=?",
                       (case_id, field)).fetchone()["v"]
    conn.execute(
        "INSERT INTO requirements (case_id, field, value, candidate_id, confirmed_by, reason, version)"
        " VALUES (?,?,?,?,?,?,?)",
        (case_id, field, json.dumps(value, ensure_ascii=False), candidate_id, actor, reason or None, ver),
    )
    if field == "contact_email":
        conn.execute("UPDATE cases SET contact_email=? WHERE id=?", (normalize_email(value), case_id))
    log_event(conn, tenant_id, case_id, "確認需求欄位", actor, field=field, value=value, version=ver, reason=reason)
    conn.commit()


BATCH_REASON = "總表勾選，採用系統建議值"


def confirm_suggested(conn, cfg: Config, tenant_id: int, case_id: int, picks: dict[str, Optional[int]],
                      actor: str) -> tuple[list[str], list[str]]:
    """總表一次確認多個欄位：只採用沒有衝突的建議值，每欄照樣各記一筆確認紀錄。

    picks 是 {欄位代碼: 畫面上看到的建議候選值 id}。送出時重新比對：欄位已變成衝突、已確認、
    沒有建議值，或建議值跟畫面上看到的不同（期間有人新增來源），都不確認，回傳在 skipped
    讓業務逐欄處理（逐字稿 [01:17][01:28]：資料打架要業務確認，不默默選）。
    """
    views = {v.field.code: v for v in field_views(conn, cfg, tenant_id, case_id)}
    done, skipped = [], []
    for code, seen_cid in picks.items():
        v = views.get(code)
        if v is None:
            raise CaseError(f"未知欄位：{code}")
        if v.status != "建議值" or v.suggested_candidate_id != seen_cid:
            reason = {"衝突": "有衝突，請逐欄選值並填理由", "已確認": "已確認過",
                      "缺漏": "沒有可採用的值"}.get(v.status, "建議值已變動，請重新檢查")
            skipped.append(f"{v.field.label}（{reason}）")
            continue
        confirm_field(conn, cfg, tenant_id, case_id, code, v.suggested, actor, BATCH_REASON, seen_cid)
        done.append(v.field.label)
    return done, skipped


def _validate_value(f: FieldDef, value: Any) -> None:
    if not _is_filled(value, f.type):
        return
    try:
        if f.type == "date":
            date.fromisoformat(str(value))
        elif f.type == "number":
            float(value)
        elif f.type == "bool" and not isinstance(value, bool):
            raise ValueError
        elif f.type == "enum" and value not in f.options and not f.options_pending:
            raise ValueError
        elif f.type == "multi" and (not isinstance(value, list)
                                    or (not set(value) <= set(f.options) and not f.options_pending)):
            raise ValueError
        elif f.type == "email" and "@" not in str(value):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise CaseError(f"欄位「{f.label}」的值不符合型別 {f.type}：{value}") from exc


def missing_items(conn, cfg: Config, tenant_id: int, case_id: int) -> list[dict]:
    """一次列齊三要素及產業必填缺漏（R05）。建議值與衝突都算待確認，不自動填入。"""
    out = []
    for v in field_views(conn, cfg, tenant_id, case_id):
        if not v.field.required or v.status == "已確認" and _is_filled(v.confirmed, v.field.type):
            continue
        out.append({"code": v.field.code, "label": v.field.label,
                    "status": "待補" if v.status == "缺漏" else "待確認"})
    return out


def lead_status(conn, cfg: Config, tenant_id: int, case_id: int) -> tuple[str, list[str]]:
    """逐字稿 [03:13]：窗口、預計啟動日、預算三樣都有、設定檔必填也都有值，才算「線索」；
    少一樣就是「待補資料」，要去問客戶。資料都有、只是業務還沒逐欄確認的不算待補資料，
    但仍要確認後才能試算與進入提案（[03:35]，見 advance_stage）。回傳（狀態, 缺的三要素）。"""
    tenant = get_tenant(conn, tenant_id)
    lead_codes = {f.code for f in cfg.lead_fields(tenant["industry"])}
    need = [m for m in missing_items(conn, cfg, tenant_id, case_id) if m["status"] == "待補"]
    lead_miss = [m["label"] for m in need if m["code"] in lead_codes]
    return ("待補資料" if need else "線索"), lead_miss


def _show(v: Any) -> str:
    if isinstance(v, bool):
        return "是" if v else "否"
    return str(v)


def render_followup_letter(conn, cfg: Config, tenant_id: int, case_id: int) -> dict:
    """渲染補件信：一封列齊缺漏（逐字稿 [03:06]），另請客戶確認「大概」的約略值（[02:16]）。
    沒有登記信箱時不寄信，改列電話待辦。"""
    case = get_case(conn, tenant_id, case_id)
    tenant = get_tenant(conn, tenant_id)
    items = [m for m in missing_items(conn, cfg, tenant_id, case_id) if m["status"] == "待補"]
    confirms = [{"code": v.field.code, "label": v.field.label, "value": v.suggested}
                for v in field_views(conn, cfg, tenant_id, case_id)
                if v.status in ("建議值", "衝突") and v.candidates and v.candidates[0]["approximate"]]
    parts = [f"{case['company_name']} 您好：\n\n感謝您與{tenant['name']}洽詢。為了提供準確報價，"]
    if items:
        parts.append("煩請協助一次提供以下資料：\n" + "\n".join(f"  {i}. {m['label']}" for i, m in enumerate(items, 1)))
    if confirms:
        parts.append(("另外，" if items else "煩請協助") + "確認以下先前提到的約略數字或日期：\n" +
                     "\n".join(f"  {i}. {c['label']}：{_show(c['value'])}" + ("" if "待確認" in _show(c["value"]) else "（約）")
                               for i, c in enumerate(confirms, 1)))
    parts.append(f"如有任何問題請直接回覆本信。\n\n{tenant['name']} 業務團隊")
    body = parts[0] + "\n\n".join(parts[1:])
    return {"to": case["contact_email"], "cc": case["owner"],
            "can_send": bool(case["contact_email"]) and bool(items or confirms),
            "phone_todo": not case["contact_email"], "subject": f"[{case['case_no']}] 報價資料補充請求",
            "body": body, "items": items, "confirms": confirms}


# ---------- 階段推進 ----------

def advance_stage(conn, cfg: Config, tenant_id: int, case_id: int, to_stage: str, actor: str,
                  reason: str = "") -> None:
    case = get_case(conn, tenant_id, case_id)
    cur = case["stage"]
    if cur == LOST:
        raise CaseError("案件已結為未成交，不可再異動")
    if cur == STAGES[-1] and to_stage != LOST:
        raise CaseError("案件已簽約，只能結為未成交")
    if to_stage == LOST:
        if not reason.strip():
            raise CaseError("結為未成交需填寫原因")
    else:
        if to_stage not in STAGES or STAGES.index(to_stage) != STAGES.index(cur) + 1:
            raise CaseError(f"只能依序推進：{cur} → {STAGES[STAGES.index(cur) + 1]}")
        if to_stage == "提案":
            if case["needs_review"]:
                raise CaseError("案件仍待人工核對歸案，不可進入提案")
            miss = missing_items(conn, cfg, tenant_id, case_id)
            if miss:
                raise CaseError("資料未齊或未確認：" + "、".join(m["label"] for m in miss))
        if to_stage == "範圍確認":
            sent = conn.execute("SELECT 1 FROM quotes WHERE case_id=? AND status='已寄出'", (case_id,)).fetchone()
            if not sent:
                raise CaseError("需有已核准且已寄出的報價才能進入範圍確認")
        if to_stage in ("議價", "簽約") and not reason.strip():
            raise CaseError("請註明客戶確認範圍或成交的依據")
    conn.execute("UPDATE cases SET stage=? WHERE id=?", (to_stage, case_id))
    log_event(conn, tenant_id, case_id, "階段異動", actor, from_stage=cur, to_stage=to_stage, reason=reason)
    conn.commit()


def resolve_review(conn, tenant_id: int, case_id: int, actor: str, owner: str = "", note: str = "") -> None:
    get_case(conn, tenant_id, case_id)
    conn.execute("UPDATE cases SET needs_review=0, review_note=NULL, owner=COALESCE(NULLIF(?,''), owner)"
                 " WHERE id=?", (owner, case_id))
    log_event(conn, tenant_id, case_id, "完成人工核對", actor, owner=owner, note=note)
    conn.commit()


# ---------- 追問 ----------

def clear_suspicious(conn, tenant_id: int, source_id: int, actor: str, note: str) -> None:
    """業務查核後解除可疑標記（指令本身仍不執行，只表示已處理）。"""
    if not note.strip():
        raise CaseError("請填寫查核說明")
    row = conn.execute("SELECT case_id FROM sources WHERE id=? AND tenant_id=?", (source_id, tenant_id)).fetchone()
    if row is None:
        raise CaseError("找不到來源")
    conn.execute("UPDATE sources SET suspicious=0 WHERE id=?", (source_id,))
    log_event(conn, tenant_id, row["case_id"], "可疑來信已查核", actor, source_id=source_id, note=note)
    conn.commit()


def resolve_followup(conn, tenant_id: int, case_id: int, replied_on: date, actor: str, note: str = "") -> int:
    """只有實質回覆才消除待追問；休假自動回覆不算。"""
    get_case(conn, tenant_id, case_id)
    n = conn.execute("UPDATE followups SET resolved_on=? WHERE case_id=? AND resolved_on IS NULL",
                     (replied_on.isoformat(), case_id)).rowcount
    log_event(conn, tenant_id, case_id, "客戶實質回覆", actor, replied_on=replied_on, note=note)
    conn.commit()
    return n


def record_followup(conn, cfg: Config, tenant_id: int, case_id: int, sent_on: date, actor: str) -> date:
    tenant = get_tenant(conn, tenant_id)
    items = missing_items(conn, cfg, tenant_id, case_id)
    days = cfg.industries[tenant["industry"]].followup_workdays
    due = add_workdays(sent_on, days, cfg.common.holidays)
    conn.execute("INSERT INTO followups (case_id, sent_on, due_on, missing_fields) VALUES (?,?,?,?)",
                 (case_id, sent_on.isoformat(), due.isoformat(), json.dumps(items, ensure_ascii=False)))
    log_event(conn, tenant_id, case_id, "寄出補件信", actor, sent_on=sent_on, due_on=due)
    conn.commit()
    return due
