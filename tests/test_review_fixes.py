"""獨立檢查後的修正：資料完整度、設定檔上傳防呆、備份含 xlsx、人員名單同步、客戶已回覆待辦。"""
import io
import shutil
import zipfile
from datetime import date
from pathlib import Path

import pytest
from openpyxl import load_workbook

from casemgr import cases as C
from casemgr.backup import make_backup
from casemgr.config import CONFIG_DIR, load_config
from casemgr.db import connect
from casemgr.history import import_history, load_mapping
from casemgr.report import todo_items
from casemgr.xlsx_config import validate_and_save, validate_and_save_tenants

SRC = Path(__file__).resolve().parent / "fixtures" / "source"
CFG = load_config()


@pytest.fixture
def cfg_dir(tmp_path):
    d = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, d)
    return d


def _xlsx(path, industry=None, edit=None):
    wb = load_workbook(path)
    if industry:
        for row in wb["說明"].iter_rows():
            for c in row:
                if c.value and str(c.value).startswith("產業設定｜"):
                    c.value = f"產業設定｜{industry}"
    if edit:
        edit(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_lead_status_counts_only_missing_data():
    """資料都有、只是還沒確認的，是線索（逐字稿 [03:13]）；但仍不能進入提案（[03:35]）。"""
    conn = connect(":memory:")
    C.seed_tenants(conn, CFG)
    tid = conn.execute("SELECT id FROM tenants WHERE code='NX'").fetchone()["id"]
    cid = C.find_or_create_case(conn, tid, "沐光科技", "ma.hy@muguang-tech.example.com", date(2026, 10, 12), "x").case_id
    sid, _ = C.register_source(conn, tid, cid, "錄音逐字稿", date(2026, 10, 12), "錄音")
    vals = {"client_company": "沐光科技股份有限公司", "contact_name": "馬欣怡", "start_date": "2027-01-22",
            "budget": 260000, "event_name": "尾牙", "venue": "信義會館三樓宴會廳", "guests": 420,
            "outdoor": False, "need_stage": True, "need_sound": True, "need_light": True}
    for k, v in vals.items():
        C.add_candidate(conn, tid, cid, sid, k, v, date(2026, 10, 12))
    assert C.lead_status(conn, CFG, tid, cid) == ("線索", [])
    with pytest.raises(C.CaseError, match="未確認"):
        C.advance_stage(conn, CFG, tid, cid, "提案", "x")
    cid2 = C.find_or_create_case(conn, tid, "北辰", "a@b.example", date(2026, 10, 12), "x").case_id
    assert C.lead_status(conn, CFG, tid, cid2)[0] == "待補資料"


def test_same_industry_other_filename_rejected(cfg_dir):
    blob = _xlsx(cfg_dir / "industries" / "產業設定_活動製作.xlsx")
    with pytest.raises(ValueError, match="已經有「活動製作」"):
        validate_and_save(blob, "產業設定_活動製作_v2.xlsx", cfg_dir)
    assert not (cfg_dir / "industries" / "產業設定_活動製作_v2.xlsx").exists()
    validate_and_save(blob, "產業設定_活動製作.xlsx", cfg_dir)       # 同檔名取代可以
    load_config(cfg_dir)


def test_fourth_industry_xlsx_and_tenants_upload(cfg_dir):
    """第四產業：上傳題目格式的產業設定 XLSX，再上傳指定它的試用客戶設定，不改程式。"""
    validate_and_save(_xlsx(cfg_dir / "industries" / "產業設定_活動製作.xlsx", "展覽"), "產業設定_展覽.xlsx", cfg_dir)
    cfg = load_config(cfg_dir)

    def add_tenant(wb):
        wb["客戶"].append(["ZL", "展覽測試公司", "展覽", "產業設定_展覽.xlsx", "zl.example.com"])
        wb["人員"].append(["ZL", "測試業務", "業務", "s@zl.example.com"])
        wb["人員"].append(["ZL", "測試主管", "業務主管", "m@zl.example.com"])
    blob = _xlsx(cfg_dir / "試用客戶設定.xlsx", edit=add_tenant)
    tenants, _ = validate_and_save_tenants(blob, set(cfg.industries), cfg_dir)
    assert "ZL" in [t["code"] for t in tenants]
    cfg = load_config(cfg_dir)
    conn = connect(":memory:")
    C.seed_tenants(conn, cfg)
    assert conn.execute("SELECT industry FROM tenants WHERE code='ZL'").fetchone()[0] == "展覽"

    def bad(wb):
        wb["客戶"].append(["XX", "無設定公司", "印刷", "產業設定_印刷.xlsx", "x.example.com"])
    with pytest.raises(ValueError, match="沒有設定檔"):
        validate_and_save_tenants(_xlsx(cfg_dir / "試用客戶設定.xlsx", edit=bad), set(cfg.industries), cfg_dir)


def test_staff_list_sync_deactivates_removed(cfg_dir):
    conn = connect(":memory:")
    C.seed_tenants(conn, CFG)

    def drop(wb):
        ws = wb["人員"]
        for row in ws.iter_rows(min_row=1):
            if row[1].value == "江映彤":
                ws.delete_rows(row[0].row)
                break
    validate_and_save_tenants(_xlsx(cfg_dir / "試用客戶設定.xlsx", edit=drop), set(CFG.industries), cfg_dir)
    C.seed_tenants(conn, load_config(cfg_dir))
    assert conn.execute("SELECT active FROM staff WHERE name='江映彤'").fetchone()[0] == 0
    assert conn.execute("SELECT active FROM staff WHERE name='吳昱辰'").fetchone()[0] == 1


def test_backup_includes_xlsx_settings(tmp_path):
    db = tmp_path / "x.db"
    connect(db).close()
    names = zipfile.ZipFile(io.BytesIO(make_backup(db))).namelist()
    assert "config/試用客戶設定.xlsx" in names
    assert "config/industries/產業設定_活動製作.xlsx" in names


def test_replied_but_not_updated_todo():
    """追蹤表：澄心瑜珈「客戶 10/7 已回覆，業務尚未更新」要列入業務待辦。"""
    conn = connect(":memory:")
    C.seed_tenants(conn, CFG)
    tid = conn.execute("SELECT id FROM tenants WHERE code='MQ'").fetchone()["id"]
    import_history(conn, tid, (SRC / "案件追蹤表_0915-1013.xlsx").read_bytes(), load_mapping(), "t.xlsx", "x",
                   (CFG.common.gm_margin_below, CFG.common.gm_total_incl_tax_at_least))
    todo = [t for t in todo_items(conn, CFG, tid, date(2026, 10, 14)) if t["事件"] == "更新需求單"]
    assert [t["客戶"] for t in todo] == ["澄心瑜珈"]
    assert "10-07 已回覆" in todo[0]["原因"]
