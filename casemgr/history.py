"""D07 歷史追蹤表匯入與回放。

- 欄位對照放在 config/history_mapping.json，已對照題目的「案件追蹤表_0915-1013.xlsx」欄名。
- 追蹤表三家放在同一張表：依「試用客戶」欄只匯入目前公司的列；案號沿用「案件編號」。
- 「核准狀態」：全部核准、業務主管已核准視為已核准，未送核視為未核准；
  達總經理加簽條件（毛利率低於門檻或含稅 200 萬以上）卻只有業務主管核准，也列為歷史異常。
- 歷史紀錄保留原狀：「已寄但未送核」標為歷史異常並建立修正待辦，不改寫原資料。
- 只有寄送日、沒有報價日時，報價日標示「以寄送日代入」。
- 同案件同報價單號只計一次；週報合併系統寄送與歷史寄送時也依此去重。
"""
from __future__ import annotations

import io
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from openpyxl import load_workbook

from .cases import LOST, STAGES, CaseError, find_or_create_case, get_case, log_event
from .config import CONFIG_DIR

FIELDS = {
    "tenant": "試用客戶（三家同表時用來篩選）", "case_no": "案件編號", "status": "狀態（未成交結案）",
    "margin": "毛利率",
    "company": "客戶公司", "contact_email": "登記信箱", "owner": "負責業務", "stage": "案件階段",
    "first_contact_on": "首次接觸日", "quote_no": "報價單號", "quote_date": "報價日", "sent_on": "寄送日",
    "approval": "核准紀錄（核准人或核准日）", "price_ex_tax": "未稅金額", "price_incl_tax": "含稅金額",
    "followup_sent_on": "補件／追問寄出日", "replied_on": "客戶實質回覆日",
}
REQUIRED = ("company",)
_NO = {"", "否", "n", "no", "false", "0", "未核准", "無", "x", "-", "未送核", "待送核", "退回"}
_MANAGER_ONLY = {"業務主管已核准"}


def load_mapping(config_dir: Path = CONFIG_DIR) -> dict:
    p = config_dir / "history_mapping.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"sheet": None, "columns": {k: None for k in FIELDS}}


def save_mapping(mapping: dict, config_dir: Path = CONFIG_DIR) -> None:
    d = load_mapping(config_dir)
    d["sheet"] = mapping.get("sheet")
    d["columns"] = {k: (mapping["columns"].get(k) or None) for k in FIELDS}
    (config_dir / "history_mapping.json").write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def read_sheet(content: bytes, sheet: Optional[str] = None) -> tuple[str, list[str], list[dict]]:
    wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    header: list[str] = []
    for r in rows:  # 表頭＝第一列有兩格以上文字的列（追蹤表第 1 列是說明文字）
        if r and sum(1 for v in r if v not in (None, "")) >= 2:
            header = [str(h).strip() if h is not None else "" for h in r]
            break
    data = []
    for i, r in enumerate(rows, start=2):
        if r is None or all(v in (None, "") for v in r):
            continue
        rec = {h: v for h, v in zip(header, r) if h}
        rec["__row"] = i
        data.append(rec)
    return ws.title, [h for h in header if h], data


def _date(v: Any) -> Optional[date]:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip().replace("/", "-").replace(".", "-")
    try:
        y, m, d = (int(x) for x in s.split(" ")[0].split("-")[:3])
        return date(y, m, d)
    except (ValueError, TypeError):
        raise CaseError(f"無法辨識的日期：{v}")


def _int(v: Any) -> Optional[int]:
    if v in (None, ""):
        return None
    try:
        return int(round(float(str(v).replace(",", ""))))
    except ValueError:
        raise CaseError(f"無法辨識的金額：{v}")


def import_history(conn, tenant_id: int, content: bytes, mapping: dict, filename: str, actor: str,
                   gm_rule: Optional[tuple] = None) -> dict:
    """gm_rule＝（毛利率門檻, 含稅總價門檻），用來檢查歷史核准是否缺總經理加簽。"""
    cols = mapping.get("columns") or {}
    missing = [FIELDS[k] for k in REQUIRED if not cols.get(k)]
    if missing:
        raise CaseError("D07 欄位對照待提供：" + "、".join(missing))
    _, header, rows = read_sheet(content, mapping.get("sheet"))
    unknown = [c for c in cols.values() if c and c not in header]
    if unknown:
        raise CaseError("對照的欄名不在檔案中：" + "、".join(unknown))
    stats = {"rows": 0, "cases_created": 0, "quotes": 0, "duplicates": 0, "anomalies": 0, "followups": 0, "errors": []}

    def get(rec, key):
        c = cols.get(key)
        return rec.get(c) if c else None

    from .cases import get_tenant
    tenant = get_tenant(conn, tenant_id)
    stats["skipped_other_tenant"] = 0
    for rec in rows:
        row_no = rec["__row"]
        owner_tenant = str(get(rec, "tenant") or "").strip()
        if owner_tenant and owner_tenant not in (tenant["name"], tenant["code"]):
            stats["skipped_other_tenant"] += 1
            continue
        stats["rows"] += 1
        try:
            company = str(get(rec, "company") or "").strip()
            if not company:
                raise CaseError("缺客戶公司")
            quote_date, sent_on = _date(get(rec, "quote_date")), _date(get(rec, "sent_on"))
            contact = _date(get(rec, "first_contact_on"))
            first = contact or quote_date or sent_on
            m = find_or_create_case(conn, tenant_id, company, get(rec, "contact_email"), first or date.today(), actor)
            stats["cases_created"] += int(m.created)
            if m.created:
                upd, args = [], []
                hist_no = str(get(rec, "case_no") or "").strip()
                if hist_no and not conn.execute("SELECT 1 FROM cases WHERE tenant_id=? AND case_no=?",
                                                (tenant_id, hist_no)).fetchone():
                    upd.append("case_no=?"); args.append(hist_no)
                if not contact:
                    upd.append("first_contact_on=?"); args.append(None)
                    upd.append("needs_review=1"); upd.append("review_note=?"); args.append("歷史資料缺首次接觸日，待核對")
                owner = str(get(rec, "owner") or "").strip()
                if owner:
                    upd.append("owner=?"); args.append(owner)
                stage = str(get(rec, "stage") or "").strip()
                if "未成交" in str(get(rec, "status") or ""):
                    stage = LOST
                if stage in STAGES or stage == LOST:
                    upd.append("stage=?"); args.append(stage)
                elif stage:
                    upd.append("needs_review=1"); upd.append("review_note=?"); args.append(f"歷史階段「{stage}」無法對應，待核對")
                if upd:
                    conn.execute(f"UPDATE cases SET {', '.join(upd)} WHERE id=?", (*args, m.case_id))
            quote_no = str(get(rec, "quote_no") or "").strip()
            if quote_no or sent_on or quote_date:
                approval_raw = get(rec, "approval")
                approval = "" if approval_raw is None else str(approval_raw).strip()
                approved = int(approval.lower() not in _NO)
                anomaly = "已寄但未送核（歷史先寄後核）" if sent_on and not approved else None
                price = _int(get(rec, "price_ex_tax"))
                margin_raw = get(rec, "margin")
                if approved and approval in _MANAGER_ONLY and gm_rule is not None:
                    gm_below, gm_total = gm_rule
                    need_gm = ((margin_raw not in (None, "") and float(margin_raw) < float(gm_below)) or
                               (price is not None and round(price * 1.05) >= gm_total))
                    if need_gm:
                        anomaly = "達總經理加簽條件，但只有業務主管核准"
                basis = "報價日" if quote_date else ("以寄送日代入" if sent_on else None)
                try:
                    conn.execute(
                        "INSERT INTO history_quotes (tenant_id, case_id, quote_no, quote_date, quote_date_basis, sent_on,"
                        " approval, approved, price_ex_tax, price_incl_tax, anomaly, source_file, source_row)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (tenant_id, m.case_id, quote_no or f"(第{row_no}列)", (quote_date or sent_on).isoformat() if (quote_date or sent_on) else None,
                         basis, sent_on.isoformat() if sent_on else None, approval or None, approved,
                         _int(get(rec, "price_ex_tax")), _int(get(rec, "price_incl_tax")), anomaly, filename, row_no))
                    stats["quotes"] += 1
                    stats["anomalies"] += int(bool(anomaly))
                    if anomaly:
                        log_event(conn, tenant_id, m.case_id, "歷史異常", actor, quote_no=quote_no, anomaly=anomaly)
                except Exception as exc:  # noqa: BLE001
                    if "UNIQUE" in str(exc):
                        stats["duplicates"] += 1
                    else:
                        raise
            fsent = _date(get(rec, "followup_sent_on"))
            if fsent:
                replied = _date(get(rec, "replied_on"))
                exists = conn.execute("SELECT 1 FROM followups WHERE case_id=? AND sent_on=?",
                                      (m.case_id, fsent.isoformat())).fetchone()
                if not exists:
                    conn.execute("INSERT INTO followups (case_id, sent_on, due_on, missing_fields, resolved_on)"
                                 " VALUES (?,?,?,?,?)", (m.case_id, fsent.isoformat(), fsent.isoformat(),
                                                         json.dumps([{"label": "追蹤表未列缺漏明細"}], ensure_ascii=False),
                                                         replied.isoformat() if replied else None))
                    stats["followups"] += 1
        except CaseError as exc:
            stats["errors"].append(f"第 {row_no} 列：{exc}")
    log_event(conn, tenant_id, None, "匯入歷史追蹤表", actor, file=filename,
              **{k: v for k, v in stats.items() if k != "errors"}, errors=len(stats["errors"]))
    conn.commit()
    return stats


def mark_anomaly_fixed(conn, tenant_id: int, history_id: int, actor: str, note: str) -> None:
    """歷史異常保留原狀，只記錄已處理。"""
    if not note.strip():
        raise CaseError("請填寫處理說明")
    row = conn.execute("SELECT * FROM history_quotes WHERE id=? AND tenant_id=?", (history_id, tenant_id)).fetchone()
    if row is None:
        raise CaseError("找不到歷史紀錄")
    get_case(conn, tenant_id, row["case_id"])
    conn.execute("UPDATE history_quotes SET fixed_on=? WHERE id=?", (date.today().isoformat(), history_id))
    log_event(conn, tenant_id, row["case_id"], "歷史異常已處理", actor, quote_no=row["quote_no"], note=note)
    conn.commit()
