"""設定或重設人員登入 PIN（以雜湊保存，不存明碼）。

用法：python scripts/set_pin.py <試用公司代碼> <人員姓名> [資料庫路徑]
例如：python scripts/set_pin.py nixi 主管B
PIN 以隱藏輸入方式讀取，不會留在命令列紀錄中。
"""
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from casemgr import cases as C  # noqa: E402
from casemgr.auth import set_pin  # noqa: E402
from casemgr.config import load_config  # noqa: E402
from casemgr.db import connect  # noqa: E402


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    code, name = sys.argv[1], sys.argv[2]
    db = sys.argv[3] if len(sys.argv) > 3 else os.environ.get("CASEMGR_DB", "data/casemgr.db")
    conn = connect(db)
    C.seed_tenants(conn, load_config())
    row = conn.execute("SELECT id FROM tenants WHERE code=?", (code,)).fetchone()
    if row is None:
        print(f"找不到試用公司代碼：{code}")
        return 1
    pin = getpass.getpass("新 PIN：")
    if pin != getpass.getpass("再輸入一次："):
        print("兩次輸入不一致")
        return 1
    try:
        set_pin(conn, row["id"], name, pin, "set_pin.py")
    except C.CaseError as e:
        print(e)
        return 1
    print(f"已設定 {code}／{name} 的 PIN")
    return 0


if __name__ == "__main__":
    sys.exit(main())
