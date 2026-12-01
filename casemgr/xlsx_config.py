"""讀取題目提供的「產業設定_<產業>.xlsx」原生格式（試算說明 §2、§4）。

分頁：說明、需求欄位、試算參數、衍生計算、計價項目、範圍項目、提醒設定。
系統直接讀這份檔案，不把欄位、參數或公式寫死在程式裡（逐字稿 [00:16][02:43]）。
換產業時把新的產業設定檔放進 config/industries/，或在「設定管理」上傳即可。
"""
from __future__ import annotations

import io
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from .config import CONFIG_DIR, Industry, industry_from_dict

TYPE_MAP = {"文字": "text", "數字": "number", "日期": "date", "是否": "bool", "選項": "enum"}
RATE_PARAMS = {"mgmt_rate": "mgmt_fee_rate", "target_margin": "target_margin", "min_margin": "min_margin"}
REMINDERS = ("followup_workdays", "quote_valid_days", "quote_remind_days")
_DEFAULT_RE = re.compile(r"未提及填\s*([0-9]+(?:\.[0-9]+)?)")


def _s(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _table(wb, sheet: str, first_header: str) -> list[dict]:
    """找到第一欄等於 first_header 的列當表頭，回傳其下各列。"""
    if sheet not in wb.sheetnames:
        raise ValueError(f"產業設定缺少分頁「{sheet}」")
    rows = list(wb[sheet].iter_rows(values_only=True))
    for i, r in enumerate(rows):
        if r and _s(r[0]) == first_header:
            header = [_s(h) for h in r]
            out = []
            for rr in rows[i + 1:]:
                if rr is None or all(v in (None, "") for v in rr):
                    continue
                out.append({h: rr[j] if j < len(rr) else None for j, h in enumerate(header) if h})
            return out
    raise ValueError(f"分頁「{sheet}」找不到表頭「{first_header}」")


def _industry_name(wb, fallback: str) -> str:
    if "說明" in wb.sheetnames:
        for r in wb["說明"].iter_rows(values_only=True):
            m = re.match(r"^產業設定\s*[｜|]\s*(.+)$", _s(r[0] if r else ""))
            if m:
                return m.group(1).strip()
    return fallback


def parse_industry_xlsx(content: bytes, filename: str = "") -> dict:
    """把原生產業設定 XLSX 轉成 industry_from_dict 可檢查的內容。"""
    wb = load_workbook(io.BytesIO(content), data_only=False)
    fallback = re.sub(r"^產業設定_|\.xlsx$", "", Path(filename).name) if filename else "未命名產業"
    name = _industry_name(wb, fallback)

    fields = []
    for r in _table(wb, "需求欄位", "欄位代碼"):
        code = _s(r.get("欄位代碼"))
        if not code:
            continue
        raw_type = _s(r.get("型別"))
        if raw_type not in TYPE_MAP:
            raise ValueError(f"欄位 {code} 的型別「{raw_type}」不認得（可用：{'、'.join(TYPE_MAP)}）")
        ftype = TYPE_MAP[raw_type]
        options = [o.strip() for o in re.split(r"[／/]", _s(r.get("選項"))) if o.strip()] if ftype == "enum" else []
        note = _s(r.get("說明"))
        m = _DEFAULT_RE.search(note)
        fields.append({
            "code": code, "label": _s(r.get("欄位名稱")) or code, "type": ftype,
            "required": _s(r.get("必填")) == "是", "options": options,
            "unit": _s(r.get("單位")), "dimension": _s(r.get("共通維度")),
            "lead_role": _s(r.get("線索三要素")), "note": note,
            "default": m.group(1) if m else None,
            "source": f"{Path(filename).name or '產業設定'}／需求欄位",
        })

    pricing, params = {}, {}
    for r in _table(wb, "試算參數", "參數代碼"):
        code = _s(r.get("參數代碼"))
        if not code:
            continue
        if code in RATE_PARAMS:
            pricing[RATE_PARAMS[code]] = _s(r.get("數值"))
        else:
            params[code] = _s(r.get("數值"))
    for k in RATE_PARAMS.values():
        pricing.setdefault(k, None)
    pricing["source"] = f"{Path(filename).name or '產業設定'}／試算參數"

    derived = [{"code": _s(r.get("代碼")), "label": _s(r.get("名稱")), "formula": _s(r.get("公式"))}
               for r in _table(wb, "衍生計算", "代碼") if _s(r.get("代碼"))]
    items = []
    for r in _table(wb, "計價項目", "項目代碼"):
        if not _s(r.get("項目代碼")):
            continue
        formula_key = next((k for k in r if k.startswith("金額公式")), None)
        items.append({"code": _s(r.get("項目代碼")), "label": _s(r.get("項目名稱")),
                      "category": _s(r.get("類別")), "formula": _s(r.get(formula_key)) if formula_key else ""})
    scope = [{"label": _s(r.get("項目")), "condition": _s(r.get("條件")) or "1",
              "if_true": _s(r.get("條件成立時")), "if_false": _s(r.get("條件不成立時"))}
             for r in _table(wb, "範圍項目", "項目") if _s(r.get("項目"))]
    reminders = {_s(r.get("代碼")): r.get("數值") for r in _table(wb, "提醒設定", "代碼")}
    missing = [k for k in REMINDERS if reminders.get(k) in (None, "")]
    if missing:
        raise ValueError("提醒設定缺少：" + "、".join(missing))

    return {"code": name, "name": name, "source_file": Path(filename).name, "fields": fields, "pricing": pricing,
            "params": params, "derived": derived, "pricing_items": items, "scope_items": scope,
            **{k: int(reminders[k]) for k in REMINDERS}}


def load_regression(config_dir: Path = CONFIG_DIR) -> dict:
    p = config_dir / "regression.json"
    return json.loads(p.read_text(encoding="utf-8")).get("industries", {}) if p.exists() else {}


def load_industry_xlsx(path: Path, config_dir: Path = CONFIG_DIR) -> Industry:
    d = parse_industry_xlsx(path.read_bytes(), path.name)
    d["regression"] = load_regression(config_dir).get(d["name"], [])
    return industry_from_dict(d, path.name)


def validate_and_save(content: bytes, filename: str, config_dir: Path = CONFIG_DIR) -> tuple[Industry, Path]:
    """檢查通過（代碼、前序依賴、型別、率值、已知算例）才寫入 config/industries/；舊檔先備份到 history/。"""
    if not filename.lower().endswith(".xlsx"):
        raise ValueError("請上傳 .xlsx 產業設定檔")
    d = parse_industry_xlsx(content, filename)
    d["regression"] = load_regression(config_dir).get(d["name"], [])
    ind = industry_from_dict(d, filename)
    folder = config_dir / "industries"
    target = folder / Path(filename).name
    for other in sorted(folder.glob("*.xlsx")):
        if other.name == target.name or other.name.startswith("~$"):
            continue
        if _industry_name(load_workbook(other, read_only=True), other.stem) == ind.name:
            raise ValueError(f"已經有「{ind.name}」的設定檔 {other.name}。要更新請用相同檔名上傳以取代；"
                             "同一產業不能有兩份設定檔")
    if target.exists():
        hist = folder / "history"
        hist.mkdir(exist_ok=True)
        (hist / f"{target.stem}-{datetime.now():%Y%m%d-%H%M%S}.xlsx").write_bytes(target.read_bytes())
    target.write_bytes(content)
    return ind, target


def validate_and_save_tenants(content: bytes, industries: set[str], config_dir: Path = CONFIG_DIR) -> tuple[list, Path]:
    """上傳「試用客戶設定.xlsx」：讀得懂、每家的產業都有設定檔才寫入；舊檔先備份到 history/。"""
    import tempfile

    from .config import load_tenants_xlsx
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "試用客戶設定.xlsx"
        p.write_bytes(content)
        try:
            tenants = load_tenants_xlsx(p)
        except KeyError as exc:
            raise ValueError(f"試用客戶設定缺少分頁或欄位：{exc}") from exc
    if not tenants:
        raise ValueError("試用客戶設定沒有任何客戶")
    codes = [t["code"] for t in tenants]
    if len(codes) != len(set(codes)):
        raise ValueError("客戶代碼重複")
    for t in tenants:
        if t["industry"] not in industries:
            raise ValueError(f"{t['name']} 的產業「{t['industry']}」沒有設定檔，請先上傳產業設定檔")
        for s in t["staff"]:
            if s["role"] not in ("業務", "業務主管", "總經理"):
                raise ValueError(f"{t['name']} {s['name']} 的職務「{s['role']}」不認得（業務／業務主管／總經理）")
    target = config_dir / "試用客戶設定.xlsx"
    if target.exists():
        hist = config_dir / "history"
        hist.mkdir(exist_ok=True)
        (hist / f"試用客戶設定-{datetime.now():%Y%m%d-%H%M%S}.xlsx").write_bytes(target.read_bytes())
    target.write_bytes(content)
    return tenants, target
