"""題目回放：以 2026/10/14 為「今天」，用題目素材產出交付結果。

做的事（每一步都用系統本身的功能，與在畫面上操作相同）：
1. 三家各匯入案件追蹤表（歷史案件、歷史報價、追問）與訪談素材 zip（雜信隔離、轉寄去重）
2. 匯入業務擷取的候選值檔 replay/新案候選_1014.json（每個值附原句）：系統把素材歸到 12 筆新案、
   依來源優先排序、標出衝突與約數、列缺漏（欄位擷取是人工，比對與整理由系統做）
3. 產出「新案整理結果.xlsx」：每案每欄的建議值、衝突、約數、缺漏、來源與原句；以及用建議值算的試算草稿
4. 資料不足且有登記信箱的案子寄出補件信（預設 dryrun 存 .eml；設定 MAIL_MODE=test 等環境變數即實際寄到自己的測試信箱）
5. 產出並寄出 10/8–10/14 主管週報

不做的事：候選值不會自動「確認」，報價不會自動建立或核准。這些是逐字稿要求的人工確認點（[03:35][05:40]），
請在系統畫面由業務確認、主管核准後再寄報價單。

用法：
    python scripts/replay_1014.py                       # 輸出到 replay/output/
    python scripts/replay_1014.py --out D:/交付/1014     # 指定輸出資料夾
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from openpyxl import Workbook  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402

from casemgr import cases as C  # noqa: E402
from casemgr.config import load_config  # noqa: E402
from casemgr.costing import compute_items  # noqa: E402
from casemgr.db import connect  # noqa: E402
from casemgr.history import import_history, load_mapping  # noqa: E402
from casemgr.extraction import import_candidates  # noqa: E402
from casemgr.ingest import ingest_zip, unassigned_sources  # noqa: E402
from casemgr.mailer import MailSettings  # noqa: E402
from casemgr.pricing import PricingError, budget_position, calculate_quote, required_approvals  # noqa: E402
from casemgr.report import render_report_html, send_weekly_report, weekly_report  # noqa: E402
from casemgr.workflow import send_followup  # noqa: E402

TODAY = date(2026, 10, 14)
SRC = ROOT / "tests" / "fixtures" / "source"
ACTOR = "回放腳本"


def _show(v):
    if isinstance(v, bool):
        return "是" if v else "否"
    return "" if v is None else str(v)


def build(out: Path, zip_path: Path, tracking_path: Path, candidates_path: Path) -> dict:
    if out.exists():
        shutil.rmtree(out)
    (out / "補件信").mkdir(parents=True)
    (out / "週報").mkdir()
    cfg = load_config()
    conn = connect(str(out / "replay.db"))
    C.seed_tenants(conn, cfg)
    mode = os.environ.get("MAIL_MODE", "dryrun")
    os.environ.setdefault("MAIL_OUTBOX_DIR", str(out / ("信件預覽_未寄出" if mode == "dryrun" else "寄出信件")))
    mail = MailSettings.from_env()
    plan = json.loads(candidates_path.read_text(encoding="utf-8"))["tenants"]
    zipped, tracking = zip_path.read_bytes(), tracking_path.read_bytes()
    summary = {"tenants": {}, "mail_mode": mail.mode}

    wb = Workbook()
    ws_sum = wb.active
    ws_sum.title = "總覽"
    ws_sum.append(["試用公司", "案號", "客戶", "負責業務", "資料完整度", "待補（客戶要提供）", "待業務確認／判斷",
                   "約數待客戶確認", "試算草稿（未稅建議／底價／含稅）", "預算位置", "所需核准（草稿）", "下一步"])

    for t in conn.execute("SELECT * FROM tenants ORDER BY id").fetchall():
        tid, code = t["id"], t["code"]
        ind = cfg.industries[t["industry"]]
        hist = import_history(conn, tid, tracking, load_mapping(), tracking_path.name, ACTOR,
                              (cfg.common.gm_margin_below, cfg.common.gm_total_incl_tax_at_least))
        files = ingest_zip(conn, cfg, tid, zipped, ACTOR, base_date=TODAY)
        ws = wb.create_sheet(t["name"])
        ws.append(["案號", "客戶", "欄位", "必填", "狀態", "建議值", "約數", "來源", "來源日期", "原句", "其他來源的值", "說明"])
        tsum = {"history": hist, "files": files, "cases": [], "letters": []}

        for r_ in import_candidates(conn, cfg, tid, plan.get(code, []), ACTOR):
            cid = r_["case_id"]
            case = C.get_case(conn, tid, cid)
            views = C.field_views(conn, cfg, tid, cid)
            for v in views:
                top = v.candidates[0] if v.candidates else None
                others = "；".join(f"{_show(c['value'])}（{c['kind']} {c['said_on']}）" for c in v.candidates[1:]
                                  if c["value"] != (top or {}).get("value"))
                value = v.confirmed if v.status == "已確認" else v.suggested
                ws.append([case["case_no"], case["company_name"], v.field.label, "是" if v.field.required else "",
                           v.status, _show(value), "約" if top and top["approximate"] else "",
                           f"{top['kind']} {Path(top['ref']).name}" if top else "", top["said_on"] if top else "",
                           top["quote"] if top else "", others, v.note])
                fill = {"衝突": "FBEBEB", "缺漏": "F9EEDA"}.get(v.status)
                if fill and (v.field.required or v.status == "衝突"):
                    for cell in ws[ws.max_row]:
                        cell.fill = PatternFill("solid", fgColor=fill)
            miss = C.missing_items(conn, cfg, tid, cid)
            need = [m_["label"] for m_ in miss if m_["status"] == "待補"]
            judge = [v.field.label + ("（衝突）" if v.status == "衝突" else "") for v in views
                     if v.field.required and v.status in ("建議值", "衝突")]
            approx = [f"{v.field.label} {_show(v.suggested)}" for v in views
                      if v.status in ("建議值", "衝突") and v.candidates and v.candidates[0]["approximate"]]
            values = {v.field.code: (v.confirmed if v.status == "已確認" else v.suggested) for v in views}
            draft, position, approvals = "", "", ""
            try:
                _, items = compute_items(ind, values)
                q = calculate_quote(items, ind.mgmt_fee_rate, ind.target_margin, ind.min_margin, cfg.common.tax_rate)
                draft = f"{q.suggested_ex_tax:,}／{q.floor_ex_tax:,}／{q.total_incl_tax:,}"
                approvals = "、".join(required_approvals(q.margin, q.total_incl_tax, cfg.common.gm_margin_below,
                                                         cfg.common.gm_total_incl_tax_at_least))
                if isinstance(values.get("budget"), (int, float)):
                    label, diff = budget_position(values["budget"], q)
                    position = f"{label}（{diff:,}）"
            except PricingError as exc:
                draft = f"無法試算：{str(exc).replace('依設定計算失敗：', '')}"
            status, _ = C.lead_status(conn, cfg, tid, cid)
            if not case["contact_email"]:
                nxt = "沒有登記信箱：電話補齊資料與信箱（電話待辦）"
            elif need or approx:
                nxt = "寄補件信（缺漏與約數一次列齊），等客戶回覆；同時業務確認其餘欄位"
            else:
                nxt = "業務逐欄確認後進入提案、建立報價並送主管核准"
            if case["needs_review"]:
                nxt = "先人工核對（" + (case["review_note"] or "歸案") + "）；" + nxt
            ws_sum.append([t["name"], case["case_no"], case["company_name"], case["owner"] or "", status,
                           "、".join(need), "、".join(judge), "、".join(approx), draft, position, approvals, nxt])
            tsum["cases"].append({"case_no": case["case_no"], "company": case["company_name"], "need": need,
                                  "judge": judge, "approx": approx, "draft": draft})
            letter = C.render_followup_letter(conn, cfg, tid, cid)
            if letter["can_send"]:
                res = send_followup(conn, cfg, mail, tid, cid, TODAY, ACTOR)
                (out / "補件信" / f"{case['case_no']}_{case['company_name']}.txt").write_text(
                    f"收件：{letter['to']}\n副本：負責業務 {case['owner']}\n主旨：{letter['subject']}\n\n{letter['body']}\n",
                    encoding="utf-8")
                tsum["letters"].append((case["case_no"], res["status"], res.get("due_on")))

        left = unassigned_sources(conn, tid)
        tsum["unassigned"] = [r["ref"] for r in left]
        start = TODAY - timedelta(days=6)
        r = weekly_report(conn, cfg, tid, start, TODAY)
        (out / "週報" / f"{t['name']}_週報_{start}_{TODAY}.html").write_text(render_report_html(r), encoding="utf-8")
        tsum["weekly"] = send_weekly_report(conn, cfg, mail, tid, start, TODAY, ACTOR)["status"]
        tsum["report"] = {"new": len(r["new_cases"]), "todos": len(r["todos"])}
        summary["tenants"][t["name"]] = tsum

    for sheet in wb.worksheets:
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for col in sheet.columns:
            width = max(len(str(c.value or "")) for c in col)
            sheet.column_dimensions[col[0].column_letter].width = min(max(8, width * 1.6), 60)
            for c in col:
                c.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.freeze_panes = "A2"
    wb.save(out / "新案整理結果_1014.xlsx")
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "replay" / "output"))
    ap.add_argument("--materials", default=str(SRC / "訪談素材_0915-1013.zip"))
    ap.add_argument("--tracking", default=str(SRC / "案件追蹤表_0915-1013.xlsx"))
    ap.add_argument("--candidates", default=str(ROOT / "replay" / "新案候選_1014.json"))
    a = ap.parse_args()
    s = build(Path(a.out), Path(a.materials), Path(a.tracking), Path(a.candidates))
    print(f"寄信模式：{s['mail_mode']}")
    for name, t in s["tenants"].items():
        print(f"\n=== {name} ===")
        print(f"追蹤表 {t['history']['rows']} 列、素材 {len(t['files'])} 個檔案、未歸案 {len(t['unassigned'])}")
        for c in t["cases"]:
            print(f"  {c['case_no']} {c['company']}：待補 {c['need'] or '無'}；試算草稿 {c['draft']}")
        for no, st, due in t["letters"]:
            print(f"  補件信 {no}：{st}" + (f"，追問期限 {due}" if due else "（dryrun 未寄出，未開始算追問期限）"))
        print(f"  週報：新進 {t['report']['new']} 件、待辦 {t['report']['todos']} 筆，{t['weekly']}")
    print(f"\n輸出在 {a.out}")


if __name__ == "__main__":
    main()
