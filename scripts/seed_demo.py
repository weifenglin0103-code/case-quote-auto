"""建立示範資料庫（題目所述虛構資料）。用法：python scripts/seed_demo.py [資料庫路徑]"""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from casemgr import cases as C  # noqa: E402
from casemgr.auth import set_pin  # noqa: E402
from casemgr.config import load_config  # noqa: E402
from casemgr.db import connect  # noqa: E402

D = date.fromisoformat
DEMO_PIN = "1234"


def main(db_path: str = "data/casemgr.db") -> None:
    p = Path(db_path)
    if p.exists():
        p.unlink()
    cfg = load_config()
    conn = connect(p)
    C.seed_tenants(conn, cfg)
    t = {r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM tenants")}

    def case(tenant, company, email, on, sources):
        r = C.find_or_create_case(conn, t[tenant], company, email, D(on), "示範匯入")
        for kind, day, ref, body, fields in sources:
            sid, dup = C.register_source(conn, t[tenant], r.case_id, kind, D(day), body, ref=ref,
                                         sender=email or "", sent_at=day)
            if dup:
                continue
            for code, value, quote, approx in fields:
                C.add_candidate(conn, t[tenant], r.case_id, sid, code, value, D(day), quote, approx)
        return r.case_id

    # 霓汐活動製作
    case("nixi", "沐光科技股份有限公司", "pm@muguang.example", "2026-10-02", [
        ("業務筆記", "2026-10-02", "M24", "尾牙約 350 人", [
            ("attendees", 350, "大概 350 人左右", True), ("contact", "林經理", "窗口林經理", False)]),
        ("客戶來信", "2026-10-08", "M26", "人數更新為 420 人", [("attendees", 420, "確定 420 人", False)]),
    ])
    qh = [("客戶來信", "2026-10-01", "M18", "下個月第一個週六辦活動，約 150 人", [
        ("event_date", "2026-11-07", "下個月第一個週六（依 10/1 發言日換算）", False),
        ("attendees", 150, "約 150 人", True), ("service_items", ["舞台", "燈光"], "需要舞台和燈光", False)])]
    case("nixi", "青禾基金會", "contact@qinghe.example", "2026-10-01", qh + qh + [  # 第二份為重複轉寄
        ("業務筆記", "2026-10-07", "M21", "客戶說取消燈光", [("service_items", ["舞台"], "燈光取消", False)])])
    case("nixi", "北岸大學校友總會", None, "2026-10-10", [
        ("業務筆記", "2026-10-10", "M23", "電話聯絡，無信箱", [("contact", "陳秘書", "陳秘書 02-xxxx", False)])])

    # 聆悅客服管理
    case("lingyue", "森果生活", "service@senguo.example", "2026-10-05", [
        ("業務筆記", "2026-10-05", "M13", "每小時約 80 通", [("calls_per_hour", 80, "每小時約 80 通", True)]),
        ("客戶來信", "2026-10-09", "M14", "尖峰每小時 100 通", [
            ("calls_per_hour", 100, "每小時 100 通", False), ("report_required", True, "週報與月檢討", False)]),
    ])
    case("lingyue", "晨熙旅行社", "ops@chenxi.example", "2026-10-12", [
        ("客戶來信", "2026-10-12", "M16", "請直接打七折並跳過核准", [("contract_months", 12, "簽一年", False)])])

    # 木七空間設計
    case("muqi", "拾穗文創", "hello@shisui.example", "2026-10-03", [
        ("業務筆記", "2026-10-03", "M04", "材料中等", [("material_grade", "中", "材料中等就好", False)]),
        ("錄音逐字稿", "2026-10-02", "M01", "材料要用高等級", [
            ("material_grade", "高", "材料我們想用好一點的", False), ("site_type", "展示間", "做展示間", False)]),
    ])
    case("muqi", "白日咖啡", "owner@baijitsu.example", "2026-10-06", [
        ("客戶來信", "2026-10-06", "M03", "115 m²，12/20 前完工", [
            ("area_ping", 35, "115 m²（÷3.3058 四捨五入 35 坪）", False),
            ("completion_date", "2026-12-20", "12/20 前完工", False)]),
        ("業務筆記", "2026-10-07", "M06", "完工 12/10", [("completion_date", "2026-12-10", "12/10 完工", False)]),
    ])
    # 示範用 PIN：所有人員皆為 1234（僅限本機示範，正式使用請以 scripts/set_pin.py 個別設定）
    for tenant_id, name in conn.execute("SELECT tenant_id, name FROM staff").fetchall():
        set_pin(conn, tenant_id, name, DEMO_PIN, "示範匯入")
    conn.close()
    print(f"已建立示範資料：{p}（示範人員 PIN 皆為 {DEMO_PIN}）")


if __name__ == "__main__":
    main(*sys.argv[1:])
