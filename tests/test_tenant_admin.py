"""管理後台「新增公司」：逐筆輸入與 Excel 匯入都寫進試用客戶設定.xlsx，檢查失敗就完全不寫。"""
import shutil

import pytest

from casemgr import cases as C
from casemgr import tenant_admin as T
from casemgr.config import CONFIG_DIR, load_config
from casemgr.db import connect

CFG = load_config()
INDUSTRIES = {name: ind.source_file for name, ind in CFG.industries.items()}
STAFF = [{"name": "王主管", "role": "業務主管", "email": "boss@xy.example.com"},
         {"name": "李業務", "role": "業務", "email": ""}]


@pytest.fixture
def cfg_dir(tmp_path):
    d = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, d)
    return d


def _new(code="XY", name="新測試公司", industry="客服委外", domain="xy.example.com", staff=None):
    return ({"code": code, "name": name, "industry": industry, "email_domain": domain}, staff or STAFF)


def test_add_tenant_writes_xlsx_and_seeds_db(cfg_dir):
    before = (cfg_dir / "試用客戶設定.xlsx").read_bytes()
    added, path = T.add_tenants([_new(code="xy")], INDUSTRIES, cfg_dir)
    assert added[0]["code"] == "XY" and added[0]["config_file"] == "產業設定_客服委外.xlsx"
    cfg = load_config(cfg_dir)
    assert [t["code"] for t in cfg.tenants] == ["LY", "NX", "MQ", "XY"]
    xy = cfg.tenants[-1]
    assert [s["name"] for s in xy["staff"]] == ["王主管", "李業務"]
    assert xy["staff"][1]["email"] is None
    # 原本三家的人員不受影響
    assert [len(t["staff"]) for t in cfg.tenants[:3]] == [len(t["staff"]) for t in CFG.tenants]
    # 舊版備份
    backups = list((cfg_dir / "history").glob("試用客戶設定-*.xlsx"))
    assert backups and backups[0].read_bytes() == before
    conn = connect(":memory:")
    C.seed_tenants(conn, cfg)
    assert conn.execute("SELECT COUNT(*) FROM staff s JOIN tenants t ON t.id=s.tenant_id WHERE t.code='XY'"
                        ).fetchone()[0] == 2


@pytest.mark.parametrize("entry, message", [
    (_new(code="LY"), "已經有人使用"),
    (_new(name="聆悅客服管理"), "已經存在"),
    (_new(code="1A"), "格式不對"),
    (_new(industry="印刷"), "沒有產業設定檔"),
    (_new(domain="not a domain"), "信箱網域"),
    (_new(staff=[{"name": "只有業務", "role": "業務", "email": ""}]), "業務主管"),
    (_new(staff=[{"name": "甲", "role": "老闆", "email": ""}]), "職務"),
    (_new(staff=[{"name": "甲", "role": "業務主管", "email": "bad"}]), "信箱"),
])
def test_invalid_entries_write_nothing(cfg_dir, entry, message):
    before = (cfg_dir / "試用客戶設定.xlsx").read_bytes()
    with pytest.raises(ValueError, match=message):
        T.add_tenants([entry], INDUSTRIES, cfg_dir)
    assert (cfg_dir / "試用客戶設定.xlsx").read_bytes() == before


def test_import_template_round_trip(cfg_dir):
    entries = T.read_import(T.import_template())
    assert entries[0][0]["code"] == "XY" and len(entries[0][1]) == 2
    T.add_tenants(entries, INDUSTRIES, cfg_dir)
    assert "XY" in [t["code"] for t in load_config(cfg_dir).tenants]


def test_import_is_all_or_nothing(cfg_dir):
    before = (cfg_dir / "試用客戶設定.xlsx").read_bytes()
    with pytest.raises(ValueError, match="已經有人使用"):
        T.add_tenants([_new(code="AB", name="甲公司"), _new(code="AB", name="乙公司")], INDUSTRIES, cfg_dir)
    assert (cfg_dir / "試用客戶設定.xlsx").read_bytes() == before


def test_read_import_rejects_wrong_format():
    with pytest.raises(ValueError):
        T.read_import(b"not an xlsx")
