"""管理後台「新增公司」：把新試用公司與人員寫進「試用客戶設定.xlsx」。

兩種來源都走同一條路：
- 在畫面上逐欄輸入一家公司與人員名單
- 上傳與「試用客戶設定.xlsx」同格式（客戶、人員分頁）的 Excel，一次加入多家

寫入前先合併成完整的設定檔，再交給 validate_and_save_tenants 檢查（產業設定檔存在、職務、代碼不重複），
通過才覆寫；舊檔自動備份到 config/history/。不會改動既有公司的資料。
"""
from __future__ import annotations

import io
import re
import tempfile
from pathlib import Path

from openpyxl import Workbook, load_workbook

from .config import CONFIG_DIR, load_tenants_xlsx
from .xlsx_config import validate_and_save_tenants

ROLES = ("總經理", "業務主管", "業務")
TENANT_HEADER = ("客戶代碼", "公司名稱", "產業", "產業設定檔", "信箱網域")
STAFF_HEADER = ("客戶代碼", "姓名", "職務", "信箱")
CODE_RE = re.compile(r"^[A-Z][A-Z0-9]{1,7}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DOMAIN_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def tenants_path(config_dir: Path = CONFIG_DIR) -> Path:
    return Path(config_dir) / "試用客戶設定.xlsx"


def check_new_tenant(tenant: dict, staff: list[dict], industries: dict[str, str],
                     existing: list[dict]) -> tuple[dict, list[dict]]:
    """檢查並整理一家新公司。industries：產業名稱 → 產業設定檔檔名。回傳整理後的 (tenant, staff)。"""
    code = _s(tenant.get("code")).upper()
    name = _s(tenant.get("name"))
    industry = _s(tenant.get("industry"))
    domain = _s(tenant.get("email_domain")).lower().lstrip("@")
    if not CODE_RE.match(code):
        raise ValueError(f"客戶代碼「{code or '（空白）'}」格式不對：英文大寫開頭，2 到 8 個英文大寫或數字，例如 XY")
    if not name:
        raise ValueError(f"{code} 沒有填公司名稱")
    if any(t["code"] == code for t in existing):
        raise ValueError(f"客戶代碼 {code} 已經有人使用")
    if any(t["name"] == name for t in existing):
        raise ValueError(f"公司名稱「{name}」已經存在")
    if industry not in industries:
        raise ValueError(f"{name} 的產業「{industry}」沒有產業設定檔，請先在「設定管理」上傳產業設定檔"
                         f"（目前可用：{'、'.join(industries) or '無'}）")
    if domain and not DOMAIN_RE.match(domain):
        raise ValueError(f"{name} 的信箱網域「{domain}」格式不對，例如 example.com.tw")

    people, seen = [], set()
    for s in staff:
        pname = _s(s.get("name"))
        if not pname:
            continue
        role = _s(s.get("role"))
        email = _s(s.get("email")).lower()
        if role not in ROLES:
            raise ValueError(f"{name} {pname} 的職務「{role}」不認得（{'／'.join(ROLES)}）")
        if email and not EMAIL_RE.match(email):
            raise ValueError(f"{name} {pname} 的信箱「{email}」格式不對")
        if pname in seen:
            raise ValueError(f"{name} 的人員「{pname}」重複")
        seen.add(pname)
        people.append({"name": pname, "role": role, "email": email or None})
    if not people:
        raise ValueError(f"{name} 至少要有一位人員")
    if not any(p["role"] == "業務主管" for p in people):
        raise ValueError(f"{name} 至少要有一位業務主管（核准報價需要）")
    return ({"code": code, "name": name, "industry": industry,
             "config_file": industries[industry], "email_domain": domain}, people)


def _last_row(ws, header_first: str) -> tuple[int, int]:
    """回傳 (表頭列號, 最後一列有資料的列號)。"""
    header_row = None
    last = 0
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row):
        first = _s(row[0].value)
        if header_row is None and first == header_first:
            header_row = row[0].row
        if header_row is not None and any(c.value not in (None, "") for c in row):
            last = row[0].row
    if header_row is None:
        raise ValueError(f"試用客戶設定的分頁「{ws.title}」找不到表頭「{header_first}」")
    return header_row, last


def merge_into_workbook(content: bytes, additions: list[tuple[dict, list[dict]]]) -> bytes:
    """把新公司與人員接在現有「客戶」「人員」分頁的最後一列之後，保留原本格式與其他內容。"""
    wb = load_workbook(io.BytesIO(content))
    ws_t, ws_s = wb["客戶"], wb["人員"]
    _, last_t = _last_row(ws_t, "客戶代碼")
    _, last_s = _last_row(ws_s, "客戶代碼")
    for tenant, staff in additions:
        last_t += 1
        for col, v in enumerate((tenant["code"], tenant["name"], tenant["industry"],
                                 tenant["config_file"], tenant["email_domain"] or None), start=1):
            ws_t.cell(row=last_t, column=col, value=v)
        for p in staff:
            last_s += 1
            for col, v in enumerate((tenant["code"], p["name"], p["role"], p["email"]), start=1):
                ws_s.cell(row=last_s, column=col, value=v)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def read_import(content: bytes) -> list[tuple[dict, list[dict]]]:
    """讀上傳的匯入檔（與試用客戶設定同格式：客戶、人員分頁），回傳未檢查的 (tenant, staff) 清單。"""
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "匯入.xlsx"
        p.write_bytes(content)
        try:
            rows = load_tenants_xlsx(p)
        except KeyError as exc:
            raise ValueError(f"匯入檔缺少分頁或欄位：{exc}（請用「下載匯入範本」的格式）") from exc
        except Exception as exc:  # noqa: BLE001 - 壞檔、非 xlsx
            raise ValueError(f"讀不到匯入檔：{exc}") from exc
    if not rows:
        raise ValueError("匯入檔的「客戶」分頁沒有任何公司")
    return [({k: t[k] for k in ("code", "name", "industry", "email_domain")}, t["staff"]) for t in rows]


def add_tenants(entries: list[tuple[dict, list[dict]]], industries: dict[str, str],
                config_dir: Path = CONFIG_DIR) -> tuple[list[dict], Path]:
    """檢查全部通過才一次寫入（任何一家有錯就都不寫）。回傳 (新增的公司, 設定檔路徑)。"""
    path = tenants_path(config_dir)
    if not path.exists():
        raise ValueError(f"找不到 {path}")
    current = path.read_bytes()
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / path.name
        p.write_bytes(current)
        existing = load_tenants_xlsx(p)
    checked = []
    for tenant, staff in entries:
        t, s = check_new_tenant(tenant, staff, industries, existing + [c[0] for c in checked])
        checked.append((t, s))
    if not checked:
        raise ValueError("沒有要新增的公司")
    merged = merge_into_workbook(current, checked)
    validate_and_save_tenants(merged, set(industries), Path(config_dir))
    return [t for t, _ in checked], path


def import_template() -> bytes:
    """匯入範本：與試用客戶設定相同的兩個分頁，附一列範例。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "客戶"
    ws.append(["新增公司匯入範本｜填好後在管理後台「公司管理」上傳；範例列請改成實際資料"])
    ws.append(list(TENANT_HEADER))
    ws.append(["XY", "範例公司", "客服委外", "", "example.com.tw"])
    ws2 = wb.create_sheet("人員")
    ws2.append(["職務只能填：總經理／業務主管／業務；每家至少一位業務主管"])
    ws2.append(list(STAFF_HEADER))
    ws2.append(["XY", "王小明", "業務主管", "wang@example.com.tw"])
    ws2.append(["XY", "李小華", "業務", "lee@example.com.tw"])
    for sheet in (ws, ws2):
        for col in "ABCDE":
            sheet.column_dimensions[col].width = 20
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ---------- 修改與停用 ----------

def _read_existing(config_dir: Path) -> tuple[bytes, list[dict]]:
    path = tenants_path(config_dir)
    if not path.exists():
        raise ValueError(f"找不到 {path}")
    content = path.read_bytes()
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / path.name
        p.write_bytes(content)
        return content, load_tenants_xlsx(p)


def _rows_of(ws, code: str) -> list[int]:
    header, last = _last_row(ws, "客戶代碼")
    return [r for r in range(header + 1, last + 1) if _s(ws.cell(row=r, column=1).value) == code]


def rewrite_tenant(content: bytes, code: str, tenant: dict | None, staff: list[dict] | None) -> bytes:
    """改寫某家公司：tenant/staff 為 None 表示從設定檔移除（停用）。其他公司的列不動。"""
    wb = load_workbook(io.BytesIO(content))
    ws_t, ws_s = wb["客戶"], wb["人員"]
    rows = _rows_of(ws_t, code)
    if not rows:
        raise ValueError(f"設定檔裡找不到客戶代碼 {code}")
    for r in reversed(_rows_of(ws_s, code)):
        ws_s.delete_rows(r)
    if tenant is None:
        for r in reversed(rows):
            ws_t.delete_rows(r)
    else:
        for col, v in enumerate((tenant["code"], tenant["name"], tenant["industry"],
                                 tenant["config_file"], tenant["email_domain"] or None), start=1):
            ws_t.cell(row=rows[0], column=col, value=v)
        _, last_s = _last_row(ws_s, "客戶代碼")
        for p in staff or []:
            last_s += 1
            for col, v in enumerate((code, p["name"], p["role"], p["email"]), start=1):
                ws_s.cell(row=last_s, column=col, value=v)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def update_tenant(code: str, tenant: dict, staff: list[dict], industries: dict[str, str],
                  config_dir: Path = CONFIG_DIR, case_count: int = 0) -> tuple[dict, Path]:
    """修改公司名稱、產業、信箱網域與人員名單。客戶代碼不能改；已有案件時不能換產業（案件欄位依產業而定）。"""
    content, existing = _read_existing(config_dir)
    old = next((t for t in existing if t["code"] == code), None)
    if old is None:
        raise ValueError(f"設定檔裡找不到客戶代碼 {code}")
    if case_count and _s(tenant.get("industry")) != old["industry"]:
        raise ValueError(f"{old['name']} 已有 {case_count} 件案件，不能更換產業（案件的需求欄位與試算依產業而定）")
    t, s = check_new_tenant({**tenant, "code": code}, staff, industries,
                            [x for x in existing if x["code"] != code])
    validate_and_save_tenants(rewrite_tenant(content, code, t, s), set(industries), Path(config_dir))
    return t, tenants_path(config_dir)


def remove_tenant(code: str, industries: dict[str, str], config_dir: Path = CONFIG_DIR) -> Path:
    """停用：從試用客戶設定移除這家公司與人員。資料庫裡的案件與紀錄保留，員工無法再登入；
    之後用相同代碼重新新增即恢復。"""
    content, existing = _read_existing(config_dir)
    if not any(t["code"] == code for t in existing):
        raise ValueError(f"設定檔裡找不到客戶代碼 {code}")
    if len(existing) == 1:
        raise ValueError("至少要保留一家試用公司")
    validate_and_save_tenants(rewrite_tenant(content, code, None, None), set(industries), Path(config_dir))
    return tenants_path(config_dir)
