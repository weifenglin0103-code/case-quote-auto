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


def test_update_tenant_changes_name_domain_and_staff(cfg_dir):
    conn = connect(":memory:")
    C.seed_tenants(conn, CFG)
    ly = CFG.tenants[0]
    staff = [{"name": s["name"], "role": s["role"], "email": s["email"]} for s in ly["staff"][:-1]]
    staff.append({"name": "新同事", "role": "業務", "email": "new@lingyue.example.com"})
    T.update_tenant("LY", {"name": "聆悅客服（改名）", "industry": ly["industry"], "email_domain": "ly.example.com"},
                    staff, INDUSTRIES, cfg_dir, case_count=3)
    cfg = load_config(cfg_dir)
    assert [t["code"] for t in cfg.tenants] == ["LY", "NX", "MQ"]          # 順序與其他公司不變
    assert cfg.tenants[0]["name"] == "聆悅客服（改名）"
    assert cfg.tenants[0]["email_domain"] == "ly.example.com"
    assert [len(t["staff"]) for t in cfg.tenants[1:]] == [len(t["staff"]) for t in CFG.tenants[1:]]
    C.seed_tenants(conn, cfg)
    assert conn.execute("SELECT name FROM tenants WHERE code='LY'").fetchone()[0] == "聆悅客服（改名）"
    removed = ly["staff"][-1]["name"]
    assert conn.execute("SELECT active FROM staff WHERE name=?", (removed,)).fetchone()[0] == 0
    assert conn.execute("SELECT active FROM staff WHERE name='新同事'").fetchone()[0] == 1


def test_update_tenant_guards(cfg_dir):
    ly = CFG.tenants[0]
    other = next(i for i in INDUSTRIES if i != ly["industry"])
    staff = ly["staff"]
    with pytest.raises(ValueError, match="不能更換產業"):
        T.update_tenant("LY", {"name": ly["name"], "industry": other, "email_domain": ""}, staff, INDUSTRIES,
                        cfg_dir, case_count=1)
    with pytest.raises(ValueError, match="已經存在"):
        T.update_tenant("LY", {"name": CFG.tenants[1]["name"], "industry": ly["industry"], "email_domain": ""},
                        staff, INDUSTRIES, cfg_dir)
    # 沒有案件時可以換產業；名稱維持自己原本的名字不算重複
    T.update_tenant("LY", {"name": ly["name"], "industry": other, "email_domain": ""}, staff, INDUSTRIES, cfg_dir)
    assert load_config(cfg_dir).tenants[0]["industry"] == other


def test_remove_and_restore_tenant(cfg_dir):
    conn = connect(":memory:")
    C.seed_tenants(conn, CFG)
    tid = conn.execute("SELECT id FROM tenants WHERE code='MQ'").fetchone()[0]
    T.remove_tenant("MQ", INDUSTRIES, cfg_dir)
    cfg = load_config(cfg_dir)
    assert [t["code"] for t in cfg.tenants] == ["LY", "NX"]
    assert all(t["code"] != "MQ" for t in cfg.tenants)
    C.seed_tenants(conn, cfg)
    assert conn.execute("SELECT id FROM tenants WHERE code='MQ'").fetchone()[0] == tid   # 資料保留
    # 用相同代碼重新新增即恢復同一家（同一個 tenant id）
    T.add_tenants([_new(code="MQ", name="木七空間設計", industry="裝潢", domain="muqi.example.com")], INDUSTRIES, cfg_dir)
    C.seed_tenants(conn, load_config(cfg_dir))
    assert conn.execute("SELECT id FROM tenants WHERE code='MQ'").fetchone()[0] == tid


def test_cannot_remove_last_tenant(cfg_dir):
    T.remove_tenant("MQ", INDUSTRIES, cfg_dir)
    T.remove_tenant("NX", INDUSTRIES, cfg_dir)
    with pytest.raises(ValueError, match="至少要保留"):
        T.remove_tenant("LY", INDUSTRIES, cfg_dir)
    with pytest.raises(ValueError, match="找不到"):
        T.remove_tenant("ZZ", INDUSTRIES, cfg_dir)
