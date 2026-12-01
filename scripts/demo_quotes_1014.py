"""展示預演：沐光科技（一般核准）與森果生活（觸及總經理加簽）的報價單。

先執行 scripts/replay_1014.py，再執行本腳本。腳本「代為操作」畫面上的人工確認點，
用來預先產出題目要求的報價單檔案與信件，並在每筆紀錄標明「展示預演」：
1. 依來源優先採用建議值，逐欄確認需求（衝突：沐光人數採客戶來信 420、森果尖峰進線採客戶來信 100）
2. 推進到提案 → 依產業設定公式試算 → 建立報價版本
3. 業務主管核准；森果含稅 ≥ 200 萬，再由總經理加簽
4. 產出客戶報價單 DOCX，並寄出（預設 dryrun 只存 .eml 預覽；設定 MAIL_MODE=test 才實際寄到測試信箱）

正式使用時，以上每一步都要由本人登入後在畫面操作（逐字稿 [03:35][05:40]）。

用法：
    python scripts/demo_quotes_1014.py                 # 讀 replay/output/replay.db，輸出到 replay/output/報價單/
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from casemgr import cases as C  # noqa: E402
from casemgr.config import load_config  # noqa: E402
from casemgr.costing import case_items, case_scope, confirmed_values, item_descriptions  # noqa: E402
from casemgr.db import connect  # noqa: E402
from casemgr.documents import build_quote_docx, customer_quote_data  # noqa: E402
from casemgr.mailer import MailSettings  # noqa: E402
from casemgr.pricing import budget_position, calculate_quote  # noqa: E402
from casemgr.quotes import approve_quote, pending_role, save_quote_version  # noqa: E402
from casemgr.workflow import send_quote  # noqa: E402

TODAY = date(2026, 10, 14)
NOTE = "展示預演（腳本代為操作；正式使用須本人登入確認）"
DEMO = [("NX", "沐光科技"), ("LY", "森果生活")]


def run(db: Path, out: Path) -> list[dict]:
    cfg = load_config()
    conn = connect(str(db))
    out.mkdir(parents=True, exist_ok=True)
    mode = os.environ.get("MAIL_MODE", "dryrun")
    os.environ.setdefault("MAIL_OUTBOX_DIR", str(out / ("信件預覽_未寄出" if mode == "dryrun" else "寄出信件")))
    mail = MailSettings.from_env()
    results = []
    for code, company in DEMO:
        t = conn.execute("SELECT * FROM tenants WHERE code=?", (code,)).fetchone()
        tid, ind = t["id"], cfg.industries[t["industry"]]
        case = conn.execute("SELECT * FROM cases WHERE tenant_id=? AND company_name=?", (tid, company)).fetchone()
        if case is None:
            raise SystemExit(f"找不到 {company}，請先執行 scripts/replay_1014.py")
        cid, owner = case["id"], case["owner"]
        staff = {r["role"]: r["name"] for r in conn.execute("SELECT name, role FROM staff WHERE tenant_id=? AND active=1", (tid,))}
        if case["stage"] == "可行性評估":
            for v in C.field_views(conn, cfg, tid, cid):
                if v.status in ("建議值", "衝突") and v.suggested is not None:
                    why = f"{NOTE}：依來源優先採用 {v.candidates[0]['kind']} {v.candidates[0]['said_on']}" if v.candidates else NOTE
                    C.confirm_field(conn, cfg, tid, cid, v.field.code, v.suggested, owner, why, v.suggested_candidate_id)
            C.advance_stage(conn, cfg, tid, cid, "提案", owner, NOTE)
        derived, items = case_items(conn, cfg, tid, cid)
        q = calculate_quote(items, ind.mgmt_fee_rate, ind.target_margin, ind.min_margin, cfg.common.tax_rate)
        inc, exc, _ = case_scope(conn, cfg, tid, cid)
        notes = item_descriptions(ind, confirmed_values(conn, cfg, tid, cid), derived)
        existing = conn.execute("SELECT id FROM quotes WHERE case_id=? AND status != '作廢' ORDER BY version DESC LIMIT 1",
                                (cid,)).fetchone()
        qid = existing["id"] if existing else save_quote_version(conn, cfg, tid, cid, q, TODAY, owner, inc, exc, notes)
        row = conn.execute("SELECT * FROM quotes WHERE id=?", (qid,)).fetchone()
        while row["status"] in ("待送核", "待加簽"):
            role = pending_role(conn, row)
            approve_quote(conn, tid, qid, staff[role], "核准", NOTE)
            row = conn.execute("SELECT * FROM quotes WHERE id=?", (qid,)).fetchone()
        data = customer_quote_data(conn, cfg, tid, qid)
        path = out / f"{data['quote_no']}_{company}.docx"
        path.write_bytes(build_quote_docx(data))
        sent = send_quote(conn, cfg, mail, tid, qid, TODAY, owner)
        budget = confirmed_values(conn, cfg, tid, cid).get("budget")
        results.append({"company": company, "quote_no": data["quote_no"], "file": path.name,
                        "suggested": q.suggested_ex_tax, "floor": q.floor_ex_tax, "total": q.total_incl_tax,
                        "margin": q.margin, "approvals": [r["approver"] + "（" + r["role"] + "）" for r in
                                                          conn.execute("SELECT * FROM approvals WHERE quote_id=?", (qid,))],
                        "budget": budget_position(budget, q) if budget is not None else None,
                        "mail": sent["status"]})
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(ROOT / "replay" / "output" / "replay.db"))
    ap.add_argument("--out", default=str(ROOT / "replay" / "output" / "報價單"))
    a = ap.parse_args()
    for r in run(Path(a.db), Path(a.out)):
        label, diff = r["budget"] or ("", 0)
        print(f"{r['company']} {r['quote_no']}：未稅建議 {r['suggested']:,}、底價 {r['floor']:,}、含稅 {r['total']:,}、"
              f"毛利率 {r['margin']:.1%}；核准 {'、'.join(r['approvals'])}；預算 {label} {diff:,}；寄送 {r['mail']}；檔案 {r['file']}")


if __name__ == "__main__":
    main()
