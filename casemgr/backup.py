"""備份與還原：資料庫（SQLite 線上備份，不需停機）＋ config/ 設定，打包成一個 zip。

還原前會先把目前的資料庫與設定再備份一次，避免還原錯檔時無法回頭。
"""
from __future__ import annotations

import io
import json
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from .config import CONFIG_DIR

MANIFEST = "manifest.json"


def make_backup(db_path: str | Path, config_dir: Path = CONFIG_DIR) -> bytes:
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"找不到資料庫：{db_path}")
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / "casemgr.db"
        src = sqlite3.connect(str(db_path))
        dst = sqlite3.connect(str(snap))
        with dst:
            src.backup(dst)
        src.close(); dst.close()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(snap, "casemgr.db")
            files = []
            for p in sorted(list(config_dir.rglob("*.json")) + list(config_dir.rglob("*.xlsx"))):
                if p.name.startswith("~$"):
                    continue
                arc = "config/" + p.relative_to(config_dir).as_posix()
                z.write(p, arc)
                files.append(arc)
            z.writestr(MANIFEST, json.dumps({"created_at": datetime.now().isoformat(timespec="seconds"),
                                             "db": "casemgr.db", "config_files": files}, ensure_ascii=False, indent=2))
    return buf.getvalue()


def restore_backup(content: bytes, db_path: str | Path, config_dir: Path = CONFIG_DIR,
                   safety_dir: str | Path = "data/backups") -> Path:
    """還原資料庫與設定。回傳還原前自動建立的安全備份路徑。"""
    db_path, safety_dir = Path(db_path), Path(safety_dir)
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        names = set(z.namelist())
        if MANIFEST not in names or "casemgr.db" not in names:
            raise ValueError("不是本系統的備份檔（缺 manifest.json 或 casemgr.db）")
        for n in names:
            if n.startswith("/") or ".." in Path(n).parts:
                raise ValueError(f"備份檔內有不安全的路徑：{n}")
        with tempfile.TemporaryDirectory() as tmp:
            z.extract("casemgr.db", tmp)
            check = sqlite3.connect(str(Path(tmp) / "casemgr.db"))
            ok = check.execute("PRAGMA integrity_check").fetchone()[0]
            check.close()
            if ok != "ok":
                raise ValueError(f"備份內的資料庫檢查失敗：{ok}")
            safety_dir.mkdir(parents=True, exist_ok=True)
            safety = safety_dir / f"before-restore-{datetime.now():%Y%m%d-%H%M%S}.zip"
            if db_path.exists():
                safety.write_bytes(make_backup(db_path, config_dir))
            db_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(tmp) / "casemgr.db", db_path)
        for n in names:
            if n.startswith("config/") and n.endswith((".json", ".xlsx")):
                target = config_dir / Path(n).relative_to("config")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(n))
    return safety
