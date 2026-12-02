"""Publish an aggregate weekly report to a dedicated Google Sheets tab."""

import argparse
from contextlib import closing
from datetime import date
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from casemgr.config import load_config
from casemgr.report import weekly_report


def report_rows(db_path, config_path, tenant_code, start, end):
    if start > end:
        raise ValueError("The start date must be on or before the end date.")
    if not db_path.is_absolute() or not db_path.is_file():
        raise ValueError("CASEMGR_DB must point to an existing absolute file path.")
    if not config_path.is_absolute() or not (config_path / "common.json").is_file():
        raise ValueError("CASEMGR_CONFIG must point to the existing absolute config directory.")
    config = load_config(config_path)
    if tenant_code not in {tenant["code"] for tenant in config.tenants}:
        raise ValueError("The configured tenant is missing from the application configuration.")

    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        tenant = connection.execute("SELECT id FROM tenants WHERE code = ?", (tenant_code,)).fetchone()
        if tenant is None:
            raise ValueError("The configured tenant is missing from the database.")
        report = weekly_report(connection, config, tenant["id"], start, end)
        if not sum(report["stages"].values()):
            raise ValueError("The configured tenant has no cases. Check the source database.")

    return [
        ["指標", "數值"],
        ["公司", report["tenant"]],
        ["統計起日", report["start"]],
        ["統計迄日", report["end"]],
        ["資料來源", os.environ.get("REPORT_SOURCE") or "正式資料庫"],
        ["新案件數", len(report["new_cases"])],
        ["系統已寄報價數", report["sent_count"]],
        ["歷史已寄報價數", report["hist_count"]],
        ["待核准數", len(report["pending_approvals"])],
        *[[stage, count] for stage, count in report["stages"].items()],
    ]


def publish(spreadsheet_id, token, rows):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
        raise ValueError("SHEETS_SPREADSHEET_ID must contain the spreadsheet ID.")
    if not token:
        raise ValueError("A Google OAuth access token is required for publishing.")
    payload = {
        "valueInputOption": "RAW",
        "data": [{"range": f"'主管週報'!A1:B{len(rows)}", "values": rows}],
    }
    request = Request(
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchUpdate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            response.read()
    except HTTPError as exc:
        raise ValueError(_google_error(exc)) from None


GOOGLE_HINTS = {
    400: "Check that the spreadsheet has a tab named 主管週報.",
    401: "Check the Workload Identity provider and service account variables.",
    403: "Check that the spreadsheet is shared with the service account as an editor"
         " and that the Google Sheets API is enabled.",
    404: "Check SHEETS_SPREADSHEET_ID.",
}


def _google_error(exc):
    try:
        detail = json.loads(exc.read().decode("utf-8"))["error"]["message"]
    except (ValueError, KeyError, TypeError, OSError):
        detail = exc.reason
    hint = GOOGLE_HINTS.get(exc.code, "")
    return f"Google Sheets returned HTTP {exc.code}: {detail}. {hint}".strip()


def targets(tenant_codes, spreadsheet_ids, dry_run):
    """SHEETS_TENANT_CODE 與 SHEETS_SPREADSHEET_ID 可用逗號列多家，依順序一對一配對。"""
    codes = [c.strip() for c in tenant_codes.split(",") if c.strip()]
    ids = [i.strip() for i in spreadsheet_ids.split(",") if i.strip()]
    if not codes:
        raise ValueError("SHEETS_TENANT_CODE must list at least one tenant code.")
    if len(set(codes)) != len(codes):
        raise ValueError("SHEETS_TENANT_CODE lists the same tenant more than once.")
    if dry_run and not ids:
        return [(code, "") for code in codes]
    if len(ids) != len(codes):
        raise ValueError("SHEETS_SPREADSHEET_ID must list one spreadsheet per tenant code, in the same order.")
    return list(zip(codes, ids))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        pairs = targets(os.environ.get("SHEETS_TENANT_CODE", ""),
                        os.environ.get("SHEETS_SPREADSHEET_ID", ""), args.dry_run)
        # 先驗證所有公司，全部通過才寫入，避免只寫了一部分
        reports = []
        for code, spreadsheet_id in pairs:
            try:
                rows = report_rows(
                    Path(os.environ.get("CASEMGR_DB", "")),
                    Path(os.environ.get("CASEMGR_CONFIG", "")),
                    code,
                    args.start,
                    args.end,
                )
            except ValueError as exc:
                raise ValueError(f"[{code}] {exc}") from None
            reports.append((code, spreadsheet_id, rows))
        for code, spreadsheet_id, rows in reports:
            if args.dry_run:
                print(f"[{code}] Report validated for {args.start} through {args.end} ({len(rows)} rows).")
            else:
                try:
                    publish(spreadsheet_id, os.environ.get("SHEETS_ACCESS_TOKEN", ""), rows)
                except ValueError as exc:
                    raise ValueError(f"[{code}] {exc}") from None
                print(f"[{code}] Published weekly report for {args.start} through {args.end}.")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Weekly report sync failed: {exc}\n")


if __name__ == "__main__":
    main()
